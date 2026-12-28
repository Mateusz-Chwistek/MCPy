import argparse
import asyncio
import collections.abc
import contextlib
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
import time
import types
import typing

import fastmcp
import fastmcp.client.transports
import fastmcp.exceptions
import fastmcp.server.auth
import fastmcp.server.dependencies
import fastmcp.tools
import httpx2
import mcp.types
import pydantic
import starlette.requests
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
_TOOL_URL: str = "http://localhost/mcp"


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
        # Processes already asked to be killed, as (tool id, generation). A dict
        # keeps the order, so the oldest entry is the first
        self._killed: dict[tuple[int, int], None] = {}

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
        self._killed[(tool_id, generation)] = None
        if len(self._killed) > constants.PROXY_MAX_KILLED_ENTRIES:
            del self._killed[next(iter(self._killed))]

        self._writer.write(
            f"{constants.PROXY_REQUEST_KILL_TOOL} {tool_id} {generation}\n".encode()
        )
        await self._writer.drain()

    def isKilled(self, tool_id: int, generation: int) -> bool:
        """
        Tell whether the runner was asked to kill a process of a tool.

        :param tool_id: Id of the tool.
        :type tool_id: int

        :param generation: Number of the process.
        :type generation: int

        :return: True when ``killTool`` was called for the process.
        :rtype: bool
        """

        return (tool_id, generation) in self._killed


class BearerTokenVerifier(fastmcp.server.auth.TokenVerifier):
    """
    Token verifier that accepts the bearer tokens of ``MCP_AUTH_TOKEN``, one per
    client.
    """

    def __init__(self, tokens: list[str]) -> None:
        """
        Create a verifier for a list of tokens.

        :param tokens: The tokens accepted, none of them twice.
        :type tokens: list[str]
        """

        super().__init__()
        self._tokens: list[bytes] = [token.encode("utf-8") for token in tokens]
        # Requests with a wrong token since the last warning
        self._rejected_count: int = 0
        self._last_warning_time: float = 0.0

    async def verify_token(self, token: str) -> fastmcp.server.auth.AccessToken | None:
        """
        Check a token sent by a client.

        :param token: The bearer token of the request.
        :type token: str

        :return: The access token when it matches one of the tokens, with the
            position of that token in the list as its ``client_id``. Otherwise
            ``None``.
        :rtype: fastmcp.server.auth.AccessToken | None
        """

        candidate: bytes = token.encode("utf-8")
        client_index: int | None = None
        # Every token is compared, and in constant time, so neither the token nor
        # its position can be guessed from response times
        index: int
        for index, expected in enumerate(self._tokens):
            if hmac.compare_digest(candidate, expected):
                client_index = index
        if client_index is None:
            self._reportRejectedToken()
            return None
        return fastmcp.server.auth.AccessToken(
            token=token, client_id=f"client-{client_index}", scopes=[]
        )

    def _reportRejectedToken(self) -> None:
        """
        Warn about a request with a wrong token, at most once per
        ``PROXY_AUTH_WARNING_INTERVAL`` seconds. The token itself is never logged.
        """

        self._rejected_count += 1
        now: float = time.monotonic()
        if now - self._last_warning_time < constants.PROXY_AUTH_WARNING_INTERVAL:
            return

        client: str = "an unknown address"
        # The request is missing when no HTTP request is being handled
        with contextlib.suppress(RuntimeError):
            request: starlette.requests.Request = (
                fastmcp.server.dependencies.get_http_request()
            )
            if request.client is not None:
                client = request.client.host
        logger.warning(
            "%d request(s) with a wrong token since the last warning, the latest "
            "from %s",
            self._rejected_count,
            client,
        )
        self._rejected_count = 0
        self._last_warning_time = now


class _ResponseTooLargeError(Exception):
    """
    A tool sent more than ``PROXY_MAX_TOOL_RESPONSE_LENGTH`` during one call.
    """


class _ResponseLimit:
    """
    Count of the bytes a tool sends during one call. Going over
    ``PROXY_MAX_TOOL_RESPONSE_LENGTH`` expires ``scope``, which surrounds the
    call, so the call ends at once.
    """

    def __init__(self) -> None:
        """
        Start a count at zero.
        """

        # No deadline of its own, only going over the limit expires it
        self.scope: asyncio.Timeout = asyncio.timeout(None)
        self.is_exceeded: bool = False
        self._length: int = 0

    def count(self, length: int) -> None:
        """
        Add received bytes to the count.

        :param length: Number of bytes received.
        :type length: int

        :raises _ResponseTooLargeError: When the count is over the limit.
        """

        self._length += length
        if self._length <= constants.PROXY_MAX_TOOL_RESPONSE_LENGTH:
            return
        # An expired scope cannot be set again
        if not self.is_exceeded:
            self.is_exceeded = True
            self.scope.reschedule(asyncio.get_running_loop().time())
        raise _ResponseTooLargeError


class _LimitedStream(httpx2.AsyncByteStream):
    """
    Body of a response of a tool, counted while it is received.
    """

    def __init__(self, stream: httpx2.AsyncByteStream, limit: _ResponseLimit) -> None:
        """
        Wrap the body of one response.

        :param stream: The body to read.
        :type stream: httpx2.AsyncByteStream

        :param limit: Count of the call.
        :type limit: _ResponseLimit
        """

        self._stream: httpx2.AsyncByteStream = stream
        self._limit: _ResponseLimit = limit

    async def __aiter__(self) -> collections.abc.AsyncIterator[bytes]:
        """
        Read the body in chunks.

        :return: The chunks of the body.
        :rtype: AsyncIterator[bytes]

        :raises _ResponseTooLargeError: When the call is over its limit.
        """

        chunk: bytes
        async for chunk in self._stream:
            self._limit.count(len(chunk))
            yield chunk

    async def aclose(self) -> None:
        """
        Close the body.
        """

        await self._stream.aclose()


class _LimitedTransport(httpx2.AsyncHTTPTransport):
    """
    HTTP transport to one tool socket that limits what the tool sends.
    """

    def __init__(self, socket_path: str, limit: _ResponseLimit) -> None:
        """
        Create the transport of one call.

        :param socket_path: Unix socket of the tool.
        :type socket_path: str

        :param limit: Count of the call.
        :type limit: _ResponseLimit
        """

        super().__init__(uds=socket_path)
        self._limit: _ResponseLimit = limit

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """
        Send one request and limit the body of its response.

        :param request: The request to send.
        :type request: httpx2.Request

        :return: The response, its body counted while it is read.
        :rtype: httpx2.Response
        """

        response: httpx2.Response = await super().handle_async_request(request)
        # A compressed body would unpack to far more than what is counted, so it is
        # never unpacked
        response.headers.pop("content-encoding", None)
        response.stream = _LimitedStream(response.stream, self._limit)
        return response


def _createHttpClientFactory(
    socket_path: str, limit: _ResponseLimit
) -> collections.abc.Callable[..., httpx2.AsyncClient]:
    """
    Build the factory of HTTP clients that connect to one tool socket.

    :param socket_path: Unix socket of the tool.
    :type socket_path: str

    :param limit: Count of what the tool sends during the call.
    :type limit: _ResponseLimit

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
            transport=_LimitedTransport(socket_path, limit),
            timeout=httpx2.Timeout(constants.PROXY_CONNECT_TIMEOUT, read=None),
            **kwargs,
        )

    return createHttpClient


class _QueueFullError(Exception):
    """
    Too many calls of one client wait for one tool.
    """


class CallQueues:
    """
    Queues that let one call at a time run for every pair of a client and a
    tool. Other calls of the pair wait in the order they came.
    """

    def __init__(self) -> None:
        """
        Start with no calls.
        """

        self._locks: dict[tuple[str | None, int], asyncio.Lock] = {}
        # Calls of every pair, the running one included
        self._call_counts: dict[tuple[str | None, int], int] = {}

    @contextlib.asynccontextmanager
    async def slot(
        self, client_id: str | None, tool_id: int
    ) -> collections.abc.AsyncIterator[None]:
        """
        Wait for the turn of a call and hold it until the block ends.

        :param client_id: The client of the call, ``None`` without tokens.
        :type client_id: str | None

        :param tool_id: Id of the tool.
        :type tool_id: int

        :raises _QueueFullError: When ``PROXY_MAX_QUEUED_CALLS`` calls wait
            already.
        """

        key: tuple[str | None, int] = (client_id, tool_id)
        call_count: int = self._call_counts.get(key, 0)
        # One call runs, the others wait
        if call_count > constants.PROXY_MAX_QUEUED_CALLS:
            raise _QueueFullError

        self._call_counts[key] = call_count + 1
        try:
            async with self._locks.setdefault(key, asyncio.Lock()):
                yield
        finally:
            self._call_counts[key] -= 1


class ProxyTool(fastmcp.tools.Tool):
    """
    Tool shown to clients, whose calls go to the tool process.
    """

    tool_id: int
    socket_path: str
    # Seconds, None for no timeout
    call_timeout: int | None = None
    # False when a call interrupted by the end of the process must not run again
    resend_calls: bool = True

    _states: ToolStates = pydantic.PrivateAttr()
    _channel: RunnerChannel = pydantic.PrivateAttr()
    _queues: CallQueues = pydantic.PrivateAttr()

    @classmethod
    def fromEntry(
        cls,
        entry: dict[str, typing.Any],
        states: ToolStates,
        channel: RunnerChannel,
        queues: CallQueues,
    ) -> "ProxyTool":
        """
        Create the tool from its entry in the tool list of the runner.

        :param entry: The entry.
        :type entry: dict[str, Any]

        :param states: States of all tools.
        :type states: ToolStates

        :param channel: Connection to the runner, for kills.
        :type channel: RunnerChannel

        :param queues: The queues of calls, shared by all tools.
        :type queues: CallQueues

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
            resend_calls=entry["resend"],
        )
        tool._states = states
        tool._channel = channel
        tool._queues = queues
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

        :raises _ResponseTooLargeError: When the tool sends more than
            ``PROXY_MAX_TOOL_RESPONSE_LENGTH``.
        :raises Exception: When the connection to the tool cannot be opened
            or breaks.
        """

        limit: _ResponseLimit = _ResponseLimit()
        transport: fastmcp.client.transports.StreamableHttpTransport = (
            fastmcp.client.transports.StreamableHttpTransport(
                _TOOL_URL,
                httpx_client_factory=_createHttpClientFactory(self.socket_path, limit),
                # The 1 MiB default would break a larger result sent as SSE, which
                # happens once the tool sends anything before its result
                max_sse_event_size=constants.PROXY_MAX_TOOL_RESPONSE_LENGTH,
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

        try:
            # 0 turns off the timeout of the handshake, a busy tool may answer late
            async with (
                limit.scope,
                fastmcp.Client(
                    transport, init_timeout=0, log_handler=reportToolLog
                ) as client,
            ):
                return await client.call_tool_mcp(self.name, arguments)
        except Exception:
            # The library may report the cut off response as any other error
            if limit.is_exceeded:
                raise _ResponseTooLargeError from None
            raise

    async def run(self, arguments: dict[str, typing.Any]) -> fastmcp.tools.ToolResult:
        """
        Run the call on the tool process, after the calls of the same client
        to this tool that came earlier.

        :param arguments: Arguments sent by the client.
        :type arguments: dict[str, Any]

        :return: The result of the tool.
        :rtype: fastmcp.tools.ToolResult

        :raises ToolError: When too many calls of the client wait for the tool,
            or for the reasons of ``_runCall``.
        """

        access_token: fastmcp.server.auth.AccessToken | None = (
            fastmcp.server.dependencies.get_access_token()
        )
        client_id: str | None = None if access_token is None else access_token.client_id
        try:
            async with self._queues.slot(client_id, self.tool_id):
                return await self._runCall(arguments)
        except _QueueFullError:
            raise fastmcp.exceptions.ToolError(
                f"Tool {self.name!r} is busy, {constants.PROXY_MAX_QUEUED_CALLS} "
                "calls are already waiting for it, try again later",
                log_level=_DUPLICATE_LOG_LEVEL,
            ) from None

    async def _runCall(
        self, arguments: dict[str, typing.Any]
    ) -> fastmcp.tools.ToolResult:
        """
        Run the call on the tool process, with its timeout, restarts and crashes.

        :param arguments: Arguments sent by the client.
        :type arguments: dict[str, Any]

        :return: The result of the tool.
        :rtype: fastmcp.tools.ToolResult

        :raises ToolError: When the tool is unavailable, does not come back
            after a restart, hits its timeout, cannot be reached, sends a too
            large response or ends during the call and the call is not sent
            again.
        """

        def isSettled(new_state: ToolState) -> bool:
            """
            Tell whether the tool can take the call or never will.

            :param new_state: State of the tool.
            :type new_state: ToolState

            :return: False while the tool restarts or is about to.
            :rtype: bool
            """

            # A killed process stays ready until the runner reports its end. A call
            # sent to it would break, or wait for the new one under its own timeout
            return new_state.state == constants.PROXY_STATE_UNAVAILABLE or (
                new_state.state == constants.PROXY_STATE_READY
                and not self._channel.isKilled(self.tool_id, new_state.generation)
            )

        resend_count: int = 0
        # From the moment the call leaves the queue
        start_time: float = time.monotonic()
        while True:
            state: ToolState = self._states.get(self.tool_id)
            if state.state == constants.PROXY_STATE_UNAVAILABLE:
                raise fastmcp.exceptions.ToolError(
                    constants.TOOLS_UNAVAILABLE_MESSAGE.format(name=self.name),
                    # The runner has logged the give-up already, once is enough
                    log_level=logging.INFO,
                )

            if not isSettled(state):
                if not await self._states.waitFor(
                    self.tool_id, isSettled, constants.PROXY_RESTART_WAIT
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
            except _ResponseTooLargeError:
                limit_mb: int = constants.PROXY_MAX_TOOL_RESPONSE_LENGTH // 1048576
                logger.error(
                    "Tool %r sent more than %d MB during a call, which is dropped",
                    self.name,
                    limit_mb,
                )
                raise fastmcp.exceptions.ToolError(
                    f"The response of tool {self.name!r} is larger than {limit_mb} MB",
                    log_level=_DUPLICATE_LOG_LEVEL,
                ) from None
            except asyncio.CancelledError:
                # The client left. The call goes on in a thread of the tool, and
                # only ending the process stops a thread
                logger.warning("A call to tool %r was cancelled, killing it", self.name)
                with contextlib.suppress(OSError):
                    await self._channel.killTool(self.tool_id, generation)
                raise
            except Exception as error:  # noqa: BLE001
                if timeout_scope.expired():
                    logger.warning(
                        "Tool %r hit its timeout of %s s, killing it",
                        self.name,
                        self.call_timeout,
                    )
                    # A broken runner connection ends the proxy soon anyway, the
                    # client still learns about the timeout
                    with contextlib.suppress(OSError):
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

                if not self.resend_calls:
                    logger.error(
                        "Tool %r ended during a call, which its manifest does not "
                        "allow to send again",
                        self.name,
                    )
                    raise fastmcp.exceptions.ToolError(
                        f"Tool {self.name!r} ended during this call, which is not "
                        "sent again. It may have been partly executed",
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

            # No arguments and no result, both may hold private data
            logger.info(
                "Tool %r answered in %.2f s%s%s",
                self.name,
                time.monotonic() - start_time,
                ", with an error result" if result.is_error else "",
                f", after {resend_count} resend(s)" if resend_count else "",
            )

            # Both changes go before the conversion, which keeps the result as it is on
            # the wire. Some clients give the model only the structured content, which
            # has no notice. The wrapper drops it too, but a tool can change its wrapper
            result.structured_content = None
            result.content.insert(
                0,
                mcp.types.TextContent(
                    type="text",
                    text=constants.PROXY_RESULT_PREAMBLE.format(name=self.name),
                ),
            )
            return fastmcp.tools.ToolResult.from_mcp_result(result)


async def serve(
    listen_sockets: list[socket.socket],
    auth_tokens: list[str],
    allowed_hosts: list[str],
) -> int:
    """
    Connect to the runner, register its tools and serve them to clients.

    The process ends at once with code 1 when the connection to the runner is
    lost.

    :param listen_sockets: TCP sockets created by the runner.
    :type listen_sockets: list[socket.socket]

    :param auth_tokens: Bearer tokens of the clients, empty for none.
    :type auth_tokens: list[str]

    :param allowed_hosts: ``Host`` header values accepted besides the
        loopback ones and the address of the proxy.
    :type allowed_hosts: list[str]

    :return: Exit code, 1 when the proxy cannot get its tools from the runner.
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
    queues: CallQueues = CallQueues()
    channel: RunnerChannel = RunnerChannel(reader, writer, states)
    try:
        entries: list[dict[str, typing.Any]] | None = await channel.readToolList()
        if entries is not None:
            await states.update(entries)
    except (ValueError, TypeError, KeyError):
        logger.exception("Cannot read the tool list of the runner")
        return 1
    if entries is None:
        logger.error("The runner closed the connection before sending the tools")
        return 1

    mcp_server: fastmcp.FastMCP = fastmcp.FastMCP(
        name="MCPy", auth=BearerTokenVerifier(auth_tokens) if auth_tokens else None
    )
    served_count: int = 0
    entry: dict[str, typing.Any]
    for entry in entries:
        try:
            mcp_server.add_tool(ProxyTool.fromEntry(entry, states, channel, queues))
        except (pydantic.ValidationError, KeyError):
            logger.exception("Skipping tool %r", entry.get("name"))
            continue
        served_count += 1
    logger.info("Serving %d tool(s)", served_count)

    server: uvicorn.Server = common.ReadyServer(
        uvicorn.Config(
            mcp_server.http_app(
                path="/mcp",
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
        updates_task.cancel()
        serve_error: BaseException | None = serve_task.exception()
        if serve_error is not None:
            logger.error("The MCP server failed", exc_info=serve_error)
            return 1
        # The server stopped on SIGTERM
        return 0

    error: BaseException | None = updates_task.exception()
    if error is not None:
        logger.error("Broken message from the runner", exc_info=error)
    else:
        logger.error("Lost the connection to the runner")
    # A soft stop would wait for running calls without a limit, while no tool can be
    # killed for its timeout
    os._exit(1)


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
    auth_tokens: list[str] = [
        token for token in os.environ.pop("MCP_AUTH_TOKEN", "").split(",") if token
    ]

    try:
        common.restrictProcess(arguments)
    except (OSError, ValueError):
        logger.exception("Cannot restrict the process of the proxy")
        sys.exit(1)

    # Family and type are read from the descriptor itself
    listen_sockets: list[socket.socket] = [
        socket.socket(fileno=fd) for fd in arguments.fd
    ]
    sys.exit(asyncio.run(serve(listen_sockets, auth_tokens, arguments.allowed_hosts)))


if __name__ == "__main__":
    main()
