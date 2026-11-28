# MCPy - Code Reference #

**Version:** `0.1.0-alpha`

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

1. Set the `core dump` limit (`RLIMIT_CORE`). Every process started later inherits it, and the **hard** limit stops tools from raising it again.
2. Load the settings. This happens before `setupLogger`, so configuration errors reach the default console sink of `loguru`.
3. Set up logging.
4. Create the `TCP` sockets of the `proxy`, so no tool can take the port first and receive the requests of the clients.
5. Close the folders every user can write to (`TOOLS_LOCKED_RUNTIME_DIRS`). Such a folder would let one tool fill the disk around its own data folder, or plant files another tool picks up.
6. Check that the original tool folders are private, find the tools and check their ports for conflicts. A tool could otherwise declare the port of the `proxy` or of another tool and take it first.
7. Add the `iptables` rules. This is done before the package installs, because they already run as tool users.
8. Check the `UID` registry.
9. For every tool: look up or pick its `UID`, create its user and copy its code. A new tool is registered **only after** its user exists, so a failed tool keeps no `UID`.
10. Install the dependencies and start the tools, both in thread pools.
11. Start the `proxy` and wait for a signal.

**Error handling**

- A tool that fails a step is **skipped** and the others keep going.
- A problem that affects every tool stops the runner with exit code **1**, e.g. a missing tools directory, a broken registry, a port conflict or missing `NET_ADMIN`. A broken registry would mix up the `UIDs`, users and data of all tools.
- A `proxy` that cannot start or ends too often also stops the runner with exit code **1**.
- Any unhandled exception is logged as `CRITICAL` and ends the process with exit code **1** (*the `loguru.logger.catch` decorator*).

**Parallel start**

Installs run in a pool of `DEPENDENCIES_MAX_PARALLEL_INSTALLS` threads, starts in a pool with one thread per `CPU` core. A tool is submitted for start as soon as its own install finishes, so one slow install does not hold back the others. The requirements are read from the **copy** of the tool, because the tool user cannot read the original.

**Shutdown**

`docker stop` sends `SIGTERM`, which is mapped to `signal.default_int_handler`, so it stops the runner the same way as `Ctrl+C`. The order is: `proxy`, its sockets, the tools, then the tool sockets.

The nested function `shutDown` is given to `ProxyManager` for the case when the `proxy` is given up. It sets the exit code to **1** and sends `SIGTERM` to the runner itself. The main thread waits in `signal.pause()`, so the kernel delivers the signal to it, whichever thread called the function.

The dictionary `tools_meta` keeps the started tools by name. A given-up tool **stays** in it with `is_available` set to `False`.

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
3. Every call of `_DENIED_SYSCALLS` is denied with `EPERM`: starting a program, starting a process, moving to other `CPU` cores and creating `System V IPC` objects. Those objects outlive the process and hold memory that no `rlimit` counts.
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

Limits `TCP` binding to a single port, or to none, with a `Landlock` ruleset. It covers `IPv4` and `IPv6`.

#### Notes ####

- Port **0** stays denied as well, because looping over the ephemeral ports the kernel hands out would reach a chosen port in the end.
- Outgoing connections are not restricted.
- The ruleset cannot be removed, and threads started later inherit it.
- `Landlock` needs **ABI 4** or newer (*Linux 6.7*).
- The process must have **exactly one thread**. `landlock_restrict_self` restricts only the calling thread, and the flag for all threads needs a newer kernel than `ABI 4`.
- It relies on `no_new_privs`, which `blockNewProcesses` has already set.
- The ruleset structure is declared without the `scoped` field of `ABI 6`, which older kernels do not know.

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
- `DropUnknownArgumentsMiddleware` is added unless `runTool` takes `**kwargs`.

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
- `killTool` asks only **once** per process. Several calls may hit their timeout on the same one, so the sent `(tool id, generation)` pairs are remembered.

### `BearerTokenVerifier` ###

```python
class BearerTokenVerifier(fastmcp.server.auth.TokenVerifier)
```

#### Description ####

Accepts exactly one bearer token, `MCP_AUTH_TOKEN`.

#### Notes ####

The tokens are compared with `hmac.compare_digest`. It takes the same time wherever they differ, so the token cannot be guessed byte by byte from the response times.

### `_createHttpClientFactory` ###

```python
def _createHttpClientFactory(
    socket_path: str,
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
- `fromEntry` builds the tool from its entry in the tool list. It raises `KeyError` for a missing key and `pydantic.ValidationError` for a value of the wrong type.
- `_forward` opens a **new `MCP` session** for every call and returns the result as the tool sent it, errors included. `init_timeout=0` turns off the timeout of the handshake, because a busy tool may answer late.

### `ProxyTool.run` ###

```python
async def run(self, arguments: dict[str, typing.Any]) -> fastmcp.tools.ToolResult
```

#### Description ####

Runs a call on the tool process and handles restarts, timeouts and crashes.

#### Notes ####

The loop works on the latest state of the tool:

- **`unavailable`** - fails at once with `TOOLS_UNAVAILABLE_MESSAGE`.
- **`restarting`** - waits up to `PROXY_RESTART_WAIT` seconds, then fails.
- **`ready`** - forwards the call under the timeout of the manifest.

When a forwarded call raises:

1. **The timeout expired** - the runner is asked to kill that process and the call fails. It is **not** sent again.
2. **Otherwise** - the `proxy` waits up to `PROXY_CRASH_GRACE` seconds for the runner to report that the process ended. If the same process stays ready, the call failed for another reason and returns an error.
3. **The process did end** - the call is sent again, at most `PROXY_MAX_CALL_RESENDS` times. After that it fails with a message saying the call may have caused the crash.

Errors the `proxy` has already logged use `_DUPLICATE_LOG_LEVEL` (`DEBUG`), which hides the second *"Error calling tool"* record of `fastmcp`.

### `serve` ###

```python
async def serve(
    listen_sockets: list[socket.socket], auth_token: str, allowed_hosts: list[str]
) -> int
```

#### Description ####

Connects to the runner, registers its tools and serves them to clients.

#### Notes ####

- Tools are registered **once**, from the first list. A tool with an incomplete entry is skipped.
- `host_origin_protection=True` checks the `Host` header of **every** request against `DNS rebinding`. The value `"auto"` would check only on a loopback address, which the `proxy` behind a `Docker` port is not.
- `log_config=None` keeps the logging of `MCPy_common.py` instead of the one of `uvicorn`.
- The server and the reading of tool lists run side by side. If the server stops first (*`SIGTERM`*), the exit code is **0**. If the connection to the runner is lost or sends a broken message, the server is stopped and the exit code is **1**.

### `main` ###

```python
def main() -> None
```

#### Description ####

Restricts the process like a tool, then serves every tool of the runner over `MCP` on the sockets passed by the runner.

#### Notes ####

- The logger of `httpx2` is raised to `WARNING`, otherwise every request to a tool logs one `INFO` line.
- `MCP_AUTH_TOKEN` is **removed** from the environment right away, so nothing that dumps the environment later shows it.
- The family and type of each socket are read from the file descriptor itself.

## Constants (`src/helpers/constants.py`) ##

All fixed values of the server. Names are grouped by a prefix that matches the section header.

> ⚠️ **WARNING** This file is loaded into every tool process, so **nothing outside the standard library** may be imported in it.

### Tools ###

- `TOOLS_DIR` - folder scanned for tools at startup. Its parent must belong to `root` with mode `700`, so tool users reach only their own copy of a tool, never the original.
- `TOOLS_CODE_DIR` - every tool is copied at startup to `<TOOLS_CODE_DIR>/<user name>/<tool name>`, e.g. *`/run/mcpy/tools/mcpy_100001/greeting`*, and runs from that copy.
- `TOOLS_CODE_DIR_MODE` - owner `root`, group the tool user, so the tool can read its copy but not change it.
- `TOOLS_MIN_PORT` - lower ports belong to system services such as `SSH`, and `Docker` lets every user of the container bind them.
- `TOOLS_NAME_PATTERN` - tool names recommended by the `MCP` specification. Other names are still loaded, with a warning.
- `TOOLS_DATA_DIR` - writable folder of every tool, also its working directory, `HOME` and `TMPDIR`, e.g. *`/app_store/tool_data/mcpy_100001`*.
- `TOOLS_ENVIRONMENT` - environment of everything run as a tool user. Nothing is taken from the runner, whose environment may hold secrets. `MALLOC_ARENA_MAX` is set because `glibc` gives every thread its own **64 MB** of address space by default, which would eat up the memory limit of a tool with many threads.
- `TOOLS_LOCKED_RUNTIME_DIRS` - `Docker` mounts these writable for everyone when the container starts, so the image cannot close them and the runner does it.
- `TOOLS_UNAVAILABLE_MESSAGE` - written for the model. *"Unavailable"* alone reads as temporary, and a model would keep calling the tool.

**`TOOLS_DEFAULT_LIMITS`** is used when a manifest has no `limits` key or leaves a value out. `memory_mb`, `cpus` and `max_open_files` are capped to what the container has.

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
- `WRAPPER_MAX_LINE_LENGTH` - longer output lines are cut, so one tool cannot flood the log.

### Proxy ###

- `PROXY_USER` - created in the `Dockerfile`, with `SOCKETS_GROUP` as its group.
- `PROXY_LOG_NAME` - the brackets keep it apart from tool names that match `TOOLS_NAME_PATTERN`.
- `PROXY_LIMITS` - same keys as `TOOLS_DEFAULT_LIMITS` without `cpus`, because the `proxy` may run on every core. It needs one file descriptor per client connection and one per call in progress.
- `PROXY_CRASH_GRACE` - seconds a tool has, after a call to it broke off, to show up as ended in the tool list.
- `PROXY_MAX_CALL_RESENDS` - without it, a call that crashes the tool every time would run again until the tool is given up.
- `PROXY_MAX_MESSAGE_LENGTH` - longest message of the runner, i.e. the tool list with all manifests.
- `PROXY_MAX_REQUEST_LENGTH` - longest request of the `proxy` the runner reads.

### Dependencies ###

- `DEPENDENCIES_DIR` - packages of every tool, installed with `uv pip install --target`.
- `DEPENDENCIES_CACHE_DIR` - temporary `uv` cache of every install, deleted when the install ends, so a tool cannot plant packages for the next one.
- `DEPENDENCIES_DIR_MODE` - only the tool user can enter its packages and cache during an install.
- `DEPENDENCIES_PACKAGES_MODE` - `chmod` mode of the packages outside an install, with owner `root` and the group of the tool user.
- `DEPENDENCIES_CONSTRAINTS_FILE` - versions of every server package, written by `uv pip freeze` in the `Dockerfile`.
- `DEPENDENCIES_INSTALL_TIMEOUT` - covers downloading and building packages.
- `DEPENDENCIES_MAX_PROCESSES` - processes and threads of a tool user during an install. It is about **20** times the peak measured for 15 packages built from source at once on 8 cores (**54**). With all parallel installs it is still far below the `PID` limit of the container, so a fork bomb in build code cannot starve everything else.
- `DEPENDENCIES_COMMAND_TIMEOUT` - one `chown` or `chmod` of the packages, or killing the processes of a tool user.

### Other groups ###

- `NETWORK_CHAIN` - `iptables` chain with the rules for tool users, rebuilt on every start.
- `NETWORK_DOCKER_DNS` - `DNS` server `Docker` runs inside every container on a user-defined network.
- `SETTINGS_PREFIX` - environment variables with this prefix are read by the server. Unknown ones only log a warning.
- `SETTINGS_MIN_TOKEN_LENGTH` - `secrets.token_urlsafe(32)` gives **43** characters.
- `SOCKETS_FILE_MODE` - owner and group can connect, others cannot, because connecting needs write permission.
- `LOG_DIR` / `LOG_DIR_MODE` - written by the runner only. Only `root` can read the logs, which hold the output of every tool.
- `LOG_LEVEL` - level of the log **file**. The console level comes from `MCP_VERBOSE_LEVEL`.
- `LOG_VERBOSE_LEVELS` - maps `MCP_VERBOSE_LEVEL` to a `loguru` level, `None` turns console logging off.
- `LOG_DIAGNOSE` - `False` keeps variable values, secrets included, out of tracebacks.
- `USERS_MIN_UID` - far above the `UIDs` used on the host.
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

- `MCP_AUTH_TOKEN` *(required)* - bearer token clients must send. Declared empty, the `proxy` runs without authentication. Because it is required, a missing or misspelled variable cannot turn authentication off.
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
def _isAuthToken(value: str) -> bool
```

```python
def _isHostList(value: list[str]) -> bool
```

#### Description ####

- `_isVerboseLevel` - a key of `LOG_VERBOSE_LEVELS`.
- `_isPort` - between **1** and **65535**.
- `_isAuthToken` - empty, or at least `SETTINGS_MIN_TOKEN_LENGTH` characters, so it resists guessing.
- `_isHostList` - no entry contains whitespace or `/`, and none is a bare `*`, which would let every `Host` through.

### `_convertValue` ###

```python
def _convertValue(raw_value: str, value_type: type) -> typing.Any
```

#### Description ####

Converts the text of an environment variable to the declared type.

#### Notes ####

Booleans are parsed by hand and accept only `true` or `false` in any letter case, because `bool("false")` is `True`. A list is written as comma separated entries, empty ones are dropped.

### `loadSettings` ###

```python
def loadSettings() -> dict[str, typing.Any]
```

#### Description ####

Reads, converts and validates all declared settings from the environment.

#### Notes ####

- Every problem is collected first and reported in **one** error, so a broken configuration can be fixed in one go.
- Unknown variables with `SETTINGS_PREFIX` only log a warning, as they are most likely typos.
- Every value is logged. A secret is shown as `<hidden>`, also inside error messages.

## Logger setup (`src/helpers/logging_helpers.py`) ##

### `setupLogger` ###

```python
def setupLogger(verbose_level: str) -> None
```

#### Description ####

Sets up `loguru` with a console sink and a rotating file sink in `LOG_DIR`.

#### Notes ####

The folder is created if missing and closed to everyone but `root`. The default sink of `loguru`, which logs everything from `DEBUG` up to `stderr`, is removed first. The level `NONE` leaves the console without logs, the file is still written.

## Tool discovery (`src/helpers/tools_helpers.py`) ##

### `Tool` ###

```python
@dataclasses.dataclass(frozen=True)
class Tool
```

#### Description ####

A tool found in the tools directory, described by its manifest. The dataclass is frozen.

#### Notes ####

`limits` holds `TOOLS_DEFAULT_LIMITS` merged with the values of the manifest, already capped. `port` is the only `TCP` port the tool may bind, `None` means no port at all. `getToolAsDict` builds the definition sent to the `proxy`: id, name, description, parameters and timeout. Paths stay out, the `proxy` only needs what it shows to the client and the timeout it enforces.

### `_parseManifest` ###

```python
def _parseManifest(manifest_path: pathlib.Path) -> dict[str, typing.Any]
```

#### Description ####

Reads a `manifest.json` and checks its keys, types and values.

#### Notes ####

- `description` and `parameters` are required, `timeout`, `port` and `limits` are optional.
- Types are checked with `type()` instead of `isinstance()`, because `bool` is a subclass of `int`.
- `null` in an optional key means the same as a missing key.
- `parameters` must be a valid `JSON Schema` of type `object`. Clients get the schema as it is, so a broken one is caught here instead of by a client that then refuses the tool or the whole server.
- An unknown limit name is an **error**, a typo would otherwise silently fall back to the default.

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

### `listTools` ###

```python
def listTools() -> list[Tool]
```

#### Description ####

Finds all tools in `TOOLS_DIR`. Every subfolder with a valid `manifest.json` and a `tool.py` is a tool.

#### Notes ####

- Files and hidden folders (*e.g. caches of editors and linters*) are skipped.
- A broken tool is skipped with an error in the log, so it never prevents the others from loading.
- A name outside `TOOLS_NAME_PATTERN` only gives a warning.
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
- `__pycache__` folders are not copied.
- Symbolic links are copied **as links**, so the tool opens them with its own rights.
- `copytree` keeps the modes from the host, which may hide files from the group, so `chmod -R u=rwX,go=rX` is run afterwards.

## Tool users (`src/helpers/users_helpers.py`) ##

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

Wrappers around `groupadd`, `useradd` and `groupdel`, which log the error output before raising.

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

## UID registry (`src/helpers/registry_helpers.py`) ##

The registry maps `tool name` -> `UID` in `USERS_REGISTRY_FILE`, so a tool keeps its user, packages and data across restarts.

### `_loadRegistry` ###

```python
def _loadRegistry() -> dict[str, int]
```

#### Description ####

Reads the registry. A missing file means an empty registry.

#### Notes ####

> ⚠️ **WARNING** A broken file is **never** treated as empty, because starting over would give tools new `UIDs` and cut them off from their data.

### `_saveRegistry` ###

```python
def _saveRegistry(registry: dict[str, int]) -> None
```

#### Description ####

Writes the registry atomically.

#### Notes ####

The data goes to a temporary file in the same folder, is flushed to disk with `fsync`, and then replaces the registry in one step, so a crash never leaves a half-written file. `NamedTemporaryFile` creates it with mode `600`, readable by `root` only.

### Registry access ###

```python
def _findMaxRegistryUid() -> int
```

```python
def findToolUid(tool_name: str) -> int | None
```

```python
def addToolUid(tool_name: str, uid: int) -> None
```

#### Description ####

- `_findMaxRegistryUid` - highest `UID` in the registry, `USERS_MIN_UID` when it is empty.
- `findToolUid` - `UID` of a tool, `None` when it has none yet.
- `addToolUid` - assigns a `UID` and saves the registry.

#### Notes ####

`addToolUid` refuses a tool that already has a `UID` and a `UID` that belongs to another tool. Two tools with one `UID` would share their user, packages and data.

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

### `getMaxToolUid` ###

```python
def getMaxToolUid() -> int
```

#### Description ####

Returns the highest `UID` in use, in the registry or by tool folders.

#### Notes ####

The folders count too, so a new tool never gets the `UID` of data left by a tool from a lost registry.

## Dependencies (`src/helpers/dependencies_helpers.py`) ##

Installs the packages of the tools. Building a package runs **its own code**, which happens outside the sandbox, so most of this module contains that code in other ways.

### `_getUvEnvironment` ###

```python
def _getUvEnvironment(cache_dir: pathlib.Path) -> dict[str, str]
```

#### Description ####

Builds the environment of a `uv` command: `TOOLS_ENVIRONMENT` plus the cache settings.

#### Notes ####

`TMPDIR` points to the cache, because `/tmp` is closed to tool users. `UV_NO_CONFIG` ignores any `uv.toml` or `pyproject.toml` around the working directory.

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
def _runUv(command: list[str], user_name: str, cache_dir: pathlib.Path) -> None
```

#### Description ####

Runs a `uv` command as a tool user with a process limit, then kills every process of that user.

#### Notes ####

- `prlimit --nproc` sets the soft and hard limit alike, so build code cannot raise it again.
- The command runs in its own session, `Ctrl+C` in the terminal of the runner does not reach it.
- Only `stderr` is read, `uv` writes its progress and errors there.
- While `uv` runs, `_killOrphans` is called every `DEPENDENCIES_ORPHAN_CHECK_INTERVAL` seconds. A process that left the tree may hold a pipe `uv` reads from, and `uv` would wait for it until the timeout.
- `_killUserProcesses` runs after success, failure and timeout. It also closes the pipe held by anything left in the background, so the reader thread ends. The thread is a daemon, so a pipe that never closes does not keep the runner alive.
- The output is logged only on failure, with `repr`, so build code cannot add fake lines to the log.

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
def createUnixSocket(socket_path: pathlib.Path, owner: str) -> socket.socket
```

```python
def closeUnixSocket(
    socket_path: pathlib.Path, server_socket: socket.socket | None
) -> None
```

#### Description ####

Create a listening unix socket owned by the given user and `SOCKETS_GROUP`, and close it again together with its file.

#### Notes ####

- A stale socket file of a previous run is replaced, `bind` would otherwise fail with *"Address already in use"*.
- When creation fails halfway, the file is removed, so it does not block the next attempt.
- `closeUnixSocket` accepts `None` when the runner has already closed its copy and only the file is left.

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

### `isolateToolNetwork` ###

```python
def isolateToolNetwork() -> None
```

#### Description ####

Stops tool users from opening connections to any address of the container itself, over `IPv4` and `IPv6`.

#### Notes ####

The rules live in their own chain, which is rebuilt on every call, so running this again adds no duplicates. Every command uses `-w`, which waits for the lock instead of failing.

1. Create the chain, or empty it when it exists from an earlier start.
2. Let through `ESTABLISHED,RELATED` traffic, i.e. answers of a tool service to clients that opened the connection.
3. Let through the `DNS` server of `Docker`, which has an `IPv4` address only.
4. Reject every other connection to a local address.
5. Send the traffic of tool users from `OUTPUT` through the chain, unless that rule is already there (`-C`).

> ⚠️ **WARNING** The rules need the **`NET_ADMIN`** capability.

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
    process_name: str, output: typing.IO[bytes], ready: threading.Event
) -> None
```

#### Description ####

Read the output pipe of a process line by line and log it with the logger of the runner.

#### Notes ####

- `_unescapeMessage` reverses the escaping of `writeMessage`.
- A record in the format `LEVEL|logger:function:line|message` keeps its level and origin, shown as `<tool name>/<logger>:function:line`. Any other line is logged as `INFO` with the tool name as its origin.
- `loguru.logger.patch` replaces the location of the runner in the record with the one of the tool.
- The message is logged with `repr`, so newlines of a tool cannot start a fake log line.
- A line longer than `WRAPPER_MAX_LINE_LENGTH` is cut and marked with `[line cut]`. The rest of it is thrown away, so it is not logged as new lines.
- Color codes are removed. The ready marker sets the event and is not logged.

### `_signalProcessGroup` ###

```python
def _signalProcessGroup(
    process: subprocess.Popen[bytes], signal_number: signal.Signals
) -> None
```

#### Description ####

Sends a signal to a process and everything it started.

#### Notes ####

`start_new_session` made the process a group leader, so its `PID` is the group id. A group that has ended already is ignored.

### `_logExit` ###

```python
def _logExit(label: str, return_code: int, is_stopping: bool) -> None
```

#### Description ####

Logs how a process ended. A stop with code **0** or `SIGTERM` while stopping is `INFO`, anything else is an `ERROR`.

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
) -> bool
```

#### Description ####

Logs the output of a process until it ends, then kills what it left running and logs how it ended.

#### Notes ####

- The output is read in a separate thread, so the end of the process is noticed even when something it started still holds the pipe open.
- Children are not killed with their parent, so the whole group is killed.
- The ready event is also set at the end, so nobody keeps waiting for a process that is gone. The return value tells whether the process had been ready before.

### `waitForRestart` ###

```python
def waitForRestart(
    label: str,
    process: subprocess.Popen[bytes],
    ready: threading.Event,
    stopping: threading.Event,
) -> bool
```

#### Description ####

Waits until a restarted process is ready, and ends it when it hangs instead.

#### Notes ####

The watch thread of the ended process counts it as one more restart. A process that ended on its own is already handled there.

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
def _giveUpTool(tool_meta: ToolMeta) -> None
```

#### Description ####

Marks a tool as unavailable and serves its socket with `MCPy_tool.py --unavailable`, so every call returns an error at once.

#### Notes ####

The runner closes its **own copy** of the socket, so once the unavailable process ends too, a client is refused at once instead of waiting. The socket file stays, so the unavailable process keeps answering on its copy.

### `_restartToolProcess` ###

```python
def _restartToolProcess(tool_meta: ToolMeta, is_counted: bool = True) -> None
```

#### Description ####

Starts the process of a tool again right away, or gives the tool up when `RestartCounter` says so.

#### Notes ####

- A restarted process that ends or hangs before it is ready counts as one more restart, because its watch thread calls this function again.
- A restart after a timeout is not counted, the slow call is not a fault of the process.
- When the process cannot even be created, the tool is given up, because without a process there is no watch thread to try again.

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

From then on the watch thread restarts it whenever it ends. A first start that fails is **not** retried.

### `terminateProcesses` ###

```python
def terminateProcesses(processes: list[subprocess.Popen[bytes]]) -> None
```

#### Description ####

Ends processes together with everything they started.

#### Notes ####

All of them get `SIGTERM` at once and share **one** `WRAPPER_STOP_TIMEOUT`, so ending many processes takes as long as ending one. A process still running after that is killed with `SIGKILL`.

### `killToolProcess` ###

```python
def killToolProcess(tool_meta: ToolMeta, generation: int) -> bool
```

#### Description ####

Kills the process of a tool at the request of the `proxy`, e.g. after a timeout.

#### Notes ####

Nothing happens when `generation` is not the current process, which has then ended already, or when the tool is not ready, is stopping or was given up. `SIGKILL` is used, because a hung tool may not react to `SIGTERM`. `kill_requested` tells the watch thread not to count the restart.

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

`start` opens the channel, starts the `proxy` and waits until it is ready. `stop` ends it for good and closes the channel.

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
- A send gives up after `_SEND_TIMEOUT` seconds (`SO_SNDTIMEO`), so a `proxy` that stops reading cannot block the restart of a tool. Reads stay blocking.
- `_closeConnection` does not take `_send_lock`, because `pushToolList` calls it while holding the lock.

### Channel requests ###

```python
def _readRequests(self, connection: socket.socket) -> None
```

```python
def _handleRequest(self, request: str) -> None
```

#### Description ####

Handle the requests of the `proxy`, one per line: `list_tools` or `kill_tool <id> <generation>`.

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

#### Description ####

Start `MCPy_proxy.py` as `PROXY_USER`, and watch and restart it.

#### Notes ####

- `MCP_AUTH_TOKEN` is passed in the **environment**, not in the arguments: `/proc/<pid>/cmdline` is readable by every user, `/proc/<pid>/environ` only by the owner.
- The `proxy` may run on every core.
- The watch thread works like the one of a tool. A `proxy` that was ready, or was itself a restart, is restarted at once, at most `WRAPPER_MAX_RESTARTS` times in a row.
