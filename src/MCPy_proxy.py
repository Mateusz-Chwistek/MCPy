import argparse
import asyncio
import collections.abc
import dataclasses
import hmac
import importlib.machinery
import importlib.util
import json
import logging
import os
import pathlib
import socket
import sys
import types
import typing

import fastmcp
import fastmcp.client.transports
import fastmcp.exceptions
import fastmcp.server.auth
import fastmcp.tools
import httpx2
import mcp.types
import pydantic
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

# Code shared with the tools, loaded from MCPy_common.py
common: types.ModuleType = _loadCommon()

# Values shared with the runner
constants: types.ModuleType = common.constants

#################### Logging ####################

# Logs what the proxy does
logger: logging.Logger = logging.getLogger("proxy")

# Level of the "Error calling tool" record fastmcp writes for every error
# returned to a client. The proxy logs the reason itself, so it is dropped
_DUPLICATE_LOG_LEVEL: int = logging.DEBUG

#################### Tools ####################

# URL of the MCP endpoint of a tool. The connection goes to its unix socket, so
# the host is never looked up
_TOOL_URL: str = f"http://localhost{constants.PROXY_MCP_PATH}"


@dataclasses.dataclass
class ToolState:
    """
    State of one tool, as the runner reported it last.
    """

    # Number of the current process of the tool
    generation: int
    # PROXY_STATE_READY, PROXY_STATE_RESTARTING or PROXY_STATE_UNAVAILABLE
    state: str


class ToolStates:
    """
    Latest state of every tool, from the last tool list of the runner.
    Calls wait here for their tool to come back after it broke off.
    """

    def __init__(self) -> None:
        """
        Create an empty set of states.
        """

        self._states: dict[int, ToolState] = {}
        self._changed: asyncio.Condition = asyncio.Condition()

    async def update(self, entries: list[dict[str, typing.Any]]) -> None:
        """
        Replace all states with the ones of a new tool list and wake every
        waiting call.

        :param entries: The tools of the list sent by the runner.
        :type entries: list[dict[str, Any]]
        """

        async with self._changed:
            self._states = {
                entry["id"]: ToolState(entry["generation"], entry["state"])
                for entry in entries
            }
            self._changed.notify_all()

    def get(self, tool_id: int) -> ToolState:
        """
        Return the current state of a tool.

        :param tool_id: Id of the tool.
        :type tool_id: int

        :return: Its state.
        :rtype: ToolState

        :raises KeyError: When the runner never listed the tool.
        """

        return self._states[tool_id]

    async def waitFor(
        self,
        tool_id: int,
        predicate: collections.abc.Callable[[ToolState], bool],
        timeout: float,
    ) -> bool:
        """
        Wait until the state of a tool matches ``predicate``.

        :param tool_id: Id of the tool.
        :type tool_id: int

        :param predicate: Check of the state.
        :type predicate: Callable[[ToolState], bool]

        :param timeout: Seconds to wait at most.
        :type timeout: float

        :return: True when the state matches, False after ``timeout``.
        :rtype: bool
        """

        try:
            async with asyncio.timeout(timeout), self._changed:
                await self._changed.wait_for(lambda: predicate(self._states[tool_id]))
        except TimeoutError:
            return False
        return True


class RunnerChannel:
    """
    Connection of the proxy to the runner, which sends a new tool list on
    every change and receives ``kill_tool`` requests.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        states: ToolStates,
    ) -> None:
        """
        Wrap an open connection to the runner.

        :param reader: Read end of the connection.
        :type reader: asyncio.StreamReader

        :param writer: Write end of the connection.
        :type writer: asyncio.StreamWriter

        :param states: Updated from every tool list that comes in.
        :type states: ToolStates
        """

        self._reader: asyncio.StreamReader = reader
        self._writer: asyncio.StreamWriter = writer
        self._states: ToolStates = states
        # Processes already asked to be killed, as (tool id, generation)
        self._killed: set[tuple[int, int]] = set()

    async def readToolList(self) -> list[dict[str, typing.Any]] | None:
        """
        Read the next tool list of the runner.

        :return: The tools of the list, or ``None`` when the runner closed
            the connection.
        :rtype: list[dict[str, Any]] | None

        :raises ValueError: When the message is too long or not JSON.
        :raises TypeError: When the message is not a tool list.
        """

        line: bytes = await self._reader.readline()
        if not line:
            return None

        message: typing.Any = json.loads(line)
        if not isinstance(message, dict) or not isinstance(message.get("tools"), list):
            raise TypeError("the runner did not send a tool list")
        return message["tools"]

    async def followUpdates(self) -> None:
        """
        Apply every tool list of the runner until it closes the connection.

        :raises ValueError: When a message is too long or not JSON.
        :raises TypeError: When a message is not a tool list.
        """

        while (entries := await self.readToolList()) is not None:
            await self._states.update(entries)

    async def killTool(self, tool_id: int, generation: int) -> None:
        """
        Ask the runner to kill one process of a tool, only once per process.

        :param tool_id: Id of the tool.
        :type tool_id: int

        :param generation: Number of the process to kill.
        :type generation: int

        :raises OSError: When the connection to the runner is broken.
        """

        if (tool_id, generation) in self._killed:
            return
        self._killed.add((tool_id, generation))

        self._writer.write(
            f"{constants.PROXY_REQUEST_KILL_TOOL} {tool_id} {generation}\n".encode()
        )
        await self._writer.drain()


class BearerTokenVerifier(fastmcp.server.auth.TokenVerifier):
    """
    Token verifier that accepts exactly one bearer token, ``MCP_AUTH_TOKEN``.
    """

    def __init__(self, token: str) -> None:
        """
        Create a verifier for one token.

        :param token: The only token accepted.
        :type token: str
        """

        super().__init__()
        self._token: bytes = token.encode("utf-8")

    async def verify_token(self, token: str) -> fastmcp.server.auth.AccessToken | None:
        """
        Check a token sent by a client.

        :param token: The bearer token of the request.
        :type token: str

        :return: The access token when it matches, otherwise ``None``.
        :rtype: fastmcp.server.auth.AccessToken | None
        """

        # Constant time, so the token cannot be guessed from response times
        if not hmac.compare_digest(token.encode("utf-8"), self._token):
            return None
        return fastmcp.server.auth.AccessToken(
            token=token, client_id="mcpy-client", scopes=[]
        )


def _createHttpClientFactory(
    socket_path: str,
) -> collections.abc.Callable[..., httpx2.AsyncClient]:
    """
    Build the factory of HTTP clients that connect to one tool socket.

    :param socket_path: Unix socket of the tool.
    :type socket_path: str

    :return: Factory taking the keyword arguments fastmcp passes.
    :rtype: Callable[..., httpx2.AsyncClient]
    """

    def createHttpClient(**kwargs: typing.Any) -> httpx2.AsyncClient:
        """
        Create an HTTP client for the tool socket.

        :param kwargs: Headers, auth and redirect settings from fastmcp.
        :type kwargs: Any

        :return: The client.
        :rtype: httpx2.AsyncClient
        """

        # No read timeout, the call has the timeout of its manifest
        kwargs.pop("timeout", None)
        return httpx2.AsyncClient(
            transport=httpx2.AsyncHTTPTransport(uds=socket_path),
            timeout=httpx2.Timeout(constants.PROXY_CONNECT_TIMEOUT, read=None),
            **kwargs,
        )

    return createHttpClient


class ProxyTool(fastmcp.tools.Tool):
    """
    Tool shown to clients, whose calls go to the tool process.
    """

    tool_id: int
    socket_path: str
    # Seconds, None for no timeout
    call_timeout: int | None = None

    _states: ToolStates = pydantic.PrivateAttr()
    _channel: RunnerChannel = pydantic.PrivateAttr()

    @classmethod
    def fromEntry(
        cls,
        entry: dict[str, typing.Any],
        states: ToolStates,
        channel: RunnerChannel,
    ) -> "ProxyTool":
        """
        Create the tool from its entry in the tool list of the runner.

        :param entry: The entry.
        :type entry: dict[str, Any]

        :param states: States of all tools.
        :type states: ToolStates

        :param channel: Connection to the runner, for kills.
        :type channel: RunnerChannel

        :return: The tool.
        :rtype: ProxyTool

        :raises KeyError: When the entry misses a key.
        :raises pydantic.ValidationError: When a value of the entry has the
            wrong type.
        """

        tool: ProxyTool = cls(
            name=entry["name"],
            description=entry["description"],
            parameters=entry["parameters"],
            tool_id=entry["id"],
            socket_path=entry["socket"],
            call_timeout=entry["timeout"],
        )
        tool._states = states
        tool._channel = channel
        return tool

    async def _forward(
        self, arguments: dict[str, typing.Any]
    ) -> mcp.types.CallToolResult:
        """
        Send one call to the tool process, in a new MCP session.

        :param arguments: Arguments of the call.
        :type arguments: dict[str, Any]

        :return: The result as the tool returned it, errors included.
        :rtype: mcp.types.CallToolResult

        :raises Exception: When the connection to the tool cannot be opened
            or breaks.
        """

        transport: fastmcp.client.transports.StreamableHttpTransport = (
            fastmcp.client.transports.StreamableHttpTransport(
                _TOOL_URL,
                httpx_client_factory=_createHttpClientFactory(self.socket_path),
            )
        )
        is_log_reported: bool = False

        async def reportToolLog(
            message: mcp.types.LoggingMessageNotificationParams,
        ) -> None:
            """
            Report that the tool sent a log message over MCP, without its content.

            :param message: The log message of the tool.
            :type message: mcp.types.LoggingMessageNotificationParams
            """

            nonlocal is_log_reported
            # Once per call, the proxy has no log budget a flood could run into
            if not is_log_reported:
                is_log_reported = True
                logger.warning(
                    "Tool %r tried to send a log message to the proxy, dropped",
                    self.name,
                )

        # 0 turns off the timeout of the handshake, a busy tool may answer late
        async with fastmcp.Client(
            transport, init_timeout=0, log_handler=reportToolLog
        ) as client:
            return await client.call_tool_mcp(self.name, arguments)

    async def run(self, arguments: dict[str, typing.Any]) -> fastmcp.tools.ToolResult:
        """
        Run the call on the tool process.

        :param arguments: Arguments sent by the client.
        :type arguments: dict[str, Any]

        :return: The result of the tool.
        :rtype: fastmcp.tools.ToolResult

        :raises ToolError: When the tool is unavailable, does not come back
            after a restart, hits its timeout, cannot be reached or ends more
            than ``PROXY_MAX_CALL_RESENDS`` times during the call.
        """

        resend_count: int = 0
        while True:
            state: ToolState = self._states.get(self.tool_id)
            if state.state == constants.PROXY_STATE_UNAVAILABLE:
                raise fastmcp.exceptions.ToolError(
                    constants.TOOLS_UNAVAILABLE_MESSAGE.format(name=self.name),
                    # The runner has logged the give-up already, once is enough
                    log_level=logging.INFO,
                )

            if state.state != constants.PROXY_STATE_READY:
                if not await self._states.waitFor(
                    self.tool_id,
                    lambda new_state: (
                        new_state.state != constants.PROXY_STATE_RESTARTING
                    ),
                    constants.PROXY_RESTART_WAIT,
                ):
                    logger.error(
                        "Tool %r did not restart within %s s",
                        self.name,
                        constants.PROXY_RESTART_WAIT,
                    )
                    raise fastmcp.exceptions.ToolError(
                        f"Tool {self.name!r} did not restart within "
                        f"{constants.PROXY_RESTART_WAIT} s",
                        log_level=_DUPLICATE_LOG_LEVEL,
                    )
                continue

            generation: int = state.generation
            timeout_scope: asyncio.Timeout = asyncio.timeout(self.call_timeout)
            try:
                async with timeout_scope:
                    result: mcp.types.CallToolResult = await self._forward(arguments)
            except Exception as error:  # noqa: BLE001
                if timeout_scope.expired():
                    logger.warning(
                        "Tool %r hit its timeout of %s s, killing it",
                        self.name,
                        self.call_timeout,
                    )
                    await self._channel.killTool(self.tool_id, generation)
                    raise fastmcp.exceptions.ToolError(
                        f"Tool {self.name!r} timed out after {self.call_timeout} s",
                        log_level=_DUPLICATE_LOG_LEVEL,
                    ) from None

                # A crashed process shows up in the next tool list. One that still
                # runs means the call failed for another reason
                if not await self._states.waitFor(
                    self.tool_id,
                    lambda new_state, generation=generation: (
                        new_state.generation != generation
                        or new_state.state != constants.PROXY_STATE_READY
                    ),
                    constants.PROXY_CRASH_GRACE,
                ):
                    logger.error("Calling tool %r failed: %r", self.name, error)
                    raise fastmcp.exceptions.ToolError(
                        f"Calling tool {self.name!r} failed",
                        log_level=_DUPLICATE_LOG_LEVEL,
                    ) from None

                if resend_count >= constants.PROXY_MAX_CALL_RESENDS:
                    logger.error(
                        "Tool %r ended %d time(s) during one call, not sending it "
                        "again",
                        self.name,
                        resend_count + 1,
                    )
                    raise fastmcp.exceptions.ToolError(
                        f"Tool {self.name!r} ended {resend_count + 1} time(s) "
                        "during this call, which may have caused it, so the call "
                        "is not sent again",
                        log_level=_DUPLICATE_LOG_LEVEL,
                    ) from None

                resend_count += 1
                logger.warning(
                    "Tool %r ended during a call, which goes again once it is back "
                    "(%d of %d)",
                    self.name,
                    resend_count,
                    constants.PROXY_MAX_CALL_RESENDS,
                )
                continue

            return fastmcp.tools.ToolResult.from_mcp_result(result)


async def serve(
    listen_sockets: list[socket.socket], auth_token: str, allowed_hosts: list[str]
) -> int:
    """
    Connect to the runner, register its tools and serve them to clients.

    :param listen_sockets: TCP sockets created by the runner.
    :type listen_sockets: list[socket.socket]

    :param auth_token: Bearer token clients must send, empty for none.
    :type auth_token: str

    :param allowed_hosts: ``Host`` header values accepted besides the
        loopback ones and the address of the proxy.
    :type allowed_hosts: list[str]

    :return: Exit code, 1 when the connection to the runner is lost.
    :rtype: int
    """

    try:
        reader: asyncio.StreamReader
        writer: asyncio.StreamWriter
        reader, writer = await asyncio.open_unix_connection(
            constants.PROXY_RUNNER_SOCKET, limit=constants.PROXY_MAX_MESSAGE_LENGTH
        )
    except OSError:
        logger.exception("Cannot connect to the runner")
        return 1

    states: ToolStates = ToolStates()
    channel: RunnerChannel = RunnerChannel(reader, writer, states)
    try:
        entries: list[dict[str, typing.Any]] | None = await channel.readToolList()
    except (ValueError, TypeError):
        logger.exception("Cannot read the tool list of the runner")
        return 1
    if entries is None:
        logger.error("The runner closed the connection before sending the tools")
        return 1
    await states.update(entries)

    mcp_server: fastmcp.FastMCP = fastmcp.FastMCP(
        name="MCPy", auth=BearerTokenVerifier(auth_token) if auth_token else None
    )
    entry: dict[str, typing.Any]
    for entry in entries:
        try:
            mcp_server.add_tool(ProxyTool.fromEntry(entry, states, channel))
        except (pydantic.ValidationError, KeyError):
            logger.exception("Skipping tool %r", entry.get("name"))
    logger.info("Serving %d tool(s)", len(entries))

    server: uvicorn.Server = common.ReadyServer(
        uvicorn.Config(
            mcp_server.http_app(
                path=constants.PROXY_MCP_PATH,
                # Checks Host on every request against DNS rebinding,
                # which "auto" would skip here
                host_origin_protection=True,
                allowed_hosts=allowed_hosts,
            ),
            # Keeps the logging of MCPy_common instead of the one of uvicorn
            log_config=None,
            access_log=False,
        )
    )
    serve_task: asyncio.Task[None] = asyncio.create_task(
        server.serve(sockets=listen_sockets)
    )
    updates_task: asyncio.Task[None] = asyncio.create_task(channel.followUpdates())
    await asyncio.wait({serve_task, updates_task}, return_when=asyncio.FIRST_COMPLETED)

    if not updates_task.done():
        # The server stopped on SIGTERM
        updates_task.cancel()
        return 0

    error: BaseException | None = updates_task.exception()
    if error is not None:
        logger.error("Broken message from the runner", exc_info=error)
    else:
        logger.error("Lost the connection to the runner")
    server.should_exit = True
    await serve_task
    return 1


def main() -> None:
    """
    Restrict the process like a tool, then serve every tool over MCP on the TCP
    sockets of the runner.

    Exits with code 1 when the connection to the runner fails or is lost.
    """

    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        description="Serve the MCPy tools to MCP clients."
    )
    parser.add_argument(
        "--fd",
        required=True,
        type=int,
        action="append",
        help="Listening TCP socket from the runner, once per socket.",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        dest="allowed_hosts",
        help="Host header value accepted besides the loopback ones, once per value.",
    )
    common.addLimitArguments(parser)
    arguments: argparse.Namespace = parser.parse_args()

    common.setupLogging()
    # Every request to a tool would log one INFO line
    logging.getLogger("httpx2").setLevel(logging.WARNING)

    # Out of the environment, so nothing that dumps it later shows the token
    auth_token: str = os.environ.pop("MCP_AUTH_TOKEN", "")

    try:
        common.restrictProcess(arguments)
    except (OSError, ValueError):
        logger.exception("Cannot restrict the process of the proxy")
        sys.exit(1)

    # Family and type are read from the descriptor itself
    listen_sockets: list[socket.socket] = [
        socket.socket(fileno=fd) for fd in arguments.fd
    ]
    sys.exit(asyncio.run(serve(listen_sockets, auth_token, arguments.allowed_hosts)))


if __name__ == "__main__":
    main()
