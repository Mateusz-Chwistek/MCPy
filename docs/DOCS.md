# MCPy - Code Reference #

**Version:** `1.0.0`

For the design of the server as a whole, see [MCPy_architecture.md](MCPy_architecture.md).

- [Runner](#runner-srcmcpy_runnerpy) - `src/MCPy_runner.py`
- [Shared process code](#shared-process-code-srcmcpy_commonpy) - `src/MCPy_common.py`
- [Tool process](#tool-process-srcmcpy_toolpy) - `src/MCPy_tool.py`
- [Proxy](#proxy-srcmcpy_proxypy) - `src/MCPy_proxy.py`
- [Constants](#constants-srchelpersconstantspy) - `src/helpers/constants.py`
- [Settings](#settings-srchelperssettings_helperspy) - `src/helpers/settings_helpers.py`
- [Logger setup](#logger-setup-srchelperslogging_helperspy) - `src/helpers/logging_helpers.py`
- [Tool discovery](#tool-discovery-srchelperstools_helperspy) - `src/helpers/tools_helpers.py`
- [Tool users](#tool-users-srchelpersusers_helperspy) - `src/helpers/users_helpers.py`
- [UID registry](#uid-registry-srchelpersregistry_helperspy) - `src/helpers/registry_helpers.py`
- [Dependencies](#dependencies-srchelpersdependencies_helperspy) - `src/helpers/dependencies_helpers.py`
- [Sockets](#sockets-srchelperssocket_helperspy) - `src/helpers/socket_helpers.py`
- [Network isolation](#network-isolation-srchelpersnetwork_helperspy) - `src/helpers/network_helpers.py`
- [Process handling](#process-handling-srchelpersprocess_helperspy) - `src/helpers/process_helpers.py`
- [Runtime state of a tool](#runtime-state-of-a-tool-srchelperstools_metapy) - `src/helpers/tools_meta.py`
- [Restart counting](#restart-counting-srchelpersrestart_helperspy) - `src/helpers/restart_helpers.py`
- [Proxy management](#proxy-management-srchelpersproxy_helperspy) - `src/helpers/proxy_helpers.py`

## Runner (`src/MCPy_runner.py`) ##

The **main process** of the container, started by `tini` (`init: true` in `compose.yaml`). It runs as `root` for its whole life.

### `main` ###

```python
def main() -> None
```

#### Description ####

Sets up and starts every tool and then the `proxy`, waits until `SIGTERM` or `SIGINT` and stops them all.

#### Notes ####

The startup order matters, several steps are security measures that have to happen **before anything runs as a tool user**:

1. Replace the default sink of `loguru` by one that does not show the values of variables in a traceback, so an unexpected error while the settings are read cannot print the token. Put `[runner]/` (`LOG_RUNNER_NAME`) in front of the origin of every record of the `runner`, records of tools and the `proxy` get their own name later. Set the `umask` to `022` (`WRAPPER_UMASK`), so a `--umask` of the container cannot make new folders open for everyone, and set the `core dump` limit (`RLIMIT_CORE`). Every process started later inherits the last two, and the **hard** limit stops tools from raising the core dump limit again.
2. Load the settings. This happens before `setupLogger`, so configuration errors reach the default console sink of `loguru`.
3. Set up logging and the handler of exceptions nobody caught in a thread (`setThreadErrorHandler`).
4. Create the `TCP` sockets of the `proxy`, so no tool can take the port first and receive the requests of the clients.
5. Close the folders every user can write to (`TOOLS_LOCKED_RUNTIME_DIRS`). Such a folder would let one tool fill the disk around its own data folder, or plant files another tool picks up.
6. Check that the container runs under a `seccomp` profile, check that no user other than `root` can change the code of the server, check that the original tool folders are private, find the tools and check their ports for conflicts. A tool could otherwise declare the port of the `proxy` or of another tool and take it first.
7. Add the `iptables` rules. This is done before the package installs, because they already run as tool users. Then give up `NET_ADMIN`, which nothing needs after this.
8. Check the `UID` registry.
9. For every tool: look up or pick its `UID`, create its user and copy its code. A new tool is registered **only after** its user exists, so a failed tool keeps no `UID`.
10. Install the dependencies and start the tools, both in thread pools.
11. Start the `proxy` and wait for a signal.

**Error handling**

- A tool that fails a step is **skipped** and the others keep going.
- A problem that affects every tool stops the runner with exit code **1**, e.g. a missing tools directory, a broken registry, a port conflict, missing `NET_ADMIN` or `SETPCAP`, a container without a `seccomp` profile, or server code that other users can change. A broken registry would mix up the `UIDs`, users and data of all tools.
- A `proxy` that cannot start or ends too often also stops the runner with exit code **1**.
- Any unhandled exception of the main thread is logged as `CRITICAL` and ends the process with exit code **1**. From the installs on, the tools are stopped first. Before that nothing runs yet, and the `loguru.logger.catch` decorator is enough.
- An unhandled exception of any other thread is logged as `CRITICAL` with the thread name and stops the runner with exit code **1** as well. The runner would otherwise keep running with a part of it dead, e.g. a tool nobody restarts. The restart policy in `compose.yaml` then starts the container again.

**Shutdown**

`docker stop` sends `SIGTERM`, which is mapped to `signal.default_int_handler`, so it stops the runner the same way as `Ctrl+C`. The order is:

1. The `proxy` is killed with `SIGKILL` right away. It has nothing to save, and it could otherwise still ask for a tool to be killed and restarted.
2. All tools get `SIGTERM` and share one `WRAPPER_STOP_TIMEOUT` to finish their work, then they are killed.
3. The sockets are closed.

Together this takes a little over `WRAPPER_STOP_TIMEOUT` at most, which is well below the **10 s** after which `docker stop` kills the container. Further `SIGTERM` and `SIGINT` signals are ignored meanwhile, so they cannot interrupt the cleanup. A client with a running call loses its connection and gets no result.

This works from the moment the installs begin, so a start can be interrupted. In that case every tool is stopped, also one that is still starting. All of them share one `WRAPPER_STOP_TIMEOUT` and are then killed. Before the installs no tool runs, and `SIGTERM` ends the runner at once.

The runner ends with `os._exit`. A normal exit of `Python` would wait for the threads of installs that are still running, up to `DEPENDENCIES_INSTALL_TIMEOUT`. An interrupted `uv` is killed together with the container, and the next start runs the install again.

The nested function `shutDown` is called when the `proxy` is given up and when a thread of the runner fails. It sets the exit code to **1** and sends `SIGTERM` to the runner itself. The kernel delivers the signal to the main thread and wakes it, whichever thread called the function. Once the runner is being stopped it does nothing.

A given-up tool **stays** in the list of started tools with `is_available` set to `False`.

### `startTools` ###

```python
def startTools(
    pending_tools_meta: list[ToolMeta], reload_packages: bool
) -> list[ToolMeta]
```

#### Description ####

Installs the dependencies of the tools and starts them, then returns those that are running. A tool that fails is skipped.

#### Notes ####

- Installs run in a pool of `DEPENDENCIES_MAX_PARALLEL_INSTALLS` threads, starts in a pool with one thread per `CPU` core. A tool is submitted for start as soon as its own install finishes, so one slow install does not hold back the others.
- The requirements are read from the **copy** of the tool, because the tool user cannot read the original.
- `main` sorts the returned tools by id before it passes them to the `proxy`. Installs end in any order, and a client list in the same order on every start keeps the prompt cache of `LLM` clients.
- An exception, e.g. the `KeyboardInterrupt` of a signal, leaves the function at once. Installs and starts that have not begun are cancelled, the running ones go on in their threads.

### `startTool` ###

```python
def startTool(tool_meta: ToolMeta) -> None
```

#### Description ####

Creates the socket of a tool and starts its process on it. Runs in the tool pool, so tools start in parallel.

#### Notes ####

When the process cannot be started, the socket is closed and its file removed before the exception is passed on.

## Shared process code (`src/MCPy_common.py`) ##

Code loaded into **every tool process** and into the `proxy`. A tool process needs none of the runner code, so this file imports only the standard library and `uvicorn`.

The scripts run with `python -I`, so their folder is not on `sys.path`. This is why files are loaded **by path** instead of with a plain import.

### `_loadConstants` ###

```python
def _loadConstants() -> types.ModuleType
```

#### Description ####

Loads `helpers/constants.py` by its path.

#### Notes ####

Importing the `helpers` package would also import `loguru` and the runner code, so only the constants file is loaded.

### `writeMessage` ###

```python
def writeMessage(text: str) -> None
```

#### Description ####

Sends one message to the runner as **one line**.

#### Notes ####

Backslashes and newlines are escaped, so a multi-line message (*e.g. a traceback*) stays on one line. The runner reverses the escaping in `_unescapeMessage`. A lock keeps the lines of different threads from mixing. The output goes to the original `sys.stdout.buffer`, the pipe to the runner, because `sys.stdout` itself is redirected into logging.

The process runs with `-u`, so that pipe has no buffer, and a signal that comes during a long write makes it write only part of the line. The write is repeated until the whole line is out, otherwise the rest would be lost and the next line would be glued to it.

### `MessageHandler` ###

```python
class MessageHandler(logging.Handler)
```

#### Description ####

Logging handler that sends every record to the runner as one message. A record that cannot be sent goes to `handleError`.

### `StreamToLogger` ###

```python
class StreamToLogger(io.TextIOBase)
```

#### Description ####

Text stream that turns every written line into a log record. It replaces `sys.stdout` and `sys.stderr`, so `print` reaches the runner as a log line instead of raw text.

#### Notes ####

- `write` logs every **complete** line and keeps the rest until the next write. Empty lines are dropped.
- The records use `stacklevel=2`, so the log shows the code that called `print`, not the stream itself.
- `flush` logs the text that is still waiting for its newline.
- Text without a newline is logged once it grows to `WRAPPER_MAX_LINE_LENGTH` characters, so a progress bar without newlines never waits in memory without a limit.
- `encoding` is `utf-8` and `errors` is `backslashreplace`, the same as `writeMessage` uses. Some libraries read them before they write.

### Uncaught exceptions ###

```python
def _logUncaughtException(
    exception_type: type[BaseException],
    exception: BaseException,
    traceback: types.TracebackType | None,
) -> None
```

```python
def _logThreadException(arguments: threading.ExceptHookArgs) -> None
```

#### Description ####

Hooks for `sys.excepthook` and `threading.excepthook`. An exception of the main thread is logged as `CRITICAL`, one of any other thread as `ERROR` with the thread name.

### `setupLogging` ###

```python
def setupLogging() -> None
```

#### Description ####

Routes all logs, warnings and console output of the process to the runner.

#### Notes ####

- The line format is `LEVEL|logger:function:line|message`.
- `logging.raiseExceptions` is turned off, because a broken pipe would otherwise make `logging` print its own errors to `sys.stderr`, which is redirected back into `logging`.
- `fastmcp` installs its own `rich` handlers on import and stops propagation. Both are undone.

### `_buildSeccompFilter` ###

```python
def _buildSeccompFilter() -> list[tuple[int, int, int, int]]
```

#### Description ####

Builds the classic `BPF` program of the `seccomp` filter, which blocks new processes and programs while threads stay allowed.

#### Notes ####

Every check is a comparison followed by a return, so a jump skips only a few instructions and needs no labels.

1. A system call of another `ABI` (*e.g. 32-bit*) **kills the process**, because its numbers mean other calls.
2. Every call of the `x32` `ABI` is denied. It reaches the same calls under numbers with an extra bit set, which would slip past the list.
3. Every call of `_DENIED_SYSCALLS` is denied with `EPERM`: starting a program, starting a process, moving to other `CPU` cores, creating `System V IPC` objects and creating memory files (`memfd_create`, `memfd_secret`). `System V IPC` objects outlive the process, and both they and memory files hold memory that no `rlimit` counts. The list also holds calls that the default profile of `Docker` denies anyway (`unshare`, `setns`, `io_uring_*`, `bpf`, `keyctl`, `add_key`, `request_key`, `userfaultfd`, `perf_event_open`, `ptrace`, `process_vm_*`), in case that profile shrinks.
4. `clone3` is reported as missing (`ENOSYS`), so `glibc` falls back to `clone`. `clone3` passes its flags in memory, which a filter cannot read.
5. `clone` is allowed only with `CLONE_THREAD`, i.e. when it creates a thread.
6. Everything else is allowed.

> ⚠️ **WARNING** The system call numbers are those of **`x86_64`**. On another architecture `blockNewProcesses` refuses to install the filter.

### `blockNewProcesses` ###

```python
def blockNewProcesses() -> None
```

#### Description ####

Installs the filter of `_buildSeccompFilter` on the process.

#### Notes ####

The filter covers every thread (`TSYNC`), threads started later inherit it, and it **cannot be removed**. `PR_SET_NO_NEW_PRIVS` is set first. It is required to install a filter without `root`, and it also stops `setuid` programs from gaining rights.

### `restrictBinding` ###

```python
def restrictBinding(port: int | None) -> None
```

#### Description ####

Limits `TCP` binding to a single port, or to none, with a `Landlock` ruleset. It covers `IPv4` and `IPv6`. From `ABI 6` on, the ruleset also stops connecting to abstract unix sockets created outside the domain of the process.

#### Notes ####

- Port **0** stays denied as well, because looping over the ephemeral ports the kernel hands out would reach a chosen port in the end.
- Outgoing connections are not restricted.
- The ruleset cannot be removed, and threads started later inherit it.
- `Landlock` needs **ABI 4** or newer (*Linux 6.7*).
- The process must have **exactly one thread**. `landlock_restrict_self` restricts only the calling thread, and the flag for all threads needs a newer kernel than `ABI 4`.
- It relies on `no_new_privs`, which `blockNewProcesses` has already set.
- The abstract socket scope (`LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET`) needs **ABI 6** (*Linux 6.12*). On an older kernel the `scoped` field is left out of the structure that is passed to the kernel, which does not know it, and the scope is not set. This is not an error, `warnAboutAbstractSockets` warns about it once in the `runner`.

### `ctypes` structures ###

```python
class _LandlockRulesetAttr(ctypes.Structure)
```

```python
class _LandlockNetPortAttr(ctypes.Structure)
```

```python
class _SockFilter(ctypes.Structure)
```

```python
class _SockFprog(ctypes.Structure)
```

#### Description ####

Mirrors of the kernel structures `landlock_ruleset_attr`, `landlock_net_port_attr`, `sock_filter` and `sock_fprog`.

### `addLimitArguments` / `restrictProcess` ###

```python
def addLimitArguments(parser: argparse.ArgumentParser) -> None
```

```python
def restrictProcess(arguments: argparse.Namespace) -> None
```

#### Description ####

`addLimitArguments` declares the command line arguments the runner passes to every tool and `proxy` process. `restrictProcess` applies them to the running process, then blocks new processes and binding of other `TCP` ports.

#### Notes ####

- Soft and hard limits get the **same** value. A process without `root` can lower a hard limit but never raise it again.
- `--memory-bytes` sets both `RLIMIT_AS` and `RLIMIT_DATA`.
- `Python` ignores `SIGXFSZ`, so a write above `--max-file-bytes` fails with `OSError` instead of killing the process.
- `CPU` cores are set per thread, so every thread that already exists gets them. Threads started later inherit them.
- The order matters: the cores are set before the filter, which blocks `sched_setaffinity`, and the filter is installed before `restrictBinding`, which needs `no_new_privs`.

### `ReadyServer` ###

```python
class ReadyServer(uvicorn.Server)
```

#### Description ####

`uvicorn.Server` that sends `WRAPPER_READY_MARKER` to the runner once it accepts connections. Nothing is sent when the startup fails.

#### Notes ####

The marker is not sent when the server is being stopped already, e.g. because the service of the tool failed while the server was starting. Such a tool counts as not started and is skipped.

## Tool process (`src/MCPy_tool.py`) ##

The **wrapper** around one tool. The runner starts it as the tool user with the interpreter of the server.

### `_loadCommon` ###

```python
def _loadCommon() -> types.ModuleType
```

#### Description ####

Loads `MCPy_common.py` by its path. `MCPy_proxy.py` has the same function.

### `importTool` ###

```python
def importTool(tool_dir: pathlib.Path) -> types.ModuleType
```

#### Description ####

Imports `tool.py` as a module of the `mcpy_tool` package (`WRAPPER_PACKAGE`).

#### Notes ####

The tool folder is not added to `sys.path` and is not imported by its own name, which may contain spaces or dots. An empty package with the folder as its search location is created instead, so relative imports in `tool.py` (`from .helpers import ...`) resolve inside the folder.

### `watchService` ###

```python
def watchService(
    run_service: collections.abc.Callable[[], typing.Any],
    server: uvicorn.Server,
    service_stopped: threading.Event,
) -> None
```

#### Description ####

Runs `runService` of the tool and stops the whole tool when it ends.

#### Notes ####

A service is expected to run as long as the tool does, so **both** an exception and a normal return stop the server. `BaseException` is caught, so `sys.exit` inside a service is noticed too.

Running calls get `WRAPPER_STOP_TIMEOUT` to finish, then the process ends with `os._exit`. The server would otherwise wait for them without a limit, and the thread of a call cannot be stopped. Until the process ends, the tool looks ready to the runner while its service is gone. The `proxy` sends a call that was cut off once more, unless the manifest sets `resend` to `false`.

### `UnavailableMiddleware` ###

```python
class UnavailableMiddleware(fastmcp.server.middleware.Middleware)
```

#### Description ####

Answers every tool call with `TOOLS_UNAVAILABLE_MESSAGE`. Used once the runner has given up a tool.

#### Notes ####

The error is logged at `INFO`, because the runner has already logged the give-up.

### `DropUnknownArgumentsMiddleware` ###

```python
class DropUnknownArgumentsMiddleware(fastmcp.server.middleware.Middleware)
```

#### Description ####

Removes arguments that `runTool` does not take, which small models now and then add.

#### Notes ####

The dropped names are logged. A **missing** argument still fails the call.

### `loadTool` ###

```python
def loadTool(
    tool_dir: pathlib.Path,
) -> tuple[fastmcp.FastMCP, collections.abc.Callable[[], typing.Any] | None]
```

#### Description ####

Imports a tool and wraps its `runTool` in a `FastMCP` server.

#### Notes ####

- The process **exits with code 1** when the tool cannot be imported, `runTool` is missing, `runService` is not callable or `runTool` cannot be turned into an `MCP` tool.
- `strict_input_validation` is off, so slightly malformed arguments are accepted, e.g. *`"5"` for a number*.
- `mask_error_details` is on, so a client does not get the message of an exception raised by a tool, only the message of a `ToolError`.
- `DropUnknownArgumentsMiddleware` is always added. `fastmcp` refuses a `runTool` with `**kwargs`, so such a tool cannot be served at all.
- The process also exits when the manifest does not match `runTool`, see `findParameterMismatches`.

### `findParameterMismatches` ###

```python
def findParameterMismatches(
    tool_dir: pathlib.Path, tool_parameters: dict[str, typing.Any]
) -> list[str]
```

#### Description ####

Compares the parameters of the manifest with the ones `runTool` takes and returns one message per mismatch.

#### Notes ####

- A parameter of the manifest that `runTool` does not take is a mismatch, because the wrapper would drop it before `runTool` gets it.
- A **required** parameter of `runTool` (*one without a default*) that the manifest does not have is a mismatch, because no client would ever send it.
- A parameter of `runTool` with a default may be left out of the manifest. Parameters `fastmcp` fills in itself, e.g. `Context`, are not compared.
- `tool_parameters` is the schema `fastmcp` builds from the signature, so it is read from the same place that later checks the arguments.

### `main` ###

```python
def main() -> None
```

#### Description ####

Imports the tool, starts its service in a thread and serves `runTool` over `MCP` on the socket passed by the runner.

#### Notes ####

> ⚠️ **WARNING** The order in this function is a **security boundary**. Nothing the tool user can change may run before `restrictProcess`.

1. Set up logging. Everything imported so far comes from the server and belongs to `root`.
2. Restrict the process.
3. Only now add the packages folder of the tool with `site.addsitedir`. The tool user can change these packages, and their `.pth` files run right there. The folder is **appended**, so the packages of the server come first.
4. Load the tool.
5. Start `runService` in a daemon thread, which does not keep the process alive once the server stops.
6. Serve until stopped.

With `--unavailable` the tool is not imported and every call returns an error. The exit code is **1** when the restrictions fail, the tool cannot be loaded or its service ends.

## Proxy (`src/MCPy_proxy.py`) ##

Sits between the clients and the tools. It runs as the `mcpy` user and is restricted like a tool.

### `ToolState` / `ToolStates` ###

```python
@dataclasses.dataclass
class ToolState
```

```python
class ToolStates
```

#### Description ####

`ToolState` is the state of one tool as the runner reported it last: the number of its process and `ready`, `restarting` or `unavailable`. `ToolStates` holds all of them.

#### Notes ####

- `update` replaces all states with the ones of a new tool list and wakes every waiting call.
- `get` raises `KeyError` for a tool the runner never listed.
- `waitFor` blocks until the state of a tool matches a predicate and returns `False` after the timeout. Calls wait here for their tool to come back after it broke off.

### `RunnerChannel` ###

```python
class RunnerChannel
```

#### Description ####

Connection of the `proxy` to the runner. The runner sends a new tool list on every change, the `proxy` sends `kill_tool` requests.

#### Notes ####

- `readToolList` returns `None` when the runner closed the connection.
- `followUpdates` applies every following list until then.
- `killTool` asks only **once** per process. Several calls may hit their timeout on the same one, so the sent `(tool id, generation)` pairs are remembered. `isKilled` tells whether a process is among them. At most `PROXY_MAX_KILLED_ENTRIES` pairs are kept, the oldest are forgotten first. They belong to processes that ended long ago, so nothing asks about them any more.

### `BearerTokenVerifier` ###

```python
class BearerTokenVerifier(fastmcp.server.auth.TokenVerifier)
```

#### Description ####

Accepts the bearer tokens of `MCP_AUTH_TOKEN`, one per client.

#### Notes ####

The token sent is compared with **every** token of the list, with `hmac.compare_digest`. It takes the same time wherever they differ and the comparison does not stop at the first match, so neither the token nor its place in the list can be guessed from the response times.

The `client_id` of the access token is `client-<position of the token in the list>`. `ProxyTool.run` uses it as the client of `CallQueues`, so the token itself is never stored.

A request with a wrong token gets `401` and is logged as a **warning** with the address it came from (`_reportRejectedToken`). The warning comes at most once per `PROXY_AUTH_WARNING_INTERVAL` seconds and says how many requests were rejected since the previous one, so a flood of them cannot fill the log. The token sent is never logged. A request with **no** token is answered with `401` and not logged.

### `_ResponseLimit`, `_LimitedTransport`, `_LimitedStream` ###

```python
class _ResponseLimit
class _LimitedTransport(httpx2.AsyncHTTPTransport)
class _LimitedStream(httpx2.AsyncByteStream)
```

#### Description ####

Limit what a tool sends during one call to `PROXY_MAX_TOOL_RESPONSE_LENGTH`.

#### Notes ####

- The bytes of **all responses** of a call are counted together, **while they are received**, so a large response is never read whole.
- The `Content-Encoding` header is **removed**. Otherwise a small compressed body would be unpacked into far more than was counted.
- Going over the limit expires `_ResponseLimit.scope`, which surrounds the call. The `mcp` library could keep waiting for a response otherwise, e.g. by reconnecting.
- `_forward` then raises `_ResponseTooLargeError`, whatever the library raised.
- `_forward` raises the `max_sse_event_size` of the transport to `PROXY_MAX_TOOL_RESPONSE_LENGTH`. A tool answers with plain `JSON`, but once it sends anything before its result, e.g. a log message, the answer comes as `SSE`, and the **1 MiB** default of the library would break any larger result.

### `_createHttpClientFactory` ###

```python
def _createHttpClientFactory(
    socket_path: str, limit: _ResponseLimit
) -> collections.abc.Callable[..., httpx2.AsyncClient]
```

#### Description ####

Builds the factory of `HTTP` clients that connect to one tool socket.

#### Notes ####

The timeout passed by `fastmcp` is dropped. Only connecting is limited (`PROXY_CONNECT_TIMEOUT`), there is **no read timeout**, because the call is limited by the timeout of the manifest. The host in `_TOOL_URL` is never looked up, the connection goes to the unix socket.

### `ProxyTool` ###

```python
class ProxyTool(fastmcp.tools.Tool)
```

#### Description ####

Tool shown to clients, whose calls go to the tool process.

#### Notes ####

- Arguments are passed on **unchecked**, the tool process checks them in lax mode.
- `call_timeout` is in seconds, `None` means no timeout.
- `resend_calls` is the `resend` of the manifest.
- `fromEntry` builds the tool from its entry in the tool list. It raises `KeyError` for a missing key and `pydantic.ValidationError` for a value of the wrong type.
- `_forward` opens a **new `MCP` session** for every call and returns the result as the tool sent it, errors included. `init_timeout=0` turns off the timeout of the handshake, because a busy tool may answer late.
- Log messages a tool sends over `MCP` are **dropped**. Without an own `log_handler` the client would write them to the log as the `proxy`. Only a warning naming the tool is logged, **once per call**.

### `CallQueues` ###

```python
class CallQueues
```

#### Description ####

One call at a time for every pair of a client and a tool. Other calls of the pair wait in the order they came.

#### Notes ####

- The client is the `client_id` of the access token, which is the place of the token in `MCP_AUTH_TOKEN`. Without tokens it is `None`, so all clients are one.
- `slot` is an async context manager. It waits for the turn and holds it until the block ends, also when the block fails or is cancelled.
- When `PROXY_MAX_QUEUED_CALLS` calls of the pair wait already, `slot` raises `_QueueFullError` at once.
- A call that waits and is cancelled leaves the queue. It was not sent to the tool, so nothing is killed.
- The queue has no time limit of its own. Every call ahead ends within its timeout. A tool without a timeout in its manifest that hangs blocks the calls behind it until its client cancels.

### `ProxyTool.run` ###

```python
async def run(self, arguments: dict[str, typing.Any]) -> fastmcp.tools.ToolResult
```

#### Description ####

Runs a call on the tool process, after the calls of the same client to this tool that came earlier.

#### Notes ####

`run` only waits for its turn in `CallQueues` and turns a full queue into a `ToolError`: `Tool '<name>' is busy, <PROXY_MAX_QUEUED_CALLS> calls are already waiting for it, try again later`. The rest is done by `_runCall`, so the timeout counts from the start of the call and not from its place in the queue, and the turn is kept through restarts and sending the call again.

`_runCall` handles restarts, timeouts and crashes. Its loop works on the latest state of the tool:

- **`unavailable`** - fails at once with `TOOLS_UNAVAILABLE_MESSAGE`.
- **`restarting`** - waits up to `PROXY_RESTART_WAIT` seconds, then fails.
- **`ready`**, but the process was already asked to be killed (`RunnerChannel.isKilled`) - waits the same way. The runner still lists such a process as ready for a moment, and the next call of the queue comes exactly then. It would break with the process, or wait for the new one under its own timeout.
- **`ready`** - forwards the call under the timeout of the manifest.

A call that the client **cancels** while it runs on the tool makes the `proxy` ask the runner to kill that process too, and then the cancellation goes on. The call in the tool runs in a thread, which only ending the process stops. The request is sent once per process, so many cancelled calls kill it once. The `mcp` library treats a lost connection as a cancellation only for clients of protocol `2026-07-28` or newer, not for those that start with `initialize`.

The result that comes back, an error of the tool included, gets a text block with `PROXY_RESULT_PREAMBLE` as the **first** item of `content`. It is added before the result is converted, because `ToolResult.from_mcp_result` keeps the result as it is on the wire. `structured_content` is not changed.

When a forwarded call raises:

A response over `PROXY_MAX_TOOL_RESPONSE_LENGTH` fails the call **at once**. The tool is not killed and the call is not sent again. Otherwise:

1. **The timeout expired** - the runner is asked to kill that process and the call fails. A broken connection to the runner does not change the message, the client still learns about the timeout. It is **not** sent again.
2. **Otherwise** - the `proxy` waits up to `PROXY_CRASH_GRACE` seconds for the runner to report that the process ended. If the same process stays ready, the call failed for another reason and returns an error.
3. **The process did end** - without `resend_calls` the call fails with a message saying it may have been partly executed. Otherwise it is sent again, at most `PROXY_MAX_CALL_RESENDS` times, and after that it fails with a message saying the call may have caused the crash.

A call that returns logs one `INFO` line with the tool, the time from leaving the queue, and whether the result is an error or the call was sent again, e.g. `Tool 'greeting' answered in 0.60 s`. Arguments and results are not logged, they may hold private data.

Errors the `proxy` has already logged use `_DUPLICATE_LOG_LEVEL` (`DEBUG`), which hides the second *"Error calling tool"* record of `fastmcp`.

### `serve` ###

```python
async def serve(
    listen_sockets: list[socket.socket], auth_tokens: list[str], allowed_hosts: list[str]
) -> int
```

#### Description ####

Connects to the runner, registers its tools and serves them to clients.

#### Notes ####

- Tools are registered **once**, from the first list. A tool with an incomplete entry is skipped. `Serving N tool(s)` counts only the registered ones.
- A broken first list, the states of the tools included, ends the `proxy` with exit code **1** and an error in the log, not a raw traceback.
- `host_origin_protection=True` checks the `Host` header of **every** request against `DNS rebinding`. The value `"auto"` would check only on a loopback address, which the `proxy` behind a `Docker` port is not.
- `log_config=None` keeps the logging of `MCPy_common.py` instead of the one of `uvicorn`.
- The server and the reading of tool lists run side by side. If the server stops first, the exit code is **0** after `SIGTERM`, and **1** with the exception in the log when the server failed. If the connection to the runner is lost or sends a broken message, the process ends **at once** with exit code **1** and the runner restarts it. Waiting for the running calls could take forever, because a `proxy` without the runner cannot have a tool killed for its timeout.

### `main` ###

```python
def main() -> None
```

#### Description ####

Restricts the process like a tool, then serves every tool of the runner over `MCP` on the sockets passed by the runner.

#### Notes ####

- The logger of `httpx2` is raised to `WARNING`, otherwise every request to a tool logs one `INFO` line.
- `MCP_AUTH_TOKEN` is **removed** from `os.environ` right away, so code that dumps the environment later does not show it. `/proc/<pid>/environ` still does, to `mcpy` and `root`.
- The family and type of each socket are read from the file descriptor itself.

## Constants (`src/helpers/constants.py`) ##

All fixed values of the server. Names are grouped by a prefix that matches the section header.

> ⚠️ **WARNING** This file is loaded into every tool process, so **nothing outside the standard library** may be imported in it.

### Tools ###

- `TOOLS_DIR` - folder scanned for tools at startup. Its parent must belong to `root` with mode `700`, so tool users reach only their own copy of a tool, never the original.
- `TOOLS_CODE_DIR` - every tool is copied at startup to `<TOOLS_CODE_DIR>/<user name>/<tool name>`, e.g. *`/run/mcpy/tools/mcpy_100001/greeting`*, and runs from that copy.
- `TOOLS_CODE_DIR_MODE` - owner `root`, group the tool user, so the tool can read its copy but not change it.
- `TOOLS_MAX_MANIFEST_SIZE` - the definitions of all tools travel to the `proxy` in one message of at most `PROXY_MAX_MESSAGE_LENGTH`. A message over that limit makes the `proxy` stop, so one huge manifest would stop the whole server. The `runner` reads at most this many bytes of a manifest.
- `TOOLS_MAX_MANIFEST_DEPTH` - a manifest with about 250 levels of nested objects and lists still loads, but the `proxy` can then no longer send the tool list, so clients would get **no tools at all**. The limit stays well below that.
- `TOOLS_MIN_PORT` - lower ports belong to system services such as `SSH`, and `Docker` lets every user of the container bind them.
- `TOOLS_NAME_PATTERN` - tool names recommended by the `MCP` specification. A tool with another name is skipped.
- `TOOLS_DATA_DIR`, `TOOLS_DATA_SUBDIR` - the writable folder of a tool, also its working directory, `HOME` and `TMPDIR`, is `<TOOLS_DATA_DIR>/<user name>/<TOOLS_DATA_SUBDIR>`, e.g. *`/app_store/tool_data/mcpy_100001/data`*.
- `TOOLS_DATA_HOLDER_MODE` - mode of the folder around it, owner `root`, group the tool user. Another tool can `stat` it, so the tool must not be able to change anything about it.
- `TOOLS_DATA_DIR_MODE` - owner `root`, group the tool user, so the tool writes in the folder but cannot change its mode.
- `TOOLS_ENVIRONMENT` - environment of everything run as a tool user. Nothing is taken from the runner, whose environment may hold secrets. A tool loads its own settings from a `.env` file in its folder. `MALLOC_ARENA_MAX` is set because `glibc` gives every thread its own **64 MB** of address space by default, which would eat up the memory limit of a tool with many threads.
- `TOOLS_LOCKED_RUNTIME_DIRS` - `Docker` mounts these writable for everyone when the container starts, so the image cannot close them and the runner does it.
- `TOOLS_UNAVAILABLE_MESSAGE` - written for the model. *"Unavailable"* alone reads as temporary, and a model would keep calling the tool.

**`TOOLS_DEFAULT_LIMITS`** is used when a manifest has no `limits` key or leaves a value out. `memory_mb`, `cpus` and `max_open_files` are capped to what the container has.

**`TOOLS_LIMIT_RANGES`** holds the lowest and highest value of every limit, checked in `_parseManifest`. The lowest ones come from tests: below them a tool fails before it starts, or starts and fails every call. The highest ones catch typos, e.g. a `max_file_mb` of `2^44` does not fit the `rlim_t` of the kernel and made the tool crash with `OverflowError`.

- `memory_mb` - address space and private writable memory in `MB`. `RAM` itself cannot be limited without `cgroups`, `Linux` ignores `RLIMIT_RSS`.
- `cpus` - number of `CPU` cores the process may run on.
- `max_file_mb` - largest file the process may write, in `MB`.
- `max_threads` - threads of the tool user, counted together. New processes are blocked anyway.
- `max_open_files` - open file descriptors.

### Tool process ###

- `WRAPPER_CORE_DUMP_LIMIT` - bytes of `RLIMIT_CORE` for the runner and everything it starts. **0 is not enough**, because the kernel ignores it when core dumps are piped to a program (*e.g. `apport`*).
- `WRAPPER_MAX_RESTARTS` - restarts in a row a tool or the `proxy` gets, one more end gives it up.
- `WRAPPER_STABLE_TIME` - seconds a process has to work after it was ready, so that its end resets the count.
- `WRAPPER_STOP_TIMEOUT` - seconds the processes get after `SIGTERM` before they are killed. Also used as the limit when waiting for their threads.
- `WRAPPER_MAX_LINE_LENGTH` - longer output lines are cut.
- `WRAPPER_LOG_WINDOW`, `WRAPPER_LOG_BUDGET`, `WRAPPER_LOG_MIN_LINE_SIZE` - a tool writing more than the budget within the window is killed. The budget is below the line length, so a cut line is always over it.

### Proxy ###

- `PROXY_USER` - created in the `Dockerfile`, with `SOCKETS_GROUP` as its group.
- `PROXY_LIMITS` - same keys as `TOOLS_DEFAULT_LIMITS` without `cpus`, because the `proxy` may run on every core. It needs one file descriptor per client connection and one per call in progress.
- `PROXY_CRASH_GRACE` - seconds a tool has, after a call to it broke off, to show up as ended in the tool list.
- `PROXY_MAX_KILLED_ENTRIES` - kill requests the `proxy` remembers, so the memory does not grow with every timeout over the life of the process.
- `PROXY_MAX_CALL_RESENDS` - without it, a call that crashes the tool every time would run again until the tool is given up.
- `PROXY_MAX_TOOL_RESPONSE_LENGTH` - without it, one large response takes the `proxy` over its `memory_mb` and breaks the calls of every tool.
- `PROXY_MAX_MESSAGE_LENGTH` - longest message of the runner, i.e. the tool list with all manifests.
- `PROXY_MAX_QUEUED_CALLS` - calls of one client that may wait for one tool. More would pile up behind a slow tool without end, so the next one is refused.
- `PROXY_RESULT_PREAMBLE` - text block put in front of every result of a tool, `{name}` is the tool name. The isolation of the processes does not reach the model, which may read orders in a result.
- `PROXY_MAX_REQUEST_LENGTH` - longest request of the `proxy` the runner reads.

### Dependencies ###

- `DEPENDENCIES_DIR` - packages of every tool, installed with `uv pip install --target`.
- `DEPENDENCIES_CACHE_DIR` - temporary `uv` cache of every install, deleted when the install ends, so a tool cannot plant packages for the next one.
- `DEPENDENCIES_DIR_MODE` - only the tool user can enter its packages and cache during an install.
- `DEPENDENCIES_PACKAGES_MODE` - `chmod` mode of the packages outside an install, with owner `root` and the group of the tool user.
- `DEPENDENCIES_CONSTRAINTS_FILE` - versions of every server package, written by `uv pip freeze` in the `Dockerfile`.
- `DEPENDENCIES_INSTALL_TIMEOUT` - covers downloading and building packages.
- `DEPENDENCIES_MAX_PROCESSES` - processes and threads of a tool user during an install. It is about **20** times the peak measured for 15 packages built from source at once on 8 cores (**54**). One install can use at most half of the default `PID` limit of the container (`pids_limit: 2048`), so a fork bomb in one build cannot starve everything else. The limit counts per install, so `DEPENDENCIES_MAX_PARALLEL_INSTALLS` installs together may reach `4096`, which is above `pids_limit`. Fork bombs in two builds running at the same time can still use up the process ids of the whole container.
- `DEPENDENCIES_COMMAND_TIMEOUT` - one `chown` or `chmod` of the packages, or killing the processes of a tool user.

### Other groups ###

- `NETWORK_CHAIN` - `iptables` chain with the rules for tool users, rebuilt on every start.
- `NETWORK_DOCKER_DNS` - `DNS` server `Docker` runs inside every container on a user-defined network.
- `SETTINGS_PREFIX` - environment variables with this prefix are read by the server. Unknown ones only log a warning.
- `SETTINGS_MIN_TOKEN_LENGTH` - shortest token of `MCP_AUTH_TOKEN`. `secrets.token_urlsafe(32)` gives **43** characters.
- `SOCKETS_FILE_MODE` - owner and group can connect, others cannot, because connecting needs write permission.
- `LOG_DIR` / `LOG_DIR_MODE` - written by the runner only. Only `root` can read the logs, which hold the output of every tool.
- `LOG_LEVEL` - level of the log **file**. The console level comes from `MCP_VERBOSE_LEVEL`.
- `LOG_VERBOSE_LEVELS` - maps `MCP_VERBOSE_LEVEL` to a `loguru` level, `None` turns console logging off.
- `LOG_DIAGNOSE` - `False` keeps variable values, secrets included, out of tracebacks.
- `LOG_RUNNER_NAME` / `LOG_PROXY_NAME` - names of the server processes in the log origin, shown in square brackets like tool names, e.g. `[runner]/<logger>`. No tool may take them.
- `USERS_MIN_UID` - far above the `UIDs` used on the host. Tool `UIDs` start right above it, so the first tool user is `mcpy_100001`.
- `USERS_MAX_UID` - `4294967295` is `(uid_t)-1`, reserved as *"no user"*, so the maximum is one below it.

## Settings (`src/helpers/settings_helpers.py`) ##

### `SettingSpec` ###

```python
class SettingSpec(typing.TypedDict)
```

#### Description ####

Declaration of one setting read from an environment variable.

#### Notes ####

- `type` - the raw text is converted to it before the validator sees it.
- `validator` - `None` when the type alone is enough.
- `default` - used only by optional settings.
- `is_secret` - the value never reaches the log.

### `REQUIRED_SETTINGS` / `OPTIONAL_SETTINGS` ###

#### Description ####

The declarations of all settings.

#### Notes ####

A **required** setting must be declared, even if empty, or the runner does not start. An empty value still has to pass the type and the validator. An **optional** setting falls back to its default when it is missing or empty.

- `MCP_AUTH_TOKEN` *(required)* - bearer tokens clients must send, separated by commas, one per client. Declared empty, the `proxy` runs without authentication. Commas without a token are an error, not an empty list. Because it is required, a missing or misspelled variable cannot turn authentication off.
- `MCP_VERBOSE_LEVEL` - console verbosity.
- `MCP_RELOAD_PACKAGES` - reinstall the packages of all tools.
- `MCP_HOST` - address the `proxy` listens on inside the container. `0.0.0.0` is needed for a port published by `Docker`.
- `MCP_PORT` - port of the `proxy`.
- `MCP_ALLOWED_HOSTS` - `Host` header values accepted besides `localhost`, `127.0.0.1`, `::1` and the address the connection came in on.

### Validators ###

```python
def _isVerboseLevel(value: str) -> bool
```

```python
def _isPort(value: int) -> bool
```

```python
def _isAuthTokenList(value: list[str]) -> bool
```

```python
def _isHostList(value: list[str]) -> bool
```

#### Description ####

- `_isVerboseLevel` - a key of `LOG_VERBOSE_LEVELS`, in any letter case. `setupLogger` looks the level up in upper case.
- `_isPort` - between **1** and **65535**.
- `_isAuthTokenList` - empty, or every token has at least `SETTINGS_MIN_TOKEN_LENGTH` characters, no whitespace and appears once. Two equal tokens would be one client.
- `_isHostList` - no entry contains whitespace or `/`, and none is a bare `*`, which would let every `Host` through.

### `_convertValue` ###

```python
def _convertValue(raw_value: str, value_type: type) -> typing.Any
```

#### Description ####

Converts the text of an environment variable to the declared type.

#### Notes ####

Booleans are parsed by hand and accept only `true` or `false` in any letter case, because `bool("false")` is `True`. A list is written as comma separated entries, empty ones are dropped. A value that has only empty entries (*e.g. `,`*) raises `ValueError`.

### `loadSettings` ###

```python
def loadSettings() -> dict[str, typing.Any]
```

#### Description ####

Reads, converts and validates all declared settings from the environment.

#### Notes ####

- Every problem is collected first and reported in **one** error, so a broken configuration can be fixed in one go.
- A secret is shown as `<hidden>` inside error messages.
- Nothing is logged here, except the error itself, because the logger is set up only once the settings are known. The values are logged by `logSettings`.

### `logSettings` ###

```python
def logSettings(settings: dict[str, typing.Any]) -> None
```

#### Description ####

Logs the value of every setting, with `(default)` after a value that was not given, and a warning for every unknown variable with `SETTINGS_PREFIX`, as these are most likely typos.

#### Notes ####

- Called right after `setupLogger`, so the lines reach the log file and follow `MCP_VERBOSE_LEVEL`.
- A secret is shown as `<hidden>`.

## Logger setup (`src/helpers/logging_helpers.py`) ##

### `setupLogger` ###

```python
def setupLogger(verbose_level: str) -> None
```

#### Description ####

Sets up `loguru` with a console sink and a rotating file sink in `LOG_DIR`.

#### Notes ####

The folder is created if missing and closed to everyone but `root`. The default sink of `loguru`, which logs everything from `DEBUG` up to `stderr`, is removed first. The level `NONE` leaves the console without logs, the file is still written. At the end `_removeOldLogs` runs.

### `_removeOldLogs` ###

```python
def _removeOldLogs(log_directory: pathlib.Path) -> None
```

#### Description ####

Keeps only the newest `LOG_KEEP_LAST_LOGS` files `log-*.log`, the one just opened included. Each removed file is logged.

#### Notes ####

- `loguru` removes old files only when a file reaches `LOG_ROTATION_SIZE`. A server restarted every day with less log than that would add a file on each new day, and none would ever be removed.
- Files are ordered by the time of their last write, the same way `loguru` orders them. Other files in the folder are not touched.

### `setThreadErrorHandler` ###

```python
def setThreadErrorHandler(on_error: collections.abc.Callable[[], None]) -> None
```

#### Description ####

Sets `threading.excepthook`, so an exception nobody caught in a thread of the runner is logged as `CRITICAL` with the thread name and the traceback. Then `on_error` is called.

#### Notes ####

- The default hook of `Python` writes only to `stderr`, so the log file would not show the exception.
- The thread names tell what failed: `watch-<tool name>`, `output-<tool name>`, `uv-<user name>`, `watch-proxy`, `proxy-channel` and `proxy-requests`.

## Tool discovery (`src/helpers/tools_helpers.py`) ##

### `Tool` ###

```python
@dataclasses.dataclass(frozen=True)
class Tool
```

#### Description ####

A tool found in the tools directory, described by its manifest. The dataclass is frozen.

#### Notes ####

`limits` holds `TOOLS_DEFAULT_LIMITS` merged with the values of the manifest, already capped. `port` is the only `TCP` port the tool may bind, `None` means no port at all. `resend` is `False` only when the manifest says so. `getToolAsDict` builds the definition sent to the `proxy`: id, name, description, parameters, timeout and `resend`. Paths stay out, the `proxy` only needs what it shows to the client and what it enforces.

### `_measureDepth` ###

```python
def _measureDepth(value: typing.Any) -> int
```

#### Description ####

Counts how many levels of objects and lists a `JSON` value has.

#### Notes ####

It goes through the value level by level, because a recursive function would itself fail on a value nested too deep.

### `_parseManifest` ###

```python
def _parseManifest(manifest_path: pathlib.Path) -> dict[str, typing.Any]
```

#### Description ####

Reads a `manifest.json` and checks its keys, types and values.

#### Notes ####

- A file larger than `TOOLS_MAX_MANIFEST_SIZE`, or nested deeper than `TOOLS_MAX_MANIFEST_DEPTH`, raises `ValueError`, so the tool is skipped with an error in the log.
- A file that starts with a `BOM` (*added by some Windows editors*) is read normally.
- `$schema` in `parameters` has to be a string, because `jsonschema` fails with an unrelated `AttributeError` on any other type.
- `description` and `parameters` are required, `timeout`, `port`, `resend` and `limits` are optional.
- `timeout` must be positive, `port` between `TOOLS_MIN_PORT` and **65535**, and every limit inside its range of `TOOLS_LIMIT_RANGES`.
- Types are checked with `type()` instead of `isinstance()`, because `bool` is a subclass of `int`.
- `null` in an optional key means the same as a missing key.
- `parameters` must be a valid `JSON Schema` of type `object`. Clients get the schema as it is, so a broken one is caught here instead of by a client that then refuses the tool or the whole server.
- An unknown key and an unknown limit name are an **error**, a typo such as `timout` would otherwise silently turn the setting off.

### `_getAvailableMemoryMb` ###

```python
def _getAvailableMemoryMb() -> int
```

#### Description ####

Returns the memory limit of the `cgroup` of the container in `MB`, or the `RAM` of the machine when there is no limit.

### `_buildLimits` ###

```python
def _buildLimits(
    tool_name: str, manifest_limits: dict[str, int] | None
) -> dict[str, int]
```

#### Description ####

Merges the limits of a manifest into the defaults and caps them to what the container has.

#### Notes ####

`memory_mb`, `cpus` and `max_open_files` are capped, each with a warning. The cap of `max_open_files` is the inherited hard limit, which a process without `root` cannot exceed.

### `_rejectOutsideLinks` ###

```python
def _rejectOutsideLinks(tool_dir: pathlib.Path) -> None
```

#### Description ####

Refuses a tool with a symbolic link that leads out of its folder.

#### Notes ####

- The tool runs from a copy, where such a link would lead nowhere or to the original, which the tool user cannot read.
- An absolute link is refused even when it points inside the folder, because in the copy it still points to the original.
- A relative link is resolved with every link on its way, so `self -> .` followed by `self/../x` is caught too.
- A folder that cannot be listed is skipped here, copying the tool fails on it anyway.
- Hidden folders are not checked, because they are not copied, e.g. a `.venv` whose links point to the system `Python`. A hidden **link** is checked like any other, because it is copied.

### `removeOldToolCopies` ###

```python
def removeOldToolCopies() -> None
```

#### Description ####

Removes all tool copies of the previous start, also of tools that are gone from `TOOLS_DIR`. `TOOLS_CODE_DIR` lies in the container layer, so it outlives a restart.

### `hashToolCode` ###

```python
def hashToolCode(code_dir: pathlib.Path) -> str
```

#### Description ####

Hashes the code of a tool with `SHA-256`: every `.py` file, in subfolders too, and `requirements.txt`.

#### Notes ####

- `.env` and `manifest.json` are left out, so a change of settings or of the description does not count as new code.
- The copy from `copyToolCode` is hashed, so hidden folders and `__pycache__` are already gone.
- Files are sorted and every file adds its path and length before its content, so a renamed or moved file changes the hash.

### `listTools` ###

```python
def listTools() -> list[Tool]
```

#### Description ####

Finds all tools in `TOOLS_DIR`. Every subfolder with a valid `manifest.json` and a `tool.py` is a tool.

#### Notes ####

- Files, hidden folders (*e.g. caches of editors and linters*) and folders starting with `__` (*e.g. `__pycache__`*) are skipped, each with an `INFO` line, so a tool named that way does not vanish without a word.
- A folder that is a **symbolic link** is skipped with a warning. A `manifest.json`, `tool.py` or `requirements.txt` that is a symbolic link makes the tool skipped with an error, because the `runner` reads these files as `root`.
- A symbolic link anywhere in the tool that is absolute or leads out of its folder makes the tool skipped with an error, see `_rejectOutsideLinks`.
- A broken tool is skipped with an error in the log, so it never prevents the others from loading. This covers **any** exception, e.g. `RecursionError` from `json` on a manifest with tens of thousands of levels.
- A tool whose name is outside `TOOLS_NAME_PATTERN`, or equals `LOG_RUNNER_NAME` or `LOG_PROXY_NAME` in any letter case, is skipped with an error. The name is logged with `repr`.
- Folders are sorted, so every start assigns the **same ids** in alphabetical order. Ids are given only to tools that loaded, so adding or breaking one tool shifts the ids of the following ones.

### `checkPortConflicts` ###

```python
def checkPortConflicts(tools: list[Tool], proxy_port: int) -> None
```

#### Description ####

Makes sure no tool declares the port of the `proxy` and no two tools declare the same port. All conflicts are listed in one error.

### `checkToolsDirPrivate` ###

```python
def checkToolsDirPrivate() -> None
```

#### Description ####

Makes sure tool users cannot reach the original tool folders: the **parent** of `TOOLS_DIR` must belong to `root` and give no rights to the group or others.

### `copyToolCode` ###

```python
def copyToolCode(tool: Tool, user_name: str) -> pathlib.Path
```

#### Description ####

Copies a tool to a folder that its user can read but not change.

#### Notes ####

- A copy from the previous start may be outdated, so it is replaced.
- `__pycache__` folders and **hidden folders** (*e.g. `.git`, `.venv`, `.ruff_cache`*) are not copied. Hidden **files** are, so the `.env` of a tool reaches it.
- A failed `chmod` raises `OSError` with the message of `chmod`, which names the file. The exit code alone would say nothing.
- Symbolic links are copied **as links**, so the tool opens them with its own rights. `listTools` has already refused links that lead out of the tool.
- Anything that is not a file, a folder or a link (*a device, a pipe, a socket*) is **not copied**, with a warning in the log. The `runner` copies as `root`, and reading a device or a pipe could block the copy or fill the disk.
- `copytree` keeps the modes from the host, which may hide files from the group or carry `setuid` and `setgid` bits, so `chmod -R u=rwX,go=rX,u-s,g-s` is run afterwards.

## Tool users (`src/helpers/users_helpers.py`) ##

### `_runCommand` ###

```python
def _runCommand(command: list[str]) -> None
```

#### Description ####

Runs a command that manages users or groups and logs its error output when it fails, then raises the error again.

### `_addGroup` / `_addUser` / `_deleteGroup` ###

```python
def _addGroup(uid: int, user_name: str) -> None
```

```python
def _addUser(uid: int, user_name: str) -> None
```

```python
def _deleteGroup(user_name: str) -> None
```

#### Description ####

Wrappers around `groupadd`, `useradd` and `groupdel`, run through `_runCommand`.

#### Notes ####

- The `GID` is set explicitly and equals the `UID`, so neither of them collides with anything on the host.
- The user is a **system** user without a home folder (`/nonexistent`) and with the shell `/usr/sbin/nologin`.
- `--no-log-init` avoids a huge sparse `/var/log/lastlog` in the container for high `UIDs`.

### `createToolUser` ###

```python
def createToolUser(uid: int) -> str
```

#### Description ####

Creates a locked system user named after the `UID` (*e.g. `mcpy_100001`*) and a group of the same name.

#### Notes ####

- An existing user with that name and `UID` is reused.
- So is a group left over without its user (*e.g. after a failed `useradd`*), when its `GID` equals the `UID`.
- A user or group with the same name but another id is an error.
- When `useradd` fails, only a group **created by this call** is removed again. A failed `groupdel` is suppressed, so it does not hide the `useradd` error.
- No password is set on purpose, the account stays locked (`!` in `/etc/shadow`).

### `createUserDir` ###

```python
def createUserDir(path: pathlib.Path, user_name: str, mode: int) -> None
```

#### Description ####

Creates a folder owned by a tool user if missing and sets its mode.

#### Notes ####

Only the folder itself gets the owner and mode. Files already inside were created by the tool user, and the mode of the folder alone decides who can enter it.

### `createDataDir` ###

```python
def createDataDir(path: pathlib.Path, user_name: str, mode: int) -> None
```

#### Description ####

Creates the data folder of a tool if missing, owned by `root` with the group of the tool, and sets its mode.

#### Notes ####

An owner can always change the mode, so the tool must not be the owner, or it could open its data to other tools. Linux checks the right to enter every folder along a path, so files the tool opens up inside stay out of reach too. A **symbolic link** is refused, because `chown` and `chmod` would follow it as `root`. The folder around the data folder is secured **first**, so the tool cannot replace the inner one in between.

## UID registry (`src/helpers/registry_helpers.py`) ##

The registry maps `tool name` -> `RegistryEntry` in `USERS_REGISTRY_FILE`, so a tool keeps its user, packages and data across restarts.

### `RegistryEntry` ###

```python
class RegistryEntry(typing.TypedDict):
    uid: int
    code_hash: str | None
```

#### Description ####

What the registry keeps about one tool: its `UID` and the hash of its code at the last start, `None` until the first one. In the file it is written as `{"uid": 100001, "code_hash": "..."}`.

### `_toEntry` ###

```python
def _toEntry(value: typing.Any) -> RegistryEntry | None
```

#### Description ####

Turns one value of the registry file into an entry, `None` when it is not valid. A bare integer is the format of registries from before code hashes and becomes an entry without a hash. A dictionary must have exactly the keys `uid` and `code_hash`.

### `_loadRegistry` ###

```python
def _loadRegistry() -> dict[str, RegistryEntry]
```

#### Description ####

Reads the registry. A missing file means an empty registry.

#### Notes ####

- A file that starts with a `BOM` (*added by some Windows editors*) is read normally.
- An entry that `_toEntry` refuses is an error that names the tool.
- A `UID` given to two tools is an error that names both tools. It stops the `runner`, since the tools would share their user, folders and socket.

> ⚠️ **WARNING** A broken file is **never** treated as empty, because starting over would give tools new `UIDs` and cut them off from their data.

### `_saveRegistry` ###

```python
def _saveRegistry(registry: dict[str, RegistryEntry]) -> None
```

#### Description ####

Writes the registry atomically, so a crash never leaves a half-written file or a lost entry.

#### Notes ####

The data goes to a temporary file in the same folder, is flushed to disk with `fsync`, and then replaces the registry in one step, so a crash never leaves a half-written file. `NamedTemporaryFile` creates it with mode `600`, readable by `root` only.

- The temporary file is deleted when writing or replacing fails.
- After the replacement the folder itself is flushed with `fsync` too, because the rename is stored in the folder. Without it a power loss could bring back the old registry, and a missing entry makes `checkRegistry` start a new registry for **every** tool.

### Registry access ###

```python
def _findMaxRegistryUid(registry: dict[str, RegistryEntry]) -> int
```

```python
def addToolUid(tool_name: str, uid: int) -> None
```

#### Description ####

- `_findMaxRegistryUid` - highest `UID` in an already loaded registry, `USERS_MIN_UID` when it is empty.
- `addToolUid` - assigns a `UID` and saves the registry. The code hash stays `None` until `updateCodeHash`, called right after the code is copied.

#### Notes ####

`addToolUid` refuses a tool that already has a `UID` and a `UID` that belongs to another tool. Two tools with one `UID` would share their user, packages and data.

### `updateCodeHash` ###

```python
def updateCodeHash(tool_name: str, code_hash: str) -> None
```

#### Description ####

Saves the hash of the code of a tool. When it differs from the saved one, logs `Code of tool '<name>' changed since the last start, it keeps its data` as a `WARNING`.

#### Notes ####

- The new hash replaces the old one, so the warning comes once per change.
- A tool without a saved hash, new or from an older registry, gets one without a warning.
- The tool keeps its `UID` and data, the warning is only a hint that a different tool may have taken over an old name.

### Tool folders ###

```python
def _findUserDirs(parent: pathlib.Path) -> dict[int, pathlib.Path]
```

```python
def _findMaxDirUid() -> int | None
```

#### Description ####

Find the folders named `mcpy_<uid>` in the data, packages and cache folders. Symbolic links are ignored.

### `checkRegistry` ###

```python
def checkRegistry() -> None
```

#### Description ####

Starts a new registry when it no longer matches the folders of the tools.

#### Notes ####

Entries were lost when tool folders exist but the registry is missing, or when a folder has a higher `UID` than anything in it. In that case:

- every tool gets a new `UID`,
- packages and `uv` caches are **deleted**, they are reinstalled anyway,
- data folders are **kept**, so they can be recovered by hand.

An **empty** registry is never started over. The folders above it are left over from an earlier reset, so doing it again would only repeat the warnings on every start until a new tool is registered.

### `pickToolUid` ###

```python
def pickToolUid(tool_name: str) -> tuple[int, bool]
```

#### Description ####

Returns the `UID` of a tool and `False`. A tool without one gets the next free `UID` and `True`, and is registered with `addToolUid` once its user exists.

#### Notes ####

A free `UID` lies above every `UID` in use, in the registry or by tool folders. The folders count too, so a new tool never gets the `UID` of data left by a tool from a lost registry.

## Dependencies (`src/helpers/dependencies_helpers.py`) ##

Installs the packages of the tools. Building a package runs **its own code**, which happens outside the sandbox, so most of this module contains that code in other ways.

### `_getUvEnvironment` ###

```python
def _getUvEnvironment(cache_dir: pathlib.Path) -> dict[str, str]
```

#### Description ####

Builds the environment of a `uv` command: `TOOLS_ENVIRONMENT` plus the cache settings.

#### Notes ####

`TMPDIR` points to the cache, because `/tmp` is closed to tool users. `HOME` points there too, because the tool user has no home and build code may write to it. `UV_NO_CONFIG` ignores any `uv.toml` or `pyproject.toml` around the working directory.

### `_runCommand` ###

```python
def _runCommand(
    command: list[str],
    timeout: int,
    user_name: str | None = None,
    environment: dict[str, str] | None = None,
) -> None
```

#### Description ####

Runs a command as `root` or as a tool user and logs why it failed.

#### Notes ####

For a tool user the supplementary groups are cleared, otherwise the command would keep those of `root`. The error output is logged with `repr`, because it may name files the tool user created.

### `_readTail` ###

```python
def _readTail(stream: typing.IO[bytes], tail: bytearray) -> None
```

#### Description ####

Reads a stream to its end and keeps only the last `DEPENDENCIES_OUTPUT_TAIL` bytes, so a flood of output cannot fill the memory of the runner.

### `_killUserProcesses` ###

```python
def _killUserProcesses(user_name: str) -> None
```

#### Description ####

Kills every process of a tool user, e.g. one the build code of a package left running in the background.

#### Notes ####

It runs `kill(-1, SIGKILL)` **as that user** (`_KILL_ALL_CODE`), which reaches every process of the user except itself. It is only called while the tool is not started, so no process of its user may be alive anyway. The command gets `TOOLS_ENVIRONMENT`, not the environment of the runner, which a process of the tool user could read while it runs.

### `_killOrphans` ###

```python
def _killOrphans(uid: int) -> None
```

#### Description ####

Kills the processes of a tool user whose parent is `PID 1`. These have left the process tree of `uv`, e.g. a daemon started by build code. A normal build leaves nothing behind.

#### Notes ####

- A `pidfd` is opened **before** the checks, so a `PID` reused in between is never hit.
- Zombies are skipped, they have ended already and wait for `PID 1` to collect them.
- One summary line is logged per check, so build code cannot flood the log with orphans.

### `_runUv` ###

```python
def _runUv(
    command: list[str], user_name: str, cache_dir: pathlib.Path, work_dir: pathlib.Path
) -> None
```

#### Description ####

Runs a `uv` command as a tool user with a process limit, then kills every process of that user.

#### Notes ####

- `prlimit --nproc` sets the soft and hard limit alike, so build code cannot raise it again.
- `installToolDependencies` passes the folder of the requirements as `work_dir`, because `uv` resolves relative paths in them against the working directory, not against the file.
- The command runs in its own session, `Ctrl+C` in the terminal of the runner does not reach it.
- Only `stderr` is read, `uv` writes its progress and errors there.
- While `uv` runs, `_killOrphans` is called every `DEPENDENCIES_ORPHAN_CHECK_INTERVAL` seconds. A process that left the tree may hold a pipe `uv` reads from, and `uv` would wait for it until the timeout.
- `_killUserProcesses` runs after success, failure and timeout. It also closes the pipe held by anything left in the background, so the reader thread ends. The thread is a daemon, so a pipe that never closes does not keep the runner alive.
- The output is logged only after a failure or a timeout, with `repr`, so build code cannot add fake lines to the log.

### `_unlockPackages` / `_lockPackages` ###

```python
def _unlockPackages(packages_dir: pathlib.Path, user_name: str) -> None
```

```python
def _lockPackages(packages_dir: pathlib.Path, user_name: str) -> None
```

#### Description ####

`_unlockPackages` gives the packages folder to the tool user, so `uv` can change it. `_lockPackages` gives it back to `root` with the group of the tool user, so the tool can read its packages but not change them.

#### Notes ####

`chown -R` changes symbolic links themselves, not what they point to, and `chmod -R` skips them, so a link planted by the tool reaches nothing outside.

### `installToolDependencies` ###

```python
def installToolDependencies(
    user_name: str,
    packages_dir: pathlib.Path,
    requirements_path: pathlib.Path | None,
    rebuild: bool = False,
) -> None
```

#### Description ####

Installs the requirements of a tool into its packages folder as the tool user, then locks the folder.

#### Notes ####

- Packages already installed are only checked, so a start without changes **needs no internet**.
- `rebuild` deletes the packages first. `rmtree` removes symbolic links without following them.
- A tool without requirements is skipped, a folder left from its earlier requirements stays as it is unless `rebuild` is set.
- A cache left over by an install that was cut short is deleted, its files may be planted.
- The folders are created by the runner, because the tool user cannot create folders next to those of other tools.
- `--python` is the interpreter the wrapper runs on, so the packages fit it.
- `--constraint` gives packages the server also has its versions. The tool gets those at run time anyway, because the server packages come first on `sys.path`.
- The cache is deleted and the folder locked also **after a failed install**. `_runUv` has killed every process of the tool user by then, so nothing keeps writing.

## Sockets (`src/helpers/socket_helpers.py`) ##

### `getSocketPath` ###

```python
def getSocketPath(user_name: str) -> pathlib.Path
```

#### Description ####

Builds the path of the socket of a tool user, e.g. *`/run/mcpy/mcpy_100001.sock`*.

### `createUnixSocket` / `closeUnixSocket` ###

```python
def createUnixSocket(socket_path: pathlib.Path) -> socket.socket
```

```python
def closeUnixSocket(
    socket_path: pathlib.Path, server_socket: socket.socket | None
) -> None
```

#### Description ####

Create a listening unix socket owned by `root` and `SOCKETS_GROUP`, and close it again together with its file.

### `removeOldSockets` ###

```python
def removeOldSockets() -> None
```

#### Description ####

Removes the socket files of the previous start, also of tools that are gone. `SOCKETS_DIR` lies in the container layer, so it outlives a restart. Only sockets are removed, the `tools` folder of the copies stays for `removeOldToolCopies`.

#### Notes ####

- A tool never owns its socket. An owner can change the mode, which would let other tools connect to it past the `proxy`.
- Socket files of the previous start are removed once, by `removeOldSockets` before any socket is created. `bind` would otherwise fail with *"Address already in use"*.
- When creation fails halfway, the file is removed, so it does not block the next attempt.
- `closeUnixSocket` accepts `None` when the runner has already closed its copy and only the file is left.
- `closeUnixSocket` does nothing on a socket that is closed already, and logs only when it removed the file. After an interrupted start both the thread of the start and the cleanup call it.

### `createTcpSockets` ###

```python
def createTcpSockets(host: str, port: int) -> list[socket.socket]
```

#### Description ####

Creates a listening `TCP` socket on **every** address the host resolves to, e.g. both `127.0.0.1` and `::1` for `localhost`.

#### Notes ####

- `SO_REUSEADDR` is set, because connections of the previous container may still wait in `TIME_WAIT`.
- An `IPv6` socket accepts only `IPv6` when an `IPv4` socket is created too, so the two do not take the same port twice.
- When one address fails, **all** sockets are closed. A socket left open would hold its address after the runner exits.

## Network isolation (`src/helpers/network_helpers.py`) ##

### `_runIptables` ###

```python
def _runIptables(command: list[str], check: bool = True) -> bool
```

#### Description ####

Runs an `iptables` or `ip6tables` command and returns whether it succeeded. With `check` off, a failure is not logged or raised.

### `_ensureRule` ###

```python
def _ensureRule(base: list[str], rule: list[str]) -> None
```

#### Description ####

Appends an `iptables` or `ip6tables` rule unless `-C` finds it already there, so running the setup again adds no duplicates.

### `isolateToolNetwork` ###

```python
def isolateToolNetwork() -> None
```

#### Description ####

Stops tool users from opening connections to any address of the container itself, and drops incoming `UDP` that does not answer an outgoing packet, over `IPv4` and `IPv6`.

#### Notes ####

The rules live in their own chain, which is rebuilt on every call, so running this again adds no duplicates. Every command uses `-w`, which waits for the lock instead of failing.

1. Create the chain, or empty it when it exists from an earlier start.
2. Let through `ESTABLISHED,RELATED` traffic, i.e. answers of a tool service to clients that opened the connection.
3. Let through the `DNS` server of `Docker`, which has an `IPv4` address only. Only `UDP` and `TCP` port `53` of `127.0.0.11` is let through, matched by the original port, because `Docker` moves the query to another port of the same address.
4. Reject every other connection to a local address.
5. Send the traffic of tool users from `OUTPUT` through the chain, unless that rule is already there (`-C`).
6. In `INPUT`, let through `UDP` with `ESTABLISHED,RELATED` state, let through queries to the `DNS` server of `Docker` (matched by the original port `53`, because `Docker` moves the query to another port of `127.0.0.11`, `IPv4` only) and drop all other `UDP`, again unless the rules are already there. Broadcast and multicast datagrams sent by a tool are looped back through `INPUT`, so this also stops tools from reaching each other over `UDP`.

> ⚠️ **WARNING** The rules need the **`NET_ADMIN`** capability.

- The steps run for `iptables`, then for `ip6tables`, in `_addRules`. `ip6tables` is skipped with a warning when `_hasIpv6Address` finds no `IPv6` address at all, `::1` included, which means `IPv6` is off in the kernel.
- A failure is raised as `OSError` naming the program and the likely cause: missing `NET_ADMIN` for `iptables`, missing `ip6tables` kernel modules for `ip6tables`, because by then `iptables` has worked with the same capability.

### `_hasIpv6Address` ###

```python
def _hasIpv6Address() -> bool
```

#### Description ####

Tells whether the container has any `IPv6` address, read from `/proc/net/if_inet6`. A missing or empty file means `IPv6` is off.

#### Notes ####

`::1` counts too. A tool could reach the services of other tools over any `IPv6` address, so only a container without `IPv6` at all can do without `ip6tables`.

### `dropNetworkAdmin` ###

```python
def dropNetworkAdmin() -> None
```

#### Description ####

Takes `NET_ADMIN` and `SETPCAP` away from the `runner` and from every program it starts later. Called once, right after `isolateToolNetwork`.

#### Notes ####

- The bounding set is reduced first (`PR_CAPBSET_DROP`), so programs started as `root` cannot get the capabilities back. `SETPCAP` is needed for that, so it goes last. Then the effective, permitted and inheritable sets are reduced with `capset`.
- Capabilities belong to a thread, so it has to run in the only thread of the process.
- It raises `OSError` when the container lacks `SETPCAP`, which stops the `runner` with exit code `1`.

### `warnAboutAbstractSockets` ###

```python
def warnAboutAbstractSockets() -> None
```

#### Description ####

Logs one warning when the kernel has `Landlock` below `ABI 6` (`LANDLOCK_SCOPE_MIN_ABI`, *Linux 6.12*), because tools can then connect to each other through abstract unix sockets. Called once by the `runner` at the start.

#### Notes ####

- Nothing is logged when `Landlock` is missing. Every tool and the `proxy` report that when they start.

## Process handling (`src/helpers/process_helpers.py`) ##

Starting, watching, restarting and stopping tool processes. Part of the functions is shared with the `proxy`.

> ℹ️ **INFO** Every tool process has its own **watch thread**. It starts the thread that forwards the output, waits for the end of the process and restarts it.

### `ToolStoppingError` ###

```python
class ToolStoppingError(RuntimeError)
```

#### Description ####

A tool start cut short because the tool is being stopped for good, which is not a fault of the tool.

### Output forwarding ###

```python
def _unescapeMessage(text: str) -> str
```

```python
def _logToolLine(tool_name: str, line: str, is_cut: bool) -> None
```

```python
def _forwardProcessOutput(
    process_name: str,
    output: typing.IO[bytes],
    ready: threading.Event,
    limited_process: subprocess.Popen[bytes] | None,
) -> None
```

#### Description ####

Read the output pipe of a process line by line and log it with the logger of the runner.

#### Notes ####

- `_unescapeMessage` reverses the escaping of `writeMessage`.
- A record in the format `LEVEL|logger:function:line|message` keeps its level and origin, shown as `[<tool name>]/<logger>:function:line`. Any other line is logged as `INFO` with `[<tool name>]:<output>:0` as its origin.
- A record with a level other than the five of `Python` (*e.g. `TRACE`, `Level 25`*) is logged as `WARNING` with `unknown log level '<level>': ` in front of the message. It counts as a record only when its origin matches `LOG_ORIGIN_PATTERN`, so a plain line like `a|b|c` stays `INFO`.
- `loguru.logger.patch` replaces the location of the runner in the record with the one of the tool.
- The origin is taken only when it matches `LOG_ORIGIN_PATTERN`, otherwise the record keeps the tool name alone. The message is kept either way.
- The message is logged with `repr`, so newlines of a tool cannot start a fake log line.
- A line longer than `WRAPPER_MAX_LINE_LENGTH` is cut and marked with `[truncated]`. The rest of it is thrown away, so it is not logged as new lines.
- Color codes are removed. The ready marker sets the event and is not logged.
- An exception while one line is handled is logged and the reading goes on. The text comes from the tool, so it must not be able to stop the runner.
- With `limited_process`, every line is counted by `_LogBudget` before anything else. The line that goes over the budget is logged, cut to `WRAPPER_LOG_BUDGET`, then the process group is killed and the rest of the output is read and dropped. Only tools have a budget.

### `_LogBudget` ###

```python
class _LogBudget
```

#### Description ####

Counts the output of a process in windows of `WRAPPER_LOG_WINDOW` seconds. `spend` returns `False` once a window holds more than `WRAPPER_LOG_BUDGET` bytes, and every line counts as at least `WRAPPER_LOG_MIN_LINE_SIZE`.

### `signalProcessGroup` ###

```python
def signalProcessGroup(
    process: subprocess.Popen[bytes], signal_number: signal.Signals
) -> None
```

#### Description ####

Sends a signal to a process and everything it started.

#### Notes ####

`start_new_session` made the process a group leader, so its `PID` is the group id. A group that has ended already is ignored.

### `_logExit` ###

```python
def _logExit(
    label: str, return_code: int, is_stopping: bool, was_kill_requested: bool
) -> None
```

#### Description ####

Logs how a process ended. A stop with code **0**, `SIGTERM` or `SIGKILL` while stopping is `INFO`. A `SIGKILL` the `proxy` asked for (*a timeout or a cancelled call*) is a `WARNING`, because the `proxy` has already logged why. Anything else is an `ERROR`.

### `buildWrapperCommand` ###

```python
def buildWrapperCommand(
    python_path: str,
    script_path: pathlib.Path,
    fds: list[int],
    limits: dict[str, int],
    cpus: list[int],
) -> list[str]
```

#### Description ####

Builds the command line of a tool or `proxy` process with the arguments both take: the sockets and the limits.

#### Notes ####

- `-I` - no `PYTHON*` variables, user `site-packages` or script folder on `sys.path`.
- `-u` - unbuffered, so every line reaches the log at once.
- `-B` - no `__pycache__` in the server or tool folders.
- The process applies the limits itself, before it runs anything else.
- The `cpus` value of the limits is ignored, the cores come from the `cpus` argument.

### `spawnWrapperProcess` ###

```python
def spawnWrapperProcess(
    command: list[str],
    user_name: str,
    group_name: str,
    work_dir: str,
    fds: list[int],
    extra_environment: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]
```

#### Description ####

Starts a tool or `proxy` process as its own user, with `stdout` and `stderr` in one pipe, without waiting for it.

#### Notes ####

- The working directory is also `HOME` and `TMPDIR`. Tools write files relative to it, and `/tmp` is closed to tool users.
- `extra_groups=[]` - without it the process would keep the supplementary groups of `root`.
- `start_new_session=True` - `Ctrl+C` in the terminal of the runner does not reach the process, and stopping the group also stops everything it started.

### `waitUntilReady` ###

```python
def waitUntilReady(process: subprocess.Popen[bytes], ready: threading.Event) -> bool
```

#### Description ####

Waits until a process is ready or ends. Returns `True` only when it is ready and still running within `WRAPPER_READY_TIMEOUT`.

### `waitForExit` ###

```python
def waitForExit(
    process: subprocess.Popen[bytes],
    ready: threading.Event,
    label: str,
    log_name: str,
    stopping: threading.Event,
    has_log_budget: bool = False,
    is_kill_requested: collections.abc.Callable[[], bool] = lambda: False,
) -> bool
```

#### Description ####

Logs the output of a process until it ends, then kills what it left running and logs how it ended.

#### Notes ####

- The output is read in a separate thread, so the end of the process is noticed even when something it started still holds the pipe open.
- Children are not killed with their parent, so the whole group is killed.
- `is_kill_requested` is asked only once the process has ended. A tool passes `lambda: tool_meta.kill_requested`, which `killToolProcess` sets before it sends the signal.
- The ready event is also set at the end, so nobody keeps waiting for a process that is gone. The return value tells whether the process had been ready before.

### `restartProcess` ###

```python
def restartProcess(
    label: str,
    restart_counter: RestartCounter,
    spawn: collections.abc.Callable[
        [], tuple[subprocess.Popen[bytes], threading.Event]
    ],
    stopping_error: type[Exception],
    give_up: collections.abc.Callable[[str], None],
    stopping: threading.Event,
    is_counted: bool = True,
) -> subprocess.Popen[bytes] | None
```

#### Description ####

Starts a tool or `proxy` process again after the previous one ended, or gives it up when `RestartCounter` says so. Shared by the watch threads of the tools and of the `proxy`, which pass their own `spawn` and `give_up`.

#### Notes ####

- A restarted process that ends or hangs before it is ready counts as one more restart, because its own watch thread calls this function again. A hung one is ended here.
- A restart after a timeout is not counted, the slow call is not a fault of the process.
- When the process cannot even be created, it is given up, because without a process there is no watch thread to try again.
- `give_up` gets the reason, so the log names it: too many restarts in a row or `cannot be started: <error>`.

### `abortStart` ###

```python
def abortStart(
    process: subprocess.Popen[bytes], watch_thread: threading.Thread | None
) -> typing.NoReturn
```

#### Description ####

Ends a process whose first start failed and raises `RuntimeError` with the reason.

#### Notes ####

It waits for the watch thread, so the output and exit code are logged before the caller goes on. It **always** raises.

### `_notifyChange` ###

```python
def _notifyChange(tool_meta: ToolMeta) -> None
```

#### Description ####

Calls `on_change` of a tool, if set. Any exception is only logged, a failed notification must not stop the restart.

### `_markReady` ###

```python
def _markReady(tool_meta: ToolMeta, process: subprocess.Popen[bytes]) -> None
```

#### Description ####

Marks a tool as ready, unless the process is no longer its current one.

#### Notes ####

A process may end right after it reported ready, and its watch thread may run before this function. The check keeps the tool from going back to ready for a process that is gone.

### `_giveUpTool` ###

```python
def _giveUpTool(tool_meta: ToolMeta, reason: str) -> None
```

#### Description ####

Marks a tool as unavailable and serves its socket with `MCPy_tool.py --unavailable`, so every call returns an error at once.

#### Notes ####

The runner closes its **own copy** of the socket, so once the unavailable process ends too, a client is refused at once instead of waiting. The socket file stays, so the unavailable process keeps answering on its copy.

### `_watchToolProcess` ###

```python
def _watchToolProcess(
    tool_meta: ToolMeta,
    process: subprocess.Popen[bytes],
    ready: threading.Event,
    unavailable: bool,
    is_restart: bool,
) -> None
```

#### Description ####

Body of the watch thread of a tool process.

#### Notes ####

Only a process that was ready, or was itself a restart, is restarted. A failed first start is handled by `startToolProcess`, and a process in unavailable mode is never restarted.

### `_pickCpus` ###

```python
def _pickCpus(tool_meta: ToolMeta) -> list[int]
```

#### Description ####

Chooses the `CPU` cores of a tool.

#### Notes ####

Cores are handed out in turn by tool id, so tools with one core each do not all end up on the first one. The `cpus` limit is already capped to the cores the runner may use.

### `_spawnToolProcess` ###

```python
def _spawnToolProcess(
    tool_meta: ToolMeta, unavailable: bool = False, is_restart: bool = False
) -> tuple[subprocess.Popen[bytes], threading.Event]
```

#### Description ####

Starts `MCPy_tool.py` on the socket of a tool, without waiting for it, and its watch thread.

#### Notes ####

- The interpreter is the one of the server, never one the tool user can change, so nothing of the tool runs before the wrapper has restricted the process.
- Without `--bind-port` the process may bind no `TCP` port at all.
- **Unavailable mode** gets no packages of the tool, so broken packages cannot stop it, and no port, because it runs no service.
- The new process replaces `process` and `watch_thread`, raises `generation` and clears `is_ready` and `kill_requested`.
- All of this happens under `start_lock`. `stopToolProcesses` takes it too, so it either sees the new process or this function sees that the tool is being stopped.

### `startToolProcess` ###

```python
def startToolProcess(tool_meta: ToolMeta) -> None
```

#### Description ####

Starts a tool for the first time and waits until it is ready.

#### Notes ####

From then on the watch thread restarts it whenever it ends. A first start that fails is **not** retried: `stopping` is set before the process is ended, so a process that reports ready at the last moment is not restarted either.

### `terminateProcesses` ###

```python
def terminateProcesses(processes: list[subprocess.Popen[bytes]]) -> None
```

#### Description ####

Ends processes together with everything they started.

#### Notes ####

All of them get `SIGTERM` at once and share **one** `WRAPPER_STOP_TIMEOUT`, so ending many processes takes as long as ending one. A process that has already ended gets no signal, because its `PID` may belong to another one by now. A process still running after that is killed with `SIGKILL`.

### `checkContainerSeccomp` ###

```python
def checkContainerSeccomp() -> None
```

#### Description ####

Makes sure the container runs under a `seccomp` filter of its runtime. Called once by the `runner` at the start.

#### Notes ####

- It reads the `Seccomp:` line of `/proc/self/status`. `0` means no filter, e.g. `seccomp=unconfined` or `privileged: true`, and raises `OSError`, which stops the `runner` with exit code `1`.
- The filter of a tool is only the second line of defense, the profile of the runtime denies far more system calls.

### `checkServerCodeReadOnly` ###

```python
def checkServerCodeReadOnly() -> None
```

#### Description ####

Makes sure no user other than `root` can change the code of the server, the folder of `MCPy_runner.py` with everything inside. Called once by the `runner` at the start.

#### Notes ####

- A folder or file writable for its group or for other users raises `PermissionError`, which stops the `runner` with exit code `1`. The error names the first five such paths and counts the rest. Symbolic links are skipped, their own mode means nothing.
- The `runner` runs this code as `root` at its next start, so a tool that could change it would get `root`.

### `killToolProcess` ###

```python
def killToolProcess(tool_meta: ToolMeta, generation: int) -> bool
```

#### Description ####

Kills the process of a tool at the request of the `proxy`, e.g. after a timeout.

#### Notes ####

Nothing happens when `generation` is not the current process, which has then ended already, or when the tool is not ready, is stopping or was given up. `SIGKILL` is used, because a hung tool may not react to `SIGTERM`. `kill_requested` tells the watch thread not to count the restart.

A process that ended on its own is left alone, so its end counts as a crash toward the restart limit and not as a kill for a timeout.

### `stopToolProcesses` ###

```python
def stopToolProcesses(tools_meta: list[ToolMeta]) -> None
```

#### Description ####

Stops the processes of tools for good and waits until their output is logged.

#### Notes ####

All tools are marked as stopping **first**, so none is restarted or started again. The current thread is not joined, because the function may run inside a watch thread.

## Runtime state of a tool (`src/helpers/tools_meta.py`) ##

### `ToolMeta` ###

```python
@dataclasses.dataclass
class ToolMeta
```

#### Description ####

Everything the runner keeps about a prepared tool. It is not frozen, because the process and its thread are filled in at start and replaced on every restart.

#### Notes ####

- `user_name` - user and group of the tool.
- `packages_dir` - installed requirements. The folder may be missing when the tool has none, or hold packages of its earlier requirements.
- `code_dir` - copy of the tool folder the process runs from.
- `tool` - the manifest data.
- `process` - running process, `None` until started.
- `listen_socket` - created by the runner and passed to the process. `None` once a given-up tool runs in unavailable mode and holds the only copy.
- `is_available` - `False` once the tool is given up.
- `restart_counter` - restarts in a row.
- `watch_thread` - waits for the process and restarts it.
- `stopping` - set when the tool is stopped for good.
- `start_lock` - held while a process is started or its state changes, so stopping cannot miss a new process and the state always belongs to the current one.
- `generation` - number of the current process, raised on every start. The `proxy` sends a call again once it changes.
- `is_ready` - the current process accepts calls.
- `kill_requested` - the `proxy` killed the current process, so the restart is not counted.
- `on_change` - called after the tool became ready, ended or was given up, e.g. to send the tool list to the `proxy`.

## Restart counting (`src/helpers/restart_helpers.py`) ##

### `RestartCounter` ###

```python
class RestartCounter
```

#### Description ####

Counts the restarts in a row of a tool or `proxy` process.

#### Notes ####

A process that worked for `WRAPPER_STABLE_TIME` after it was ready resets the count when it ends, so rare crashes never add up to a give-up. A process that crashes soon after it was ready, or never gets there, **always counts**, however long each attempt takes.

- `markReady` starts the working time of the current process.
- `countRestart` returns `True` when the process may be restarted and `False` when `WRAPPER_MAX_RESTARTS` is used up. With `is_counted` off it always allows the restart, which is used after a timeout kill.
- The two run in different threads, so they share a lock.

## Proxy management (`src/helpers/proxy_helpers.py`) ##

The runner side of the `proxy`: its process and the channel between the two.

### `ProxyStoppingError` ###

```python
class ProxyStoppingError(RuntimeError)
```

#### Description ####

A start of the `proxy` cut short because it is being stopped for good, which is not a fault.

### `_getToolState` ###

```python
def _getToolState(tool_meta: ToolMeta) -> str
```

#### Description ####

Names the state of a tool as the `proxy` sees it: `unavailable` once given up, `ready` while its process accepts calls, `restarting` otherwise.

### `ProxyManager` ###

```python
class ProxyManager
```

#### Description ####

Manages the `proxy` process and the channel to it. The `proxy` is restarted like a tool, and one end too many calls `on_give_up`.

#### Notes ####

- The constructor starts nothing.
- The listening `TCP` sockets stay open across restarts of the `proxy`.
- `_send_lock` is held while a message is built **and** sent, so the last message always holds the latest state.
- `_start_lock` is held while a process is started, so stopping cannot miss it and a connection is never checked against a stale `PID`.

### `ProxyManager.start` / `ProxyManager.stop` ###

```python
def start(self) -> None
```

```python
def stop(self) -> None
```

#### Description ####

`start` opens the channel, starts the `proxy` and waits until it is ready. `stop` kills it for good and closes the channel.

#### Notes ####

`stop` calls `shutdown` on the channel socket, which wakes the thread blocked in `accept`. `close` alone would not.

### `ProxyManager.pushToolList` ###

```python
def pushToolList(self) -> None
```

#### Description ####

Sends the full tool list to the `proxy`, if it is connected. Safe to call from any thread.

#### Notes ####

Every entry is the data of `Tool.getToolAsDict` plus `socket`, `generation` and `state`. `json.dumps` escapes newlines inside strings, so one message is **one line**. A failed send closes the connection.

### Channel connections ###

```python
def _openChannel(self) -> None
```

```python
def _acceptConnections(self, channel_socket: socket.socket) -> None
```

```python
def _closeConnection(self, connection: socket.socket | None) -> None
```

#### Description ####

Create the channel socket, accept the `proxy` on it and close its connections.

#### Notes ####

- The socket is reachable through `SOCKETS_GROUP`, which no tool user is in.
- The kernel is asked who is on the other end (`SO_PEERCRED`). Only the **current `proxy` process** is accepted, any other connection is closed.
- A new connection of the `proxy` replaces the old one, e.g. after a restart.
- An error of `accept` is expected only while the `proxy` is being stopped. At any other time it stops the runner, because the next `proxy` could not connect.
- A send gives up after `_SEND_TIMEOUT` seconds (`SO_SNDTIMEO`), so a `proxy` that stops reading cannot block the restart of a tool. Reads stay blocking.
- `_closeConnection` does not take `_send_lock`, because `pushToolList` calls it while holding the lock. It compares and clears the connection under `_connection_lock`, so it can never clear a new connection that came in at that moment.

### Channel requests ###

```python
def _readRequests(self, connection: socket.socket) -> None
```

```python
def _handleRequest(self, request: str) -> None
```

#### Description ####

Handle the requests of the `proxy`, one per line. The only one is `kill_tool <id> <generation>`.

#### Notes ####

> ⚠️ **WARNING** This is a **privilege boundary**. Nothing is taken from a request but a tool id from the list of the runner and a number.

A request longer than `PROXY_MAX_REQUEST_LENGTH` closes the connection. Unknown requests only log a warning.

### Proxy process ###

```python
def _spawnProcess(
    self, is_restart: bool
) -> tuple[subprocess.Popen[bytes], threading.Event]
```

```python
def _watchProcess(
    self,
    process: subprocess.Popen[bytes],
    ready: threading.Event,
    is_restart: bool,
) -> None
```

```python
def _giveUp(self, reason: str) -> None
```

#### Description ####

Start `MCPy_proxy.py` as `PROXY_USER`, and watch and restart it. `_giveUp` logs the reason as `CRITICAL` and stops the runner.

#### Notes ####

- `MCP_AUTH_TOKEN` is passed in the **environment**, not in the arguments: `/proc/<pid>/cmdline` is readable by every user, `/proc/<pid>/environ` only by the owner.
- The `proxy` may run on every core.
- The watch thread works like the one of a tool and restarts with the same `restartProcess`. A `proxy` that was ready, or was itself a restart, is restarted at once, at most `WRAPPER_MAX_RESTARTS` times in a row.
