import argparse
import collections.abc
import importlib
import importlib.machinery
import importlib.util
import json
import logging
import os
import pathlib
import site
import sys
import threading
import time
import types
import typing

import fastmcp
import fastmcp.exceptions
import fastmcp.server.middleware
import fastmcp.tools
import uvicorn


def _loadCommon() -> types.ModuleType:
    """
    Load ``MCPy_common.py`` by its path.

    :return: The common module.
    :rtype: types.ModuleType

    :raises ImportError: When the file cannot be loaded.
    """

    common_path: pathlib.Path = (
        pathlib.Path(__file__).resolve().parent / "MCPy_common.py"
    )
    spec: importlib.machinery.ModuleSpec | None = (
        importlib.util.spec_from_file_location("mcpy_common", common_path)
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {common_path}")

    common_module: types.ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common_module)
    return common_module


#################### Shared modules ####################

# Code shared with the proxy, loaded from MCPy_common.py
common: types.ModuleType = _loadCommon()

# Values shared with the runner
constants: types.ModuleType = common.constants

#################### Logging ####################

# Logs what the wrapper itself does, apart from the records of the tool
logger: logging.Logger = logging.getLogger("wrapper")


def importTool(tool_dir: pathlib.Path) -> types.ModuleType:
    """
    Import ``tool.py`` of a tool as a module of the ``WRAPPER_PACKAGE`` package,
    so its relative imports work.

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :return: The imported ``tool.py`` module.
    :rtype: types.ModuleType

    :raises Exception: When the tool code raises anything while it is
        imported.
    """

    package_spec: importlib.machinery.ModuleSpec = importlib.machinery.ModuleSpec(
        constants.WRAPPER_PACKAGE, None, is_package=True
    )
    package_spec.submodule_search_locations = [str(tool_dir)]
    sys.modules[constants.WRAPPER_PACKAGE] = importlib.util.module_from_spec(
        package_spec
    )

    tool_module_name: str = pathlib.Path(constants.TOOLS_TOOL_FILE).stem
    return importlib.import_module(f"{constants.WRAPPER_PACKAGE}.{tool_module_name}")


def watchService(
    run_service: collections.abc.Callable[[], typing.Any],
    server: uvicorn.Server,
    service_stopped: threading.Event,
) -> None:
    """
    Run the service of the tool and stop the whole tool when it ends. Running
    calls get ``WRAPPER_STOP_TIMEOUT`` to finish, then the process exits with
    code 1.

    :param run_service: The ``runService`` function of the tool.
    :type run_service: Callable[[], Any]

    :param server: The server of the tool, stopped when the service ends.
    :type server: uvicorn.Server

    :param service_stopped: Set when the service has ended.
    :type service_stopped: threading.Event
    """

    try:
        run_service()
        logger.error("Service returned, stopping the tool")
    except BaseException:
        logger.exception("Service crashed, stopping the tool")

    service_stopped.set()
    server.should_exit = True
    # The server waits for running calls without a limit, and the thread of a call
    # cannot be stopped. This thread ends with the process when that is faster
    time.sleep(constants.WRAPPER_STOP_TIMEOUT)
    logger.error(
        "Calls still run %s s after the service ended, stopping them",
        constants.WRAPPER_STOP_TIMEOUT,
    )
    os._exit(1)


class UnavailableMiddleware(fastmcp.server.middleware.Middleware):
    """
    Middleware that answers every tool call with an error, used once the
    runner has given up a tool.
    """

    async def on_call_tool(
        self,
        context: fastmcp.server.middleware.MiddlewareContext[typing.Any],
        call_next: fastmcp.server.middleware.CallNext[typing.Any, typing.Any],
    ) -> typing.Any:
        """
        Reject the call without running anything.

        :param context: The call, including the name of the tool.
        :type context: fastmcp.server.middleware.MiddlewareContext[Any]

        :param call_next: The rest of the chain, never called.
        :type call_next: fastmcp.server.middleware.CallNext[Any, Any]

        :raises ToolError: When any call comes in, which is always.
        """

        raise fastmcp.exceptions.ToolError(
            constants.TOOLS_UNAVAILABLE_MESSAGE.format(name=context.message.name),
            # The runner has logged the give-up already, once is enough
            log_level=logging.INFO,
        )


class DropUnknownArgumentsMiddleware(fastmcp.server.middleware.Middleware):
    """
    Middleware that removes arguments ``runTool`` does not take, which
    small models now and then add. A missing argument still fails the call.
    """

    def __init__(self, known_arguments: frozenset[str]) -> None:
        """
        Create the middleware for one tool.

        :param known_arguments: Names of the parameters of ``runTool``.
        :type known_arguments: frozenset[str]
        """

        super().__init__()
        self._known_arguments: frozenset[str] = known_arguments

    async def on_call_tool(
        self,
        context: fastmcp.server.middleware.MiddlewareContext[typing.Any],
        call_next: fastmcp.server.middleware.CallNext[typing.Any, typing.Any],
    ) -> typing.Any:
        """
        Drop the unknown arguments of a call, then run it.

        :param context: The call, including its arguments.
        :type context: fastmcp.server.middleware.MiddlewareContext[Any]

        :param call_next: The rest of the chain.
        :type call_next: fastmcp.server.middleware.CallNext[Any, Any]

        :return: The result of the call.
        :rtype: Any
        """

        arguments: dict[str, typing.Any] = context.message.arguments or {}
        unknown_arguments: list[str] = sorted(set(arguments) - self._known_arguments)
        if unknown_arguments:
            logger.info(
                "Ignoring unknown argument(s) %r of tool %r",
                unknown_arguments,
                context.message.name,
            )
            context = context.copy(
                message=context.message.model_copy(
                    update={
                        "arguments": {
                            name: value
                            for name, value in arguments.items()
                            if name in self._known_arguments
                        }
                    }
                )
            )
        return await call_next(context)


class DropStructuredContentMiddleware(fastmcp.server.middleware.Middleware):
    """
    Middleware that removes the structured content of a result, a second copy of
    the data in ``content``.
    """

    async def on_call_tool(
        self,
        context: fastmcp.server.middleware.MiddlewareContext[typing.Any],
        call_next: fastmcp.server.middleware.CallNext[typing.Any, typing.Any],
    ) -> typing.Any:
        """
        Run the call, then drop the structured content of its result.

        :param context: The call.
        :type context: fastmcp.server.middleware.MiddlewareContext[Any]

        :param call_next: The rest of the chain.
        :type call_next: fastmcp.server.middleware.CallNext[Any, Any]

        :return: The result of the call, with ``content`` only.
        :rtype: Any
        """

        result: typing.Any = await call_next(context)
        result.structured_content = None
        return result


def findParameterMismatches(
    tool_dir: pathlib.Path, tool_parameters: dict[str, typing.Any]
) -> list[str]:
    """
    Compare the parameters of the manifest with the ones ``runTool`` takes.

    :param tool_dir: Folder of the tool, with its manifest.
    :type tool_dir: pathlib.Path

    :param tool_parameters: Schema ``fastmcp`` built from the signature of
        ``runTool``.
    :type tool_parameters: dict[str, Any]

    :return: One message per parameter that does not match, empty when all do.
    :rtype: list[str]

    :raises OSError: When the manifest cannot be read.
    :raises ValueError: When the manifest is not valid JSON.
    """

    manifest: dict[str, typing.Any] = json.loads(
        (tool_dir / constants.TOOLS_MANIFEST_FILE).read_text(encoding="utf-8-sig")
    )
    manifest_names: set[str] = set(manifest["parameters"].get("properties", {}))
    function_names: set[str] = set(tool_parameters.get("properties", {}))

    # The wrapper would drop such an argument before runTool gets it
    mismatches: list[str] = [
        f"parameter {name!r} of the manifest is not taken by "
        f"{constants.TOOLS_TOOL_ENTRYPOINT}"
        for name in sorted(manifest_names - function_names)
    ]
    # A client never sends such an argument, so every call would fail
    mismatches += [
        f"required parameter {name!r} of {constants.TOOLS_TOOL_ENTRYPOINT} is "
        "missing from the manifest"
        for name in sorted(set(tool_parameters.get("required", [])) - manifest_names)
    ]
    return mismatches


def loadTool(
    tool_dir: pathlib.Path,
) -> tuple[fastmcp.FastMCP, collections.abc.Callable[[], typing.Any] | None]:
    """
    Import a tool and wrap its ``runTool`` in an MCP server.

    Exits with code 1 when the tool cannot be served.

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :return: The MCP server and the ``runService`` function of the tool, or
        ``None`` when it has none.
    :rtype: tuple[fastmcp.FastMCP, Callable[[], Any] | None]
    """

    tool_name: str = tool_dir.name

    try:
        tool_module: types.ModuleType = importTool(tool_dir)
    except Exception:
        logger.exception("Importing tool %r failed", tool_name)
        sys.exit(1)

    run_tool: typing.Any = getattr(tool_module, constants.TOOLS_TOOL_ENTRYPOINT, None)
    if not callable(run_tool):
        logger.error(
            "Tool %r has no %s function", tool_name, constants.TOOLS_TOOL_ENTRYPOINT
        )
        sys.exit(1)

    run_service: typing.Any = getattr(
        tool_module, constants.TOOLS_SERVICE_ENTRYPOINT, None
    )
    if run_service is not None and not callable(run_service):
        logger.error(
            "%s of tool %r is not a function",
            constants.TOOLS_SERVICE_ENTRYPOINT,
            tool_name,
        )
        sys.exit(1)

    mcp_server: fastmcp.FastMCP = fastmcp.FastMCP(
        name=tool_name,
        # Accepts slightly malformed arguments of small models, e.g. "5" for a number
        strict_input_validation=False,
        # The message of an exception may hold paths or data of the tool, a client
        # gets a message only from a ToolError
        mask_error_details=True,
    )
    try:
        tool: fastmcp.tools.Tool = fastmcp.tools.Tool.from_function(
            run_tool,
            name=tool_name,
            # A schema would require the structured content, which is dropped
            output_schema=None,
        )
        mcp_server.add_tool(tool)
    except Exception:
        logger.exception(
            "%s of tool %r cannot be served", constants.TOOLS_TOOL_ENTRYPOINT, tool_name
        )
        sys.exit(1)

    # Clients see the manifest, so a name that differs would fail every call
    try:
        mismatches: list[str] = findParameterMismatches(tool_dir, tool.parameters)
    except (OSError, ValueError):
        logger.exception("Reading the manifest of tool %r failed", tool_name)
        sys.exit(1)
    if mismatches:
        logger.error(
            "Manifest of tool %r does not match %s: %s",
            tool_name,
            constants.TOOLS_TOOL_ENTRYPOINT,
            "; ".join(mismatches),
        )
        sys.exit(1)

    # Arguments a model makes up, which are in neither the manifest nor runTool
    mcp_server.add_middleware(
        DropUnknownArgumentsMiddleware(frozenset(tool.parameters.get("properties", {})))
    )
    mcp_server.add_middleware(DropStructuredContentMiddleware())

    return mcp_server, run_service


def main() -> None:
    """
    Import the tool, start its service and serve ``runTool`` over MCP on the
    socket of the runner.

    Exits with code 1 when the tool cannot be loaded or its service ends.
    """

    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        description="Run one MCPy tool on a socket passed by the runner."
    )
    parser.add_argument("--tool-dir", required=True, help="Folder of the tool.")
    parser.add_argument(
        "--packages-dir",
        help="Folder with the packages of the tool, added after the restrictions.",
    )
    parser.add_argument(
        "--fd", required=True, type=int, help="Listening unix socket from the runner."
    )
    common.addLimitArguments(parser)
    parser.add_argument(
        "--unavailable",
        action="store_true",
        help="Do not load the tool, answer every call with an error.",
    )
    arguments: argparse.Namespace = parser.parse_args()

    common.setupLogging()

    tool_dir: pathlib.Path = pathlib.Path(arguments.tool_dir).resolve()

    # Everything imported so far comes from the server and belongs to root
    try:
        common.restrictProcess(arguments)
    except (OSError, ValueError):
        logger.exception("Cannot restrict the process of tool %r", tool_dir.name)
        sys.exit(1)

    # Only now, because these packages come from the install of the tool and
    # their .pth files run right here. Appended, so the packages of the server
    # already on sys.path come first
    if arguments.packages_dir is not None:
        site.addsitedir(arguments.packages_dir)

    mcp_server: fastmcp.FastMCP
    run_service: collections.abc.Callable[[], typing.Any] | None
    if arguments.unavailable:
        mcp_server = fastmcp.FastMCP(name=tool_dir.name)
        mcp_server.add_middleware(UnavailableMiddleware())
        run_service = None
        logger.warning(
            "Tool %r is unavailable, every call returns an error", tool_dir.name
        )
    else:
        mcp_server, run_service = loadTool(tool_dir)

    server: uvicorn.Server = common.ReadyServer(
        uvicorn.Config(
            # The path the proxy connects to, whatever the default of fastmcp is
            mcp_server.http_app(path="/mcp"),
            fd=arguments.fd,
            # Keeps the logging set up above instead of the one of uvicorn
            log_config=None,
            access_log=False,
        )
    )

    service_stopped: threading.Event = threading.Event()
    if run_service is not None:
        threading.Thread(
            target=watchService,
            args=(run_service, server, service_stopped),
            name="service",
            # Does not keep the process alive once the server stops
            daemon=True,
        ).start()

    server.run()

    if service_stopped.is_set():
        sys.exit(1)


if __name__ == "__main__":
    main()
