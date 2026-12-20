import collections.abc
import contextlib
import json
import os
import pathlib
import pwd
import signal
import socket
import struct
import subprocess
import sys
import threading
import typing

import loguru

from .constants import (
    LOG_PROXY_NAME,
    PROXY_FILE,
    PROXY_LIMITS,
    PROXY_MAX_REQUEST_LENGTH,
    PROXY_REQUEST_KILL_TOOL,
    PROXY_REQUEST_LIST_TOOLS,
    PROXY_RUNNER_SOCKET,
    PROXY_STATE_READY,
    PROXY_STATE_RESTARTING,
    PROXY_STATE_UNAVAILABLE,
    PROXY_USER,
    SOCKETS_GROUP,
    WRAPPER_MAX_RESTARTS,
    WRAPPER_STABLE_TIME,
    WRAPPER_STOP_TIMEOUT,
)
from .process_helpers import (
    abortStart,
    buildWrapperCommand,
    killToolProcess,
    signalProcessGroup,
    spawnWrapperProcess,
    waitForExit,
    waitForRestart,
    waitUntilReady,
)
from .restart_helpers import RestartCounter
from .socket_helpers import closeUnixSocket, createUnixSocket, getSocketPath
from .tools_meta import ToolMeta

#################### Proxy process ####################

# MCPy_proxy.py lies next to MCPy_runner.py, one level above this package
_PROXY_PATH: pathlib.Path = pathlib.Path(__file__).resolve().parent.parent / PROXY_FILE

#################### Runner channel ####################

# struct ucred returned by SO_PEERCRED, i.e. pid, uid and gid of the other end
_PEER_CREDENTIALS_FORMAT: str = "3i"

# Seconds a send to the proxy may block before the connection is dropped, so
# a proxy that stops reading cannot block the restart of a tool
_SEND_TIMEOUT: int = 5


class ProxyStoppingError(RuntimeError):
    """
    Error of a proxy start cut short because the proxy is being stopped for good.
    """


def _getToolState(tool_meta: ToolMeta) -> str:
    """
    Name the state of a tool as the proxy sees it.

    :param tool_meta: The tool.
    :type tool_meta: ToolMeta

    :return: ``PROXY_STATE_UNAVAILABLE`` once the tool is given up,
        ``PROXY_STATE_READY`` while its process accepts calls and
        ``PROXY_STATE_RESTARTING`` otherwise.
    :rtype: str
    """

    if not tool_meta.is_available:
        return PROXY_STATE_UNAVAILABLE
    if tool_meta.is_ready:
        return PROXY_STATE_READY
    return PROXY_STATE_RESTARTING


class ProxyManager:
    """
    Manager of the proxy process and of its channel to the runner.
    """

    def __init__(
        self,
        tools_meta: list[ToolMeta],
        listen_sockets: list[socket.socket],
        auth_tokens: list[str],
        allowed_hosts: list[str],
        on_give_up: collections.abc.Callable[[], None],
    ) -> None:
        """
        Prepare the proxy, without starting anything.

        :param tools_meta: The started tools, in the list sent to the proxy.
        :type tools_meta: list[ToolMeta]

        :param listen_sockets: TCP sockets of the proxy, from ``createTcpSockets``.
        :type listen_sockets: list[socket.socket]

        :param auth_tokens: Bearer tokens of the clients, empty for none.
        :type auth_tokens: list[str]

        :param allowed_hosts: ``Host`` header values the proxy accepts besides
            the loopback ones and its own address.
        :type allowed_hosts: list[str]

        :param on_give_up: Called once the proxy ended too often.
        :type on_give_up: Callable[[], None]
        """

        self._tools_meta: dict[int, ToolMeta] = {
            tool_meta.tool.id: tool_meta for tool_meta in tools_meta
        }
        self._listen_fds: list[int] = [
            listen_socket.fileno() for listen_socket in listen_sockets
        ]
        self._auth_tokens: list[str] = auth_tokens
        self._allowed_hosts: list[str] = allowed_hosts
        self._on_give_up: collections.abc.Callable[[], None] = on_give_up
        # Looked up by start()
        self._proxy_uid: int = -1
        self._proxy_home: str = ""

        self._channel_socket: socket.socket | None = None
        self._connection: socket.socket | None = None
        # Held while a message is built and sent, so the last message sent
        # always holds the latest state
        self._send_lock: threading.Lock = threading.Lock()
        # Held while _connection changes, only for a moment. Taken after _send_lock
        # when both are needed
        self._connection_lock: threading.Lock = threading.Lock()

        self._process: subprocess.Popen[bytes] | None = None
        self._watch_thread: threading.Thread | None = None
        self._restart_counter: RestartCounter = RestartCounter()
        self._stopping: threading.Event = threading.Event()
        # Held while a process is started or its PID is checked
        self._start_lock: threading.Lock = threading.Lock()

    def start(self) -> None:
        """
        Open the channel, start the proxy and wait until it is ready.

        :raises OSError: When the channel or the process cannot be created.
        :raises LookupError: When ``PROXY_USER`` or ``SOCKETS_GROUP`` does not
            exist.
        :raises RuntimeError: When the proxy ends or is not ready within
            ``WRAPPER_READY_TIMEOUT``.
        """

        proxy_user: pwd.struct_passwd = pwd.getpwnam(PROXY_USER)
        self._proxy_uid = proxy_user.pw_uid
        self._proxy_home = proxy_user.pw_dir
        self._openChannel()
        process, ready = self._spawnProcess(is_restart=False)
        watch_thread: threading.Thread | None = self._watch_thread
        if waitUntilReady(process, ready):
            self._restart_counter.markReady()
            loguru.logger.info("Proxy is running as user {!r}", PROXY_USER)
            return
        abortStart(process, watch_thread)

    def stop(self) -> None:
        """
        Kill the proxy for good and close the channel.
        """

        with self._start_lock:
            self._stopping.set()
        if self._process is not None:
            # It has nothing to save, and a soft stop would wait for running calls
            signalProcessGroup(self._process, signal.SIGKILL)
            self._process.wait()
        if (
            self._watch_thread is not None
            and self._watch_thread is not threading.current_thread()
        ):
            self._watch_thread.join(WRAPPER_STOP_TIMEOUT)

        self._closeConnection(self._connection)
        if self._channel_socket is not None:
            # shutdown wakes the thread blocked in accept(), close alone does not
            with contextlib.suppress(OSError):
                self._channel_socket.shutdown(socket.SHUT_RDWR)
        closeUnixSocket(pathlib.Path(PROXY_RUNNER_SOCKET), self._channel_socket)

    def pushToolList(self) -> None:
        """
        Send the full tool list to the proxy, if it is connected. Safe to
        call from any thread.
        """

        with self._send_lock:
            connection: socket.socket | None = self._connection
            if connection is None:
                return

            tools: list[dict[str, typing.Any]] = []
            tool_meta: ToolMeta
            for tool_meta in self._tools_meta.values():
                with tool_meta.start_lock:
                    generation: int = tool_meta.generation
                    state: str = _getToolState(tool_meta)
                tools.append(
                    tool_meta.tool.getToolAsDict()
                    | {
                        "socket": str(getSocketPath(tool_meta.user_name)),
                        "generation": generation,
                        "state": state,
                    }
                )
            # json.dumps escapes newlines inside strings, so one message is one line
            message: bytes = (
                json.dumps({"tools": tools}, ensure_ascii=False) + "\n"
            ).encode("utf-8")

            try:
                connection.sendall(message)
            except OSError as error:
                loguru.logger.error("Cannot send the tool list to the proxy: {}", error)
                self._closeConnection(connection)

    def _openChannel(self) -> None:
        """
        Create the channel socket and start the thread that accepts the proxy.

        :raises OSError: When the socket cannot be created or given its owner
            and mode.
        :raises LookupError: When ``SOCKETS_GROUP`` does not exist.
        """

        channel_socket: socket.socket = createUnixSocket(
            pathlib.Path(PROXY_RUNNER_SOCKET)
        )
        self._channel_socket = channel_socket
        threading.Thread(
            target=self._acceptConnections,
            args=(channel_socket,),
            name="proxy-channel",
            daemon=True,
        ).start()

    def _acceptConnections(self, channel_socket: socket.socket) -> None:
        """
        Accept connections on the channel until it is closed.

        Only the current proxy process is accepted.

        :param channel_socket: The listening channel socket.
        :type channel_socket: socket.socket

        :raises OSError: When a connection cannot be accepted while the proxy is
            not being stopped.
        """

        while True:
            try:
                connection: socket.socket
                connection, _ = channel_socket.accept()
            except OSError:
                # The channel was closed by stop()
                if self._stopping.is_set():
                    return
                raise

            credentials: bytes = connection.getsockopt(
                socket.SOL_SOCKET,
                socket.SO_PEERCRED,
                struct.calcsize(_PEER_CREDENTIALS_FORMAT),
            )
            peer_pid: int
            peer_uid: int
            peer_pid, peer_uid, _ = struct.unpack(_PEER_CREDENTIALS_FORMAT, credentials)
            with self._start_lock:
                is_proxy: bool = (
                    self._process is not None
                    and peer_pid == self._process.pid
                    and peer_uid == self._proxy_uid
                )
            if not is_proxy:
                loguru.logger.warning(
                    "Rejected a connection to the runner from PID {} (UID {})",
                    peer_pid,
                    peer_uid,
                )
                connection.close()
                continue

            # Blocking reads, but a send gives up after _SEND_TIMEOUT
            connection.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_SNDTIMEO,
                struct.pack("ll", _SEND_TIMEOUT, 0),
            )
            with self._send_lock, self._connection_lock:
                old_connection: socket.socket | None = self._connection
                self._connection = connection
            self._closeConnection(old_connection)

            threading.Thread(
                target=self._readRequests,
                args=(connection,),
                name="proxy-requests",
                daemon=True,
            ).start()
            self.pushToolList()

    def _closeConnection(self, connection: socket.socket | None) -> None:
        """
        Close a connection of the proxy and forget it, if it is the current one.

        :param connection: The connection, or ``None`` for nothing to do.
        :type connection: socket.socket | None
        """

        if connection is None:
            return
        # Not _send_lock: pushToolList calls this while it holds it
        with self._connection_lock:
            if self._connection is connection:
                self._connection = None
        # shutdown wakes the thread blocked in recv(), close alone does not
        with contextlib.suppress(OSError):
            connection.shutdown(socket.SHUT_RDWR)
        connection.close()

    def _readRequests(self, connection: socket.socket) -> None:
        """
        Handle the requests of the proxy, one per line, until it disconnects.

        :param connection: The connection of the proxy.
        :type connection: socket.socket
        """

        try:
            with connection.makefile("rb") as requests:
                while raw_line := requests.readline(PROXY_MAX_REQUEST_LENGTH + 1):
                    if len(raw_line) > PROXY_MAX_REQUEST_LENGTH:
                        loguru.logger.error("Request of the proxy is too long")
                        break
                    self._handleRequest(
                        raw_line.decode("utf-8", errors="replace").strip()
                    )
        except OSError:
            # Closed by stop() or by a new connection of the proxy
            pass
        self._closeConnection(connection)

    def _handleRequest(self, request: str) -> None:
        """
        Handle one request of the proxy, ``list_tools`` or
        ``kill_tool <id> <generation>``.

        :param request: The request line, without its newline.
        :type request: str
        """

        fields: list[str] = request.split()
        if fields == [PROXY_REQUEST_LIST_TOOLS]:
            self.pushToolList()
            return

        if len(fields) == 3 and fields[0] == PROXY_REQUEST_KILL_TOOL:
            # A bad number would otherwise end the thread that reads the requests
            try:
                tool_id: int = int(fields[1])
                generation: int = int(fields[2])
            except ValueError:
                loguru.logger.warning("Unknown request of the proxy: {!r}", request)
                return

            tool_meta: ToolMeta | None = self._tools_meta.get(tool_id)
            if tool_meta is None:
                loguru.logger.warning("Proxy asked to kill unknown tool {}", fields[1])
                return
            if not killToolProcess(tool_meta, generation):
                loguru.logger.info(
                    "Kill of tool {!r} skipped, its process {} is gone already",
                    tool_meta.tool.name,
                    fields[2],
                )
            return

        loguru.logger.warning("Unknown request of the proxy: {!r}", request)

    def _spawnProcess(
        self, is_restart: bool
    ) -> tuple[subprocess.Popen[bytes], threading.Event]:
        """
        Start ``MCPy_proxy.py`` as ``PROXY_USER``, without waiting for it.

        :param is_restart: The process replaces one that ended, so it is
            restarted even when it ends before it is ready.
        :type is_restart: bool

        :return: The process and its event, set when it is ready or has ended.
        :rtype: tuple[subprocess.Popen[bytes], threading.Event]

        :raises OSError: When the process cannot be created.
        :raises LookupError: When ``PROXY_USER`` or ``SOCKETS_GROUP`` does not
            exist.
        :raises ProxyStoppingError: When the proxy is being stopped for good.
        """

        command: list[str] = buildWrapperCommand(
            sys.executable,
            _PROXY_PATH,
            self._listen_fds,
            PROXY_LIMITS,
            sorted(os.sched_getaffinity(0)),
        ) + [
            argument
            for allowed_host in self._allowed_hosts
            for argument in ("--allowed-host", allowed_host)
        ]
        environment: dict[str, str] = {}
        # Not in the arguments, which every user can read
        if self._auth_tokens:
            # A token never holds a comma, the settings would have split it
            environment["MCP_AUTH_TOKEN"] = ",".join(self._auth_tokens)

        ready: threading.Event = threading.Event()
        with self._start_lock:
            if self._stopping.is_set():
                raise ProxyStoppingError("the proxy is being stopped")

            process: subprocess.Popen[bytes] = spawnWrapperProcess(
                command,
                PROXY_USER,
                SOCKETS_GROUP,
                self._proxy_home,
                self._listen_fds,
                environment,
            )
            self._process = process
            watch_thread: threading.Thread = threading.Thread(
                target=self._watchProcess,
                args=(process, ready, is_restart),
                name="watch-proxy",
                daemon=True,
            )
            watch_thread.start()
            # Only once it runs, a thread that never started cannot be joined
            self._watch_thread = watch_thread

        return process, ready

    def _watchProcess(
        self,
        process: subprocess.Popen[bytes],
        ready: threading.Event,
        is_restart: bool,
    ) -> None:
        """
        Log the output of the proxy, clean up after it ends and restart it.

        :param process: The proxy process, started with ``stdout=PIPE``.
        :type process: subprocess.Popen[bytes]

        :param ready: Event set when the proxy is ready or has ended.
        :type ready: threading.Event

        :param is_restart: The process was started by a restart.
        :type is_restart: bool
        """

        was_ready: bool = waitForExit(
            process, ready, "Proxy", LOG_PROXY_NAME, self._stopping
        )
        if not (was_ready or is_restart) or self._stopping.is_set():
            return

        if not self._restart_counter.countRestart():
            loguru.logger.critical(
                "Proxy ended {} times in a row, each within {} s of being ready, "
                "shutting down",
                WRAPPER_MAX_RESTARTS + 1,
                WRAPPER_STABLE_TIME,
            )
            self._on_give_up()
            return

        loguru.logger.info(
            "Restarting the proxy ({} of {} in a row)",
            self._restart_counter.count,
            WRAPPER_MAX_RESTARTS,
        )
        try:
            new_process, new_ready = self._spawnProcess(is_restart=True)
        except ProxyStoppingError:
            return
        except OSError as error:
            loguru.logger.critical("Proxy cannot be started: {}", error)
            self._on_give_up()
            return

        if waitForRestart("Proxy", new_process, new_ready, self._stopping):
            self._restart_counter.markReady()
