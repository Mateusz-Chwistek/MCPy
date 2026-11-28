# MCPy #

**Version:** `0.1.0-alpha`

**Plug-and-play** `MCP` server running in `Docker`. Add your own `Python` tools by **dropping a file into a folder**.

## Table of Contents ##

1. [Architecture](#1-architecture)
    1. [Roles](#11-roles)
    2. [Tool layout](#12-tool-layout)
    3. [Communication](#13-communication)
    4. [Tool lifecycle](#14-tool-lifecycle)
    5. [Tool users](#15-tool-users)
    6. [Tool dependencies](#16-tool-dependencies)
    7. [Logging](#17-logging)
    8. [Tool isolation](#18-tool-isolation)

## 1. Architecture ##

<p align="center">
  <img src="./images/MCPy_architecture.svg" alt="MCPy architecture diagram">
  <br>
  <em>Figure 1. MCPy architecture overview</em>
</p>

### 1.1. Roles ###

#### MCPy Runner ####

This is the **main process** of the container, and it runs as `root`. It:

- **scans for tools** and **creates a user** for each of them,
- launches the `proxy`, and launches every tool under the user generated for it,
- serves the **tool list**, which it builds from the tool manifests,
- **kills tools** when the `proxy` asks for it, and **restarts** them,
- **collects the output** of all processes into the log.

#### MCPy Proxy ####

The `proxy` sits between the client and the tools. It accepts **requests** from the client, forwards them to `MCPy Tool`, waits for the response and sends it back to the client. It also **enforces timeouts** and keeps track of the jobs in progress.

It runs as the `mcpy` user and is restricted like a tool (*see [Tool isolation](#18-tool-isolation)*).

#### MCPy Tool ####

A **persistent process** started by the `runner`, running as its own generated user.

The tool author only writes plain functions. The `runner` starts `MCPy_tool.py`, which wraps `tool.py` in a `FastMCP` server, which turns those functions into something the `proxy` can call. This surrounding code is called the **wrapper** in the rest of this document.

#### MCPy Service ####

An **optional** web panel (or other page served over `HTTP`) that belongs to a tool. You define it with the `runService` function in `tool.py`, and it starts as a **thread** of the **tool process**.

Because it lives in the same process, it shares everything with the tool: memory, files and database. The two need no extra way of talking to each other.

### 1.2. Tool layout ###

Each tool is one folder in `tools/`. The **folder name is the tool name**. Folders starting with `.` are skipped.

- `manifest.json` - **required**. Holds the description, the parameters schema (`JSON Schema`), an **optional** timeout, **optional** `limits` and an **optional** `port`. The `port` is the only TCP port the tool may listen on, between `1024` and `65535` (*see [Tool isolation](#18-tool-isolation)*). Only the `runner` reads this file, the tool process never does.
- `requirements.txt` - **optional**. Packages the tool needs, in the standard `pip` format. No file means no dependencies.
- `tool.py` - **required**. Contains the `runTool` function with its helper functions, and an **optional** `runService` function.
- helper packages - **optional** subfolders, imported by `tool.py` with **relative imports** (`from .helpers import ...`). A large service (*e.g. a web panel with routes, templates and static files*) belongs here, and `runService` only starts it.

If `runService` exists, the wrapper starts it in a **separate thread** right after importing `tool.py`. This way the tool and the service see the **same module variables**.

> ℹ️ **INFO** The tool description and parameters schema come from the manifest, which is **read-only** for the tool. The tool process **cannot change what the model sees** about the tool, not even its own description.

#### Where a tool keeps its files ####

The `runner` starts every tool inside its own data folder, `/app_store/tool_data/mcpy_<uid>`. The folder:

- is on the `mcpy-store` volume, so the data **survives restarts**,
- has mode `700`, so **other tools cannot read it**,
- is also set as `HOME`.

To write files such as a database or a cache, use paths **relative to the working directory** (`./data.db`), **never absolute paths**.

> ⚠️ **WARNING** The working directory is the data folder, **not the tool folder**. Files shipped with the tool (*e.g. templates or static files*) therefore **cannot be opened with a bare relative path**. Build their paths from the location of the module instead e.g. `pathlib.Path(__file__).parent / "templates"`.

### 1.3. Communication ###

#### Client and proxy ####

The client talks to the `proxy` using `MCP` over `Streamable HTTP`, at `MCP_HOST:MCP_PORT` (*default `0.0.0.0:8000`*), path `/mcp`. `compose.yaml` publishes this port on `127.0.0.1:8000` only.

Authentication is controlled by the `MCP_AUTH_TOKEN` variable:

- **Set to a token** - every request must carry `Authorization: Bearer <token>`. The token must have at least **32** characters.
- **Declared but empty** (`MCP_AUTH_TOKEN=`, spaces alone count as empty) - the `proxy` runs **without authentication** and logs a warning.
- **Not declared at all** (*e.g. missing from `.env` or misspelled*) - the `runner` **does not start**, because the variable is **required**.

So turning authentication on is always a deliberate choice.

The `runner` hands the token to the `proxy` in its **environment**, never in its command-line arguments. Every user can read the arguments of a process (`/proc/<pid>/cmdline`), but only its owner can read its environment (`/proc/<pid>/environ`). The `proxy` also removes the token from `os.environ` right at start, so no code that dumps the environment later can show it. `/proc/<pid>/environ` still shows the token, because it holds the environment from the start of the process, but only `mcpy` and `root` can read it.

#### Checks on the Host and Origin headers ####

The `proxy` checks the `Host` header of **every request**. This protects against **DNS rebinding**.

Only these `Host` values pass (*the port in the header is ignored*):

- `localhost`, `127.0.0.1` and `::1`,
- the IP address on which the `proxy` received the connection, **as seen inside the container** (*e.g. `172.18.0.2`, not the address of the host*),
- the entries of `MCP_ALLOWED_HOSTS`.

Anything else gets `421`.

> ℹ️ **INFO** A client that connects to the **IP address of the host** (*e.g. `192.168.1.2`*) sends that address in `Host`, but `Docker` forwards the connection to the internal address of the container. The two do not match, so **add the address of the host to `MCP_ALLOWED_HOSTS`**.

Browsers also send an `Origin` header, which says what page the request comes from. It must have the same scheme, address and port as the request (*a page on another port of the same host is refused*), or both must be loopback addresses (*addresses of the local machine*). Otherwise the request gets `403`.

If the port is published to the network or sits behind a reverse proxy, **add the name or address clients use to `MCP_ALLOWED_HOSTS`**. Entries are comma separated, patterns like `*.example.com` work, but a bare `*` is refused.

#### Listening sockets of the proxy ####

The `proxy` does not open its network port itself. The `runner` creates the listening sockets and passes them to the `proxy` as open file descriptors. It does the same for the tools sockets.

The `proxy` sockets are created **early, before any code of a tool or its dependencies can run**, so nothing can take the port first.

The `runner` listens on **every address** that `MCP_HOST` resolves to, not only the first one (*e.g. both `127.0.0.1` and `::1` for `localhost`*).

It also keeps the sockets open while the `proxy` restarts. So during a restart no tool can grab the port either. A tool that got the port, at any moment, would receive client requests together with their tokens.

On top of that, no tool may bind the port of the `proxy` at all (*see [Tool isolation](#18-tool-isolation)*). This includes address families the `proxy` does not listen on, such as `[::]` next to `0.0.0.0`.

#### Proxy and tools ####

The `proxy` talks to a tool using `MCP` over `Streamable HTTP`, but through a **unix socket** instead of a network port. It opens a **new `MCP` session for every call**.

Each tool has its own socket, named after the tool user (*e.g. `/run/mcpy/mcpy_100001.sock`*). The socket is owned by the **tool user**, group `mcpy`, mode `660`, so **only the `proxy`** can connect to it. Other tools cannot reach it. A `localhost` port would be different, because it is open to every process in the container.

The `runner` **creates the socket** and passes it to the tool process as an open file descriptor, so the tool never needs the rights to create it. The `runner` also keeps the socket open across restarts of the tool, so its path never changes.

#### Proxy and runner ####

These two talk through the **unix socket** `/run/mcpy/runner.sock`, owned by `root`, group `mcpy`, mode `660`.

> ⚠️ **WARNING** This connection crosses a **privilege boundary**: the `mcpy` user talks to `root`. The `runner` accepts **only a tool id from its own list and a number**, never paths, commands or anything else it would have to interpret.

Tools are not in the `mcpy` group. The `runner` also asks the kernel who is on the other end (`SO_PEERCRED`) and accepts **only the current `proxy` process**.

Every message is **one line**. The `runner` sends the **full tool list** as one line of `JSON` when the `proxy` connects, and again on **every change** of a tool: its process ended, it is ready again, or it was given up.

Every entry in the list holds:

- the id, name, description, parameters and timeout from the manifest,
- the path of the tool socket,
- `generation` - the number of the current tool process,
- the state of the tool: `ready`, `restarting` or `unavailable`.

The `proxy` can send **exactly two requests**:

- `list_tools` - the `runner` sends the list again.
- `kill_tool <tool_id> <generation>` - kills that particular process of the tool. If the process has already ended or is not ready yet, the request is ignored, so a late request never kills the next process.

`kill_tool` gets no direct answer. The `proxy` learns everything from the lists sent when the process ends and when the tool is ready again.

#### Reporting that a process is ready ####

Once its server accepts connections, the wrapper writes the line `MCPY_READY` to its pipe.

Only then does the `runner` add a tool to the list, so the list **never holds a tool that did not start correctly**.

#### Client and service ####

The client reaches a service with plain `HTTP` on the `port` from the manifest. The port has to be published in `compose`.

### 1.4. Tool lifecycle ###

> ⚠️ **WARNING** Killing a tool **kills its service too**, because the service is a thread of the tool process.

#### Start, calls and timeouts ####

1. The `runner` creates the socket of the tool and starts the tool process on it. The wrapper reports **ready** once its server accepts connections, and only then does the tool join the list.

    A tool that is not ready within **60** seconds, or ends before it is ready, is **skipped**.

    Once all tools have started, the `runner` starts the `proxy` as the `mcpy` user and sends it the list. If the `proxy` cannot start, the **`runner` stops** with exit code `1`.

2. The `proxy` forwards every call to the tool, and can run several at the same time. A call that comes while the tool is restarting waits up to **120** seconds for it, then returns an error.
3. When a call exceeds its **timeout**, the `proxy` returns a timeout error to the client and sends `kill_tool` to the `runner`. A tool without a timeout in its manifest has **no timeout**.

    The timeout counts only while the call runs in the tool. Waiting for a restart is not included, and a call that is sent again gets its full timeout again.
4. The `runner` kills the whole process group of the tool (*the tool together with everything it started*) and starts the tool again. It uses `SIGKILL`, which cannot be ignored, because a hung tool may not react to the gentler `SIGTERM`.

    This restart **does not count** toward the restart limit, because a slow call is not a fault of the process.

5. As soon as the list shows a new, ready process, the `proxy` **sends the other unfinished jobs** of that tool again. The job that hit the timeout is **not** sent again.

    > ⚠️ **WARNING** A job that is sent again may have been **partly executed** before the kill, so its side effects (*e.g. a database write*) can happen **twice**.

#### How arguments are checked ####

Arguments are **not checked strictly** against the schema from the manifest. The wrapper checks them against the signature of `runTool` (*its parameter names and types*) in **lax mode**:

- Slightly malformed arguments are accepted (*e.g. `"5"` for a number*).
- Arguments that `runTool` does not take are **dropped**, unless it has `**kwargs`.
- A **missing** argument still fails the call.

The reason is that small models send such arguments now and then. Every error costs another call that fills up the context, and some models take an error as a broken tool and stop calling it.

The schema itself is still checked when the `runner` reads the manifest: it must be a valid `JSON Schema` of an object.

#### When a tool crashes ####

A tool process may **end on its own** after it was ready (*e.g. it crashes, or its service stops*). The `runner` then restarts it **at once**, on the same socket.

The `proxy` sends **every unfinished job** of the tool again, including the one that was running during the crash. Each call is sent again **at most once**. If the tool ends again during the same call, the call returns an error saying that it may have caused the crash and is not sent again.

Sometimes the `proxy` gets **no response at all**, because the connection to the tool breaks or cannot be opened. It then waits up to **5** seconds to see whether the tool process ends. If the tool is **still running and ready** after that time, this was not a crash: the client gets an error and the call is **not sent again**.

> ⚠️ **WARNING** A job that crashes the tool runs **twice** before it returns its error. Both crashes count toward the restart limit, but one such call stays below it, so the tool keeps working for other calls.

#### Restart limit ####

A tool gets **at most 3 restarts in a row**. If its process ends one more time, the `runner` **gives up** on it until the container is started again.

The counter goes back to zero only if a process **worked for at least 300 seconds** after it was ready, before it ended. A tool that crashes only now and then (*e.g. once an hour*) is therefore restarted every time.

If a restarted process does not last that long, the counter is not reset and keeps growing. It makes no difference how it failed:

- it crashed less than **300** seconds after it was ready,
- it crashed during start, before it was ready,
- it hung during start and was not ready within **60** seconds.

A slow start does not help either, because only the time **after** the process is ready counts toward the **300** seconds.

> ℹ️ **INFO** Killing a tool because a call hit its **timeout** does not increase the counter.

#### A tool that was given up ####

Its state in the list changes to `unavailable`. The `proxy` **keeps showing the tool**, so the tool list the client sees does not change.

Every call is answered at once with an error. It says that the tool is **permanently unavailable** until the server restarts, that it should not be called again and that the user should be told. A plain "unavailable" sounds temporary, so a model would keep calling the tool.

In place of the dead tool, the `runner` also starts the **wrapper alone** (`MCPy_tool.py --unavailable`) on the same socket. This process **does not import the tool** and answers every call with the same error. It is there in case a call still reaches the socket before the `proxy` sees the new state. It does not load the tool's packages either, so it works even when they are broken.

This process is never restarted, so the `runner` **closes its own copy** of the socket and keeps only the socket file. Once the process ends too, nothing holds the socket, and a client gets `Connection refused` right away.

#### Cleanup after a process ends ####

When a tool process ends, the `runner` **kills its whole process group**, so nothing the tool started keeps running. This is needed because on Linux a child process is not killed together with its parent, it is only handed over to `PID 1` (*the first process of the container*).

> ℹ️ **INFO** `init: true` in `compose` makes `tini` (*a minimal init program*) the `PID 1` of the container. It passes signals to the `runner` and **reaps** orphaned processes, meaning it cleans up the ones that have ended. Without that they would stay as zombies, because the `runner` waits only for the processes it started itself.

#### Restarting the proxy ####

The `proxy` is restarted the same way, at most **3** times in a row. If it ends one more time, the **`runner` stops** with exit code `1`, because the server is useless without the `proxy`. The restart policy of `compose` then starts the container again.

### 1.5. Tool users ###

The `runner` keeps a **registry** on the volume that maps `tool name` -> `UID` (*the numeric id of a user*). Thanks to this, a tool keeps the **same `UID`** across restarts and keeps access to its data.

#### Names ####

- The user and its group are both named `mcpy_<uid>` (*e.g. `mcpy_100001`*), and the group id (`GID`) equals the `UID`.
- The user name is **built from the `UID`, never from the tool name**. Nothing from the tools directory reaches `useradd`, and every tool name gets a valid user.
- A tool is identified **by its folder name**, used exactly as it is. The filesystem guarantees that two tools **cannot share a name**, so the manifest holds no name at all.
- The `MCP` specification recommends the characters `A-Z`, `a-z`, `0-9`, `_`, `-` and `.`. A tool name with other characters, or longer than **128** characters, is **still loaded**, but the `runner` logs a **warning**, because some clients may reject such a tool.

> ⚠️ **WARNING** A new tool that reuses the name of a removed one **takes over its user and data**. Removing the data of an old tool is a manual decision of the administrator.

#### A lost or broken registry ####

A tool is always written to the registry **before** any of its folders is created. So the registry should always reach at least the highest `UID` found among the folders.

Entries were lost if either of these is true:

- the registry is **missing**, but tool folders exist,
- a folder has a **higher `UID`** than anything in the registry.

Old `UIDs` can then no longer be matched to tools. The `runner` **starts a new registry** and gives every tool a new `UID`, above all existing folders. It deletes the package folders and `uv` caches, since packages are reinstalled anyway, but **keeps the data folders** so you can recover them by hand.

> ⚠️ **WARNING** A registry that is **not valid `JSON` stops the `runner`**. It was most likely edited by hand, and starting over would cut every tool off from its data.

### 1.6. Tool dependencies ###

Every tool gets **its own packages folder**, `/app_store/tool_packages/mcpy_<uid>`, on the `mcpy-store` volume. Like everything else that belongs to a tool, it is named after the tool user.

The folder is filled from the tool's `requirements.txt` with `uv pip install --target`. The result is a plain folder of packages, **not a venv**, so a tool never runs on a `Python` interpreter of its own (*see [Tool isolation](#18-tool-isolation)*).

Separate folders mean tools **cannot conflict** with each other's package versions. They can only conflict with the versions the server uses.

#### Packages shared with the server ####

- `fastmcp`, `uvicorn` and the other server packages **always come from the server**, because they come first on `sys.path`. If a tool or one of its dependencies needs them, they are also installed into its folder, but that copy is never used.
- A tool can therefore import any server package, even one its `requirements.txt` does not list. It should still list everything it uses.
- Every install is given the server's package versions as **constraints**. The `Dockerfile` writes them with `uv pip freeze` to `/app/server_constraints.txt`.
- As a result, a package that the server also has is installed in the **same version**, and the tool's dependencies are worked out against what it will actually get at run time.

> ⚠️ **WARNING** A tool that requires a **conflicting version** fails to install, with an error in the log, and **is not started**.

#### When packages are installed ####

The `runner` runs `uv pip install` **on every start**, without storing any hash of the requirements. If the installed packages already satisfy them, `uv` only checks this and **does not contact the package index**, so restarts work without internet. A tool without `requirements.txt` is skipped.

`uv pip install` **never removes** packages. A package you delete from `requirements.txt` stays in the folder until the packages are reinstalled.

#### Reinstalling all packages ####

Set the `MCP_RELOAD_PACKAGES` environment variable in `config/.env`:

- `true` - the `runner` **deletes and reinstalls the packages of all tools** on start. There is no cache to reuse, so every package is downloaded again.
- `false` or not set - no reinstall.
- any other value - a **configuration error**, as for the other `MCP_*` variables.

> ⚠️ **WARNING** The variable is checked on **every start**. A container restart keeps its environment, so while the variable stays `true`, **every restart reinstalls all packages** and needs internet. After the reinstall, set it back to `false` (or remove it) and recreate the container with `docker compose up -d`.

#### Keeping the install safe ####

> ⚠️ **WARNING** Packages are installed **as the tool user**, never as `root`. Installing a package from source runs its build code, so installing as `root` would give **any dependency of any tool** `root` in the container.

That build code still runs **outside the sandbox** (*the restrictions described in [Tool isolation](#18-tool-isolation)*), because it has to start programs. The install is therefore contained in other ways.

**Fresh cache.** The tool user runs `uv` with a new `uv` cache in `/app_store/uv_cache/mcpy_<uid>`. The `runner` deletes it when the install ends, also after a failed one. A cache kept between installs would let a tool plant packages in it, and their build code would then run outside the sandbox on the next install.

**Locked packages.** During the install, the packages folder belongs to the tool user (*mode `700`*). Afterwards the `runner` hands it over to `root`, with the group of the tool user, so the tool **can read its packages but not change them**:

- folders get mode `750` and files `640` (*`750` if they were executable*),
- `setuid` and `setgid` bits are removed.

A build could leave a symbolic link in the folder, but it reaches nothing outside it: `chown -R` changes the link itself, not what it points to, and `chmod -R` skips links.

**Process limit.** `uv` runs through `prlimit --nproc=1024`, in its own session. The limit counts all processes and threads of the tool user together and cannot be raised again. A fork bomb in build code stops there instead of using up the process ids of the whole container. For comparison, installing 15 packages from source at once on 8 cores peaks at about **54**.

**Processes that try to escape.** While `uv` runs, the `runner` checks every second for processes of the tool user whose parent is `PID 1`. These have left the process tree of `uv` (*e.g. a daemon started by `setup.py`*), and the `runner` kills them. Such a process could otherwise hold open a pipe that `uv` reads from, and `uv` would wait for it until the timeout.

**Final cleanup.** Once `uv` ends, for any reason, the `runner` kills **every process of the tool user** by running `kill(-1, SIGKILL)` as that user. The tool has not been started yet, so nothing belonging to its user should be alive. This way nothing left by the build survives to run outside the sandbox or to keep writing to the packages after they are locked.

**Limited output.** Only the last **64 KB** of the `uv` output are kept, and they are logged only if the install fails. They are logged with `repr`, so build code can neither fill up the memory of the `runner` nor add fake lines to the log.

> ⚠️ **WARNING** The check for escaped processes is **not airtight**. Build code can keep passing the pipe on to new child processes, each leaving the tree right before the next check, and so hold up the server start until the install timeout (**600** s). Then every process of the tool user is killed and the tool is skipped. The worst case is a delayed start, not code that stays outside the sandbox.

> ⚠️ **WARNING** **Check what is in `requirements.txt`** before adding a tool. Besides package names it may contain options such as `--index-url`, `--extra-index-url` or `-r <path>`, so it can pull packages from outside `PyPI` or read files outside the tool folder.

### 1.7. Logging ###

The `runner` is the **only process that writes the log file**. This avoids several processes writing to and rotating one file at the same time. The logs are in `/app_store/logs` with mode `700`, so tools cannot read them, and so cannot see the output of other tools.

All other processes (the `proxy` and every tool) write only to their own pipe.

#### How a record reaches the log ####

1. The `runner` starts each process with `stdout` and `stderr` **merged into one pipe**.
2. The wrapper in the tool process sends every log record as **one line** in the format `LEVEL|logger:function:line|message`, with `\` and newlines in the message escaped.
3. The `runner` reads the pipe **line by line** and logs every record through `loguru` with its level. The origin of the record is written as `<tool name>/<logger>:function:line`.

Any line in a different format (*e.g. written straight to the pipe by C code or a child process*) is logged as `INFO`, with the tool name as its origin.

For a tool author this means: log with the standard `logging.getLogger(__name__)`. Plain `print` works too and also ends up in the log.

> ℹ️ **INFO** `stdout` of a tool is **not used to talk to the `proxy`**, because `MCP` runs over the unix socket. So `print` in a tool **cannot break** that communication.

#### What stops a tool from abusing the log ####

- The `runner`, not the tool, adds the tool name to the origin, so a tool **cannot pretend** to be the server or another tool.
- Messages are logged with `repr`, so newlines and control characters show up escaped (*`'line 1\nline 2'`*) and a tool **cannot add fake lines**. A whole traceback also takes one line.
- **Color codes** are removed before logging.
- Lines longer than **64 KB** are **truncated** and marked with `[line cut]`, so one tool cannot flood the log.

Every pipe is also read **continuously**, by a separate thread per process. A pipe holds only about **64 KB**, and a tool that fills it **blocks on write** and looks hung until it hits its timeout.

### 1.8. Tool isolation ###

Every tool runs as **its own user**, so tools cannot read or change each other's files. Each one has:

- its own data folder (*mode `700`*),
- its own packages folder (*mode `750`, readable only by that tool, see [Tool dependencies](#16-tool-dependencies)*).

#### A tool sees only its own code ####

The `tools/` folder is mounted at `/app_private/tools`. `/app_private` belongs to `root` with mode `700`. Linux checks the right to enter every folder along a path, so **no tool can reach anything below it**, whatever the file modes on the host are.

On every start, the `runner` copies each tool to `/run/mcpy/tools/mcpy_<uid>/<tool name>`, and the tool runs from that copy. The copy belongs to `root`. Its parent folder `mcpy_<uid>` has the group of the tool user and mode `750`, so only this tool can enter it, and it can read the copy but not change it.

Symbolic links are copied as links and opened with the rights of the tool, so a link to another tool gives it nothing.

> ⚠️ **WARNING** The `runner` **refuses to start** if `/app_private` is open to other users, because the copies would then protect nothing.

#### Restrictions are applied before tool code runs ####

The wrapper also restricts its own process, and it does so **before any code the tool user could change runs**.

The `runner` starts the wrapper with the server's interpreter (`/usr/local/bin/python -I`). Up to the moment of restriction, only files from the image owned by `root` run: the interpreter, the `.pth` files (*files `Python` processes automatically at startup*) and packages of the server (`fastmcp`, `uvicorn`), and the wrapper itself.

Only after the restrictions are in place does the wrapper add the tool's packages folder to `sys.path` and import the tool. The `.pth` files from that folder run at this point, already restricted.

#### No new processes or programs ####

A `seccomp` filter blocks `execve`, `fork`, `vfork`, and `clone` when it is not used to create a thread. So `subprocess`, `os.system` and `os.fork` fail with `PermissionError`, while **threads still work**. The filter cannot be removed and covers every thread.

The filter also handles these cases:

- `shmget`, `semget` and `msgget` are blocked. They create System V shared memory, semaphores and message queues, which stay around after the process that made them ends, so a tool could fill the `RAM` with segments that no limit counts. A tool never needs them, since it is one process whose threads share all memory anyway.
- `clone3`, a newer version of `clone`, gets the answer "this system call does not exist". The filter has to know whether a call creates a thread or a process, but `clone3` passes that information in memory, which the filter cannot read. `glibc` then falls back to the older `clone`, which the filter can check.
- A system call made through another ABI (*e.g. 32-bit*) kills the process.
- Calls of the `x32` ABI are refused, because their numbers would slip past the list.

#### Resource limits ####

The manifest may have a `limits` key. The values are applied as **hard limits**, which a tool cannot raise again.

- `memory_mb` - address space and private writable memory (`RLIMIT_AS`, `RLIMIT_DATA`), default `2048`. Going above it raises `MemoryError`.
- `cpus` - number of CPU cores the tool may run on, default `1`. Tools are assigned cores in turn, and the `seccomp` filter also stops them from moving to other cores.
- `max_file_mb` - largest file the tool may write (`RLIMIT_FSIZE`), default `1024`. A larger write fails with `OSError: File too large`.
- `max_threads` - threads of the tool user (`RLIMIT_NPROC`), default `128`.
- `max_open_files` - open file descriptors (`RLIMIT_NOFILE`), default `1024`.

```json
"limits": {
    "memory_mb": 512,
    "cpus": 2
}
```

If `memory_mb`, `cpus` or `max_open_files` ask for more than the container has, they are **lowered to what is available**, with a warning in the log. An unknown key, or a value that is not a positive integer, makes the manifest **invalid**, so a typo never silently falls back to the default.

> ⚠️ **WARNING** `memory_mb` does **not limit the `RAM` actually used**. That cannot be done without `cgroups`, because Linux ignores `RLIMIT_RSS`. It limits the **address space** (*all memory the process has reserved*), which is always larger than the memory in use. A tool may therefore need a higher value than the memory it really uses.

The `runner` sets `MALLOC_ARENA_MAX=2` for every tool. Otherwise `glibc` gives threads their own memory arenas, each taking 64 MB of address space, which would eat up the `memory_mb` of a tool with many threads.

Total CPU time (`RLIMIT_CPU`) is not limited, because it counts over the whole life of the process and would kill a long-running tool.

#### No connections to the container itself ####

`iptables` firewall rules reject every new connection from a tool user to an address of the container, over IPv4 and IPv6. This covers the services of other tools, the port of the `proxy` and anything else listening there. For these rules the container needs the `NET_ADMIN` capability.

A tool can still:

- **listen** on its own port (*see below*) and answer clients from outside (*e.g. on a published service port*),
- reach other hosts,
- use the DNS server of `Docker`.

#### Only its own port ####

A `Landlock` ruleset allows a tool to bind a TCP socket **only to the `port` from its manifest**, over IPv4 and IPv6. Without `port`, the tool may bind no TCP port at all.

```json
"port": 8001
```

Any other `bind` fails with `PermissionError`. A tool can therefore take neither the port of the `proxy` nor the port of another tool's service (*e.g. while that tool restarts*). Outgoing connections are not restricted by these rules. The ruleset cannot be removed and covers every thread started later.

Two kinds of ports are never allowed:

- **Ports below `1024`** make the manifest invalid. They belong to system services (*e.g. SSH on `22`*), and `Docker` lets every user in the container bind them.
- **Port `0`** (*asks the kernel to pick any free port*) is refused, because a tool could bind it over and over until the kernel hands out the port it wants.

> ⚠️ **WARNING** The `runner` **refuses to start** if a `port` is the same as the port of the `proxy` (`MCP_PORT`), or if two tools declare the same one. It lists every conflict in the log.

> ⚠️ **WARNING** `Landlock` restricts **TCP only**. A tool can still bind any **UDP** port, so a service on UDP is **not protected** against another tool taking its port.

#### The proxy is restricted too ####

The `proxy` runs as the `mcpy` user with:

- the same `seccomp` filter,
- the same `Landlock` ruleset, without any port (*it gets its sockets from the `runner`*),
- its own limits: `2048` MB of address space, `16` MB per file, `256` threads, `4096` open files and every CPU core.

Its `UID` is outside the range used for tool users, so the `iptables` rules do not apply to it.

#### No shared temporary folders ####

`/tmp`, `/var/tmp` and `/run/lock` are closed in the image. `/dev/shm` and `/dev/mqueue`, which `Docker` mounts when the container starts, are closed by the `runner` on startup.

Instead, each tool gets its data folder as `TMPDIR`, so `tempfile` keeps working. A tool can neither plant files for another one nor write outside its own folder.

#### Disk space is not limited ####

> ⚠️ **WARNING** **There is no limit on the disk space a tool can use.** A tool can fill the `mcpy-store` volume, and with it the disk of the host.

A tool does not even need a new process to do that: copying from `/dev/urandom` into its data folder with `shutil.copyfileobj` is enough. `max_file_mb` only limits a single file, not the number of files. Checking the usage every few seconds is far too slow, because a disk can write gigabytes in that time.

A real limit has to be enforced by the kernel at the moment of writing. There is **no universal way** to do that on any filesystem without giving the container `CAP_SYS_ADMIN`:

- Per-user disk quotas need a filesystem with quotas enabled (*e.g. ext4 with `usrquota`, or XFS*), and setting them needs `CAP_SYS_ADMIN`.
- A size-limited filesystem per tool (*a loop device, `tmpfs` or `FUSE`*) needs `CAP_SYS_ADMIN` to be mounted. `tmpfs` also lives in `RAM` and is lost on restart.

If the volume does fill up, tools get `No space left on device`. Running tools keep working, but nothing new can be written to the volume: no logs, registry or packages, and no data of any other tool.

> ℹ️ **INFO** **Good practice**: to keep the host safe, put the volume on a **separate filesystem with a fixed size** (*a partition, an LVM volume or an image file mounted through `/etc/fstab`*). Every tool has a fixed `UID`, so if the host filesystem supports it, the administrator can also set **per-tool quotas** on the host, e.g. `setquota -u 100001 ...`.

#### Host requirements ####

> ⚠️ **WARNING** MCPy needs a host kernel with **`Landlock` ABI 4**, which means **Linux 6.7** (*January 2024*) **or newer**. `Landlock` must be enabled: the list in `/sys/kernel/security/lsm` must contain `landlock`.

`Docker` containers share the kernel of the host, so the image cannot bring its own. On an older kernel, or with `Landlock` turned off, **neither the tools nor the `proxy` start**. Each of them exits with `Landlock is not available` or `Landlock ABI ... cannot restrict TCP ports` in the log.

> ⚠️ **WARNING** The `seccomp` filter is written for **`x86_64`** only. On another architecture (*e.g. ARM*) neither the tools nor the `proxy` start either.

#### Core dumps ####

The `runner` sets the core dump limit (`RLIMIT_CORE`) to **1 byte** for itself and every process it starts, and tools **cannot raise** it again.

A limit of `0` is not enough. When the host pipes core dumps to a program (*e.g. `apport` on Ubuntu*), the kernel ignores `0` and hands the memory of the crashed process to that program on the host. With a limit of `1`, the kernel skips the dump whether it goes to a file or to a program.
