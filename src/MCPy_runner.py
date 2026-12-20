import concurrent.futures
import os
import pathlib
import resource
import signal
import socket
import subprocess
import sys
import typing

import loguru

from helpers import (
    DEPENDENCIES_DIR,
    DEPENDENCIES_MAX_PARALLEL_INSTALLS,
    LOG_DIAGNOSE,
    LOG_RUNNER_NAME,
    TOOLS_LOCKED_DIR_MODE,
    TOOLS_LOCKED_RUNTIME_DIRS,
    TOOLS_REQUIREMENTS_FILE,
    WRAPPER_CORE_DUMP_LIMIT,
    WRAPPER_UMASK,
    ProxyManager,
    Tool,
    ToolMeta,
    addToolUid,
    checkContainerSeccomp,
    checkPortConflicts,
    checkRegistry,
    checkServerCodeReadOnly,
    checkToolsDirPrivate,
    closeUnixSocket,
    copyToolCode,
    createTcpSockets,
    createToolUser,
    createUnixSocket,
    dropNetworkAdmin,
    findToolUid,
    getMaxToolUid,
    getSocketPath,
    hashToolCode,
    installToolDependencies,
    isolateToolNetwork,
    listTools,
    loadSettings,
    logSettings,
    removeOldSockets,
    removeOldToolCopies,
    setThreadErrorHandler,
    setupLogger,
    startToolProcess,
    stopToolProcesses,
    updateCodeHash,
    warnAboutAbstractSockets,
)


def startTool(tool_meta: ToolMeta) -> None:
    """
    Create the socket of a tool and start its process on it.

    The socket is closed again when the process cannot be started.

    :param tool_meta: The tool, with its packages installed.
    :type tool_meta: ToolMeta

    :raises OSError: When the socket or the process cannot be created.
    :raises LookupError: When the tool user or ``SOCKETS_GROUP`` is missing.
    :raises RuntimeError: When the process ends or is not ready in time.
    """

    tool_meta.listen_socket = createUnixSocket(getSocketPath(tool_meta.user_name))
    try:
        startToolProcess(tool_meta)
    except Exception:
        closeUnixSocket(getSocketPath(tool_meta.user_name), tool_meta.listen_socket)
        tool_meta.listen_socket = None
        raise

    loguru.logger.info(
        "Tool {!r} is running as user {!r}",
        tool_meta.tool.name,
        tool_meta.user_name,
    )


def startTools(
    pending_tools_meta: list[ToolMeta], reload_packages: bool
) -> list[ToolMeta]:
    """
    Install the dependencies of tools and start them, several at a time.

    A tool that fails is skipped. An exception such as ``KeyboardInterrupt`` ends the
    wait at once, and the running installs and starts go on in their threads.

    :param pending_tools_meta: The tools, with their users created and code copied.
    :type pending_tools_meta: list[ToolMeta]

    :param reload_packages: Delete the packages of every tool first.
    :type reload_packages: bool

    :return: The tools that are running.
    :rtype: list[ToolMeta]
    """

    started_tools_meta: list[ToolMeta] = []
    install_executor: concurrent.futures.ThreadPoolExecutor = (
        concurrent.futures.ThreadPoolExecutor(
            max_workers=DEPENDENCIES_MAX_PARALLEL_INSTALLS
        )
    )
    tool_executor: concurrent.futures.ThreadPoolExecutor = (
        concurrent.futures.ThreadPoolExecutor(max_workers=os.cpu_count())
    )
    try:
        install_futures: dict[concurrent.futures.Future[None], ToolMeta] = {}
        tool_meta: ToolMeta
        for tool_meta in pending_tools_meta:
            requirements_path: pathlib.Path | None = None
            if tool_meta.tool.tool_requirements_path is not None:
                # The copy, because the tool user cannot read the original
                requirements_path = tool_meta.code_dir / TOOLS_REQUIREMENTS_FILE
            install_future: concurrent.futures.Future[None] = install_executor.submit(
                installToolDependencies,
                tool_meta.user_name,
                tool_meta.packages_dir,
                requirements_path,
                reload_packages,
            )
            install_futures[install_future] = tool_meta
        start_futures: dict[concurrent.futures.Future[None], ToolMeta] = {}

        # In the order the installs finish, not the order they were started
        for install_future in concurrent.futures.as_completed(install_futures):
            tool_meta = install_futures[install_future]
            try:
                install_future.result()
            except (
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
                OSError,
                LookupError,
            ):
                # The failed command and its output are already logged
                loguru.logger.error(
                    "Skipping tool {!r}: installing its dependencies failed",
                    tool_meta.tool.name,
                )
                continue

            # Non-blocking: the loop moves on to the next finished install right away
            start_futures[tool_executor.submit(startTool, tool_meta)] = tool_meta

        start_future: concurrent.futures.Future[None]
        for start_future, tool_meta in start_futures.items():
            try:
                start_future.result()
            except (OSError, LookupError, RuntimeError) as error:
                loguru.logger.error(
                    "Skipping tool {!r}: starting it failed: {}",
                    tool_meta.tool.name,
                    error,
                )
                continue
            started_tools_meta.append(tool_meta)
    finally:
        # No wait, so a stop of the runner is not held up by a slow install
        install_executor.shutdown(wait=False, cancel_futures=True)
        tool_executor.shutdown(wait=False, cancel_futures=True)

    return started_tools_meta


@loguru.logger.catch(
    level="CRITICAL",
    message="Unhandled exception, shutting down",
    onerror=lambda _: sys.exit(1),
)
def main() -> None:
    """
    Start every tool and then the proxy, run until SIGTERM or SIGINT and stop
    them all.

    A tool that fails a step is skipped. A problem that affects every tool stops the
    runner with exit code 1.
    """

    # The default sink of loguru shows the value of every variable in a traceback,
    # so an unexpected error while the settings are read could print the token
    loguru.logger.remove()
    loguru.logger.add(sys.stderr, diagnose=LOG_DIAGNOSE)

    # Records of tools and the proxy replace the name with their own later
    loguru.logger.configure(
        patcher=lambda record: record.update(
            name=f"[{LOG_RUNNER_NAME}]/{record['name']}"
        )
    )

    # Before anything creates a file. Inherited by every process started from here on
    os.umask(WRAPPER_UMASK)

    # Inherited by every process started from here on
    resource.setrlimit(
        resource.RLIMIT_CORE, (WRAPPER_CORE_DUMP_LIMIT, WRAPPER_CORE_DUMP_LIMIT)
    )

    # Before setupLogger, so configuration errors go to the default console sink
    try:
        settings: dict[str, typing.Any] = loadSettings()
    except ValueError as error:
        loguru.logger.critical("{}", error)
        sys.exit(1)

    setupLogger(settings["MCP_VERBOSE_LEVEL"])
    logSettings(settings)

    exit_code: int = 0
    is_stopping: bool = False

    def shutDown() -> None:
        """
        Stop the runner with exit code 1, from any thread.

        Nothing happens when the runner is being stopped already.
        """

        nonlocal exit_code, is_stopping
        if is_stopping:
            return
        is_stopping = True
        exit_code = 1
        # The kernel gives the signal to the main thread and wakes it
        os.kill(os.getpid(), signal.SIGTERM)

    # Before the first thread starts. Without one of its threads the runner would
    # keep running with a part of it dead
    setThreadErrorHandler(shutDown)

    reload_packages: bool = settings["MCP_RELOAD_PACKAGES"]
    if reload_packages:
        loguru.logger.warning(
            "MCP_RELOAD_PACKAGES is true: reinstalling the packages of all tools. "
            "Set it back to false after this start"
        )

    if not settings["MCP_AUTH_TOKEN"]:
        loguru.logger.warning(
            "MCP_AUTH_TOKEN is empty: the proxy accepts every client without "
            "authentication"
        )

    # Before anything runs as a tool user, so no tool can take the port first
    try:
        proxy_listen_sockets: list[socket.socket] = createTcpSockets(
            settings["MCP_HOST"], settings["MCP_PORT"]
        )
    except OSError as error:
        loguru.logger.critical(
            "Cannot listen on {}:{}: {}",
            settings["MCP_HOST"],
            settings["MCP_PORT"],
            error,
        )
        sys.exit(1)

    # Close the folders every user can write to
    try:
        locked_dir: str
        for locked_dir in TOOLS_LOCKED_RUNTIME_DIRS:
            if os.path.isdir(locked_dir):
                os.chmod(locked_dir, TOOLS_LOCKED_DIR_MODE)
    except OSError as error:
        loguru.logger.critical("Cannot close a folder shared by all users: {}", error)
        sys.exit(1)

    try:
        checkContainerSeccomp()
    except OSError as error:
        loguru.logger.critical("{}", error)
        sys.exit(1)

    try:
        checkServerCodeReadOnly()
    except OSError as error:
        loguru.logger.critical("{}", error)
        sys.exit(1)

    try:
        checkToolsDirPrivate()
    except OSError as error:
        loguru.logger.critical("{}", error)
        sys.exit(1)

    try:
        tools: list[Tool] = listTools()
    except OSError as error:
        loguru.logger.critical("Cannot list the tools: {}", error)
        sys.exit(1)

    # A tool could otherwise take the port of the proxy or of another tool
    try:
        checkPortConflicts(tools, settings["MCP_PORT"])
    except ValueError as error:
        loguru.logger.critical("{}", error)
        sys.exit(1)

    # Before anything runs as a tool user, including the package installs
    try:
        isolateToolNetwork()
    except OSError as error:
        loguru.logger.critical("Cannot isolate the network of the tools: {}", error)
        sys.exit(1)

    # Nothing needs it after the rules are set, and the runner stays root
    try:
        dropNetworkAdmin()
    except OSError as error:
        loguru.logger.critical(
            "Cannot give up NET_ADMIN, is SETPCAP granted? {}", error
        )
        sys.exit(1)

    warnAboutAbstractSockets()

    try:
        checkRegistry()
    except (OSError, ValueError) as error:
        loguru.logger.critical("Cannot check the tool registry: {}", error)
        sys.exit(1)

    # Copies and sockets of tools removed since the previous start would stay forever
    try:
        removeOldToolCopies()
        removeOldSockets()
    except OSError as error:
        loguru.logger.critical(
            "Cannot remove the files of the previous start: {}", error
        )
        sys.exit(1)

    # Tools with a user, still waiting for their dependencies
    pending_tools_meta: list[ToolMeta] = []

    tool: Tool
    for tool in tools:
        # A broken registry would mix up the UIDs, users and data of all tools
        try:
            tool_uid: int | None = findToolUid(tool.name)
            is_new_tool: bool = tool_uid is None
            if tool_uid is None:
                tool_uid = getMaxToolUid() + 1
        except (OSError, ValueError) as error:
            loguru.logger.critical("Cannot read the tool registry: {}", error)
            sys.exit(1)

        try:
            user_name: str = createToolUser(tool_uid)
        except (subprocess.CalledProcessError, OSError, ValueError) as error:
            loguru.logger.error(
                "Skipping tool {!r}: cannot create its user: {}", tool.name, error
            )
            continue

        # Registered only after the user exists, so a failed tool keeps no UID
        if is_new_tool:
            try:
                addToolUid(tool.name, tool_uid)
            except (OSError, ValueError) as error:
                loguru.logger.critical("Cannot write the tool registry: {}", error)
                sys.exit(1)

        try:
            code_dir: pathlib.Path = copyToolCode(tool, user_name)
        except (OSError, LookupError) as error:
            loguru.logger.error(
                "Skipping tool {!r}: cannot copy it: {}", tool.name, error
            )
            continue

        try:
            code_hash: str = hashToolCode(code_dir)
        except OSError as error:
            loguru.logger.error(
                "Skipping tool {!r}: cannot hash its code: {}", tool.name, error
            )
            continue
        try:
            updateCodeHash(tool.name, code_hash)
        except (OSError, ValueError, KeyError) as error:
            loguru.logger.critical("Cannot write the tool registry: {}", error)
            sys.exit(1)

        pending_tools_meta.append(
            ToolMeta(
                user_name,
                pathlib.Path(DEPENDENCIES_DIR) / user_name,
                code_dir,
                tool,
            )
        )

    # Those stopped at the end, after an interrupted start every tool
    stopped_tools_meta: list[ToolMeta] = pending_tools_meta
    proxy_manager: ProxyManager | None = None
    try:
        # SIGTERM of docker stop now stops the runner like Ctrl+C
        signal.signal(signal.SIGTERM, signal.default_int_handler)

        started_tools_meta: list[ToolMeta] = startTools(
            pending_tools_meta, reload_packages
        )
        stopped_tools_meta = started_tools_meta
        loguru.logger.info(
            "{} of {} tool(s) running", len(started_tools_meta), len(tools)
        )

        # Installs end in any order, a list in the same order on every start keeps
        # the prompt cache of the clients
        started_tools_meta.sort(key=lambda tool_meta: tool_meta.tool.id)
        proxy_manager = ProxyManager(
            started_tools_meta,
            proxy_listen_sockets,
            settings["MCP_AUTH_TOKEN"],
            settings["MCP_ALLOWED_HOSTS"],
            shutDown,
        )
        tool_meta: ToolMeta
        for tool_meta in started_tools_meta:
            tool_meta.on_change = proxy_manager.pushToolList

        try:
            proxy_manager.start()
        except (OSError, LookupError, RuntimeError) as error:
            loguru.logger.critical("Cannot start the proxy: {}", error)
            exit_code = 1
        else:
            while True:
                signal.pause()
    except KeyboardInterrupt:
        pass
    except Exception:  # noqa: BLE001
        loguru.logger.opt(exception=True).critical("Unhandled exception, shutting down")
        exit_code = 1

    # Another signal would interrupt the cleanup
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    is_stopping = True
    loguru.logger.info("Stopping MCPy with {} tool(s)", len(stopped_tools_meta))
    if proxy_manager is not None:
        proxy_manager.stop()
    proxy_listen_socket: socket.socket
    for proxy_listen_socket in proxy_listen_sockets:
        proxy_listen_socket.close()
    stopToolProcesses(stopped_tools_meta)
    for tool_meta in stopped_tools_meta:
        # A tool still waiting for its dependencies has no socket yet
        if tool_meta.process is not None:
            closeUnixSocket(getSocketPath(tool_meta.user_name), tool_meta.listen_socket)

    loguru.logger.info("MCPy stopped")
    # sys.exit would wait for the installs an interrupted start left running, they
    # end with the container
    os._exit(exit_code)


if __name__ == "__main__":
    main()
