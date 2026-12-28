# MCPy #
**Version:** `1.1.0` \
**License:** `MIT`

**Plug-and-play** `MCP` server running in `Docker`. You add your own tools in `Python` by **dropping a folder into `tools/`** - no writing a server, no rebuilding the image.

Each tool runs as a **separate process, under its own user**, with its own packages, data, and resource limits. The architecture and isolation details are described in [docs/MCPy_architecture.md](docs/MCPy_architecture.md).

## Table of contents ##

1. [Features](#features)
2. [Skills](#skills)
3. [Requirements](#requirements)
4. [Quick start](#quick-start)
5. [Configuration](#configuration)
6. [Connecting a client](#connecting-a-client)
7. [Changing the port](#changing-the-port)
8. [Adding tools](#adding-tools)
9. [Daily operations](#daily-operations)
10. [Managing tool data](#managing-tool-data)
11. [Updating the server](#updating-the-server)
12. [Troubleshooting](#troubleshooting)
13. [Repository structure](#repository-structure)
14. [License](#license)

## Features ##

You don't need to know how to build an `MCP` server. **You write a tool, `MCPy` does the rest**: the protocol, the connection with the client, and authentication.

- **A tool is just a folder** - a short description of what it does (`manifest.json`) and a `Python` function that does it (`tool.py`). Put it in `tools/` and restart the container, **no image rebuild**.
- **Let a model write it** - the repository comes with a ready **skill**, [`mcpy-tool-writing`](skills/mcpy-tool-writing/SKILL.md). Give it to your coding agent and describe the tool you want. The skill tells the model how to write it and how to **check it** before handing it to you.
- **Help with the server** - the second skill, [`mcpy-user-guide`](skills/mcpy-user-guide/SKILL.md), lets the model guide you through setup and problems.
- **No environment to set up** - need a library? Just add it to the tool's `requirements.txt`. **`MCPy` handles the rest**: it installs the packages and keeps them separate for every tool.
- **One broken tool doesn't stop the others** - each runs separately, with limited access and resources. A tool that crashes or exceeds its time limit is restarted.
- **Web panel if you need one** - a tool can also serve its own page, e.g. to show its data.

## Skills ##

A **skill** is a folder with instructions that a coding agent reads before a task. The repository comes with two, in `skills/`:

- [`mcpy-tool-writing`](skills/mcpy-tool-writing/SKILL.md) - for writing and fixing tools. It includes `scripts/tool_checker.py`, which checks a tool folder before it gets to the server.
- [`mcpy-user-guide`](skills/mcpy-user-guide/SKILL.md) - for setup, configuration and troubleshooting of the server.

To use a skill, copy its whole folder to the place where your agent looks for skills.

> ⚠️ **WARNING** Skills **match one release** of `MCPy`. After updating the server, **replace your copies** with the ones from the new release, the whole folder together with the script.

## Requirements ##

- `Docker` with `Docker Compose` v2.
- **`x86_64`** processor. On `ARM` (*e.g. `Raspberry Pi` or a `Mac` with an `Apple` chip*) the server does not work.
- On a `Linux` host with **kernel 6.7 or newer** and `Landlock` enabled - the second command must print `landlock found`:

    ```bash
    uname -r
    grep -qw landlock /sys/kernel/security/lsm && echo landlock found || echo landlock not found
    ```

- On a `Windows` host (*`PowerShell`*), ask `WSL` instead:

    ```powershell
    wsl uname -r
    wsl -u root sh -c "mount -t securityfs none /sys/kernel/security 2>/dev/null; grep -qw landlock /sys/kernel/security/lsm && echo landlock found || echo landlock not found"
    ```

    > ℹ️ **INFO** With `Docker Desktop` on `Windows` the "host kernel" is the **`WSL2` kernel**, so the **6.7** requirement applies to `WSL` too. Older `WSL` releases ship kernel **6.6**, which is too old - update it with `wsl --update` and restart `Docker Desktop`.

> ⚠️ **WARNING** The container uses **the host kernel**. Without `Landlock`, or on a kernel older than **6.7**, the server will not work. Versions **6.7** to **6.11** work, but **6.12** or newer is recommended, because it isolates tools from each other better.

## Quick start ##

The commands work the same in a `Linux` shell and in `PowerShell` on `Windows`, except where a separate `Windows` version is given.

1. **Clone the repository** and enter it:

    ```bash
    git clone https://github.com/Mateusz-Chwistek/MCPy.git
    cd MCPy
    ```

2. **Copy the example configuration file:**

    ```bash
    cp config/.env.example config/.env
    ```

    > ⚠️ **WARNING** **Without `config/.env` the server will not start.** `compose.yaml` does not require the file, but without it the `MCP_AUTH_TOKEN` variable **is not declared**, and the `runner` then exits deliberately.

3. **Generate a token** and **write it into `config/.env`** as `MCP_AUTH_TOKEN=<token>` (**min. 32** characters):
    The token is optional but recommended for security. Without it, leave `MCP_AUTH_TOKEN=` empty, but **do not remove the line**.

    > ℹ️ **INFO** With several clients, give each its own token and separate them with commas: `MCP_AUTH_TOKEN=<token1>,<token2>`, see [Configuration](#configuration).

    ```bash
    python3 -c "import secrets; print(secrets.token_urlsafe(32))"
    ```

    On `Windows` (*`PowerShell`, no `Python` needed*):

    ```powershell
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    [Convert]::ToBase64String($bytes)
    ```

4. **Set `MCP_ALLOWED_HOSTS` in `config/.env`** if clients connect to the container via any name or address other than `localhost`, `127.0.0.1`, or `::1`, e.g. *`mcpy`*. Comma-separated, only the name, without `http://` and the port.

    > ℹ️ **INFO** In this example llama.cpp server connects via llama.cpp proxy using container name: `http://mcpy:8000/mcp`, as such we need to add `mcpy` to `MCP_ALLOWED_HOSTS`.
    
    ```text
    MCP_ALLOWED_HOSTS=mcpy
    ```

    Skip this step if the client connects via `localhost`, `127.0.0.1`, or `::1`.

5. **Create the `tools/` folder** for your tools. The repository contains only examples, in `tools_example/`, so **updating `MCPy` (*`git pull`*) will not remove or overwrite your tools**. To start from the examples, copy them:

    ```bash
    cp -r tools_example tools
    ```

    or create an empty folder:

    ```bash
    mkdir tools
    ```

6. **Optionally create `compose.override.yaml`** to publish tool panels, change the published ports, or set the time zone of the log. The file can **override any setting of `compose.yaml`**, and `docker compose` merges the two on its own. Put your changes there instead of editing `compose.yaml`, so **updating `MCPy` will not remove or overwrite them**:

    ```bash
    cp compose.override.example.yaml compose.override.yaml
    ```

    > ℹ️ **INFO** **Edit the copy before the start**: it sets the time zone `Europe/Warsaw` and publishes the server on port `8000` and the `greeting` example panel on port `8081`, see [Changing the port](#changing-the-port).

    > ⚠️ **WARNING** The number after the last `:` in a port line **must match** `MCP_PORT` for the server, or `port` in `manifest.json` for a tool panel. Otherwise nothing answers.

7. **Optionally add scripts that set up the image**, e.g. to install certificates or extra packages. Put `*.sh` files in a `scripts/` folder next to the `Dockerfile` and the build runs them. Skip this step if you need nothing of the kind. Details are in [Image setup scripts](docs/MCPy_architecture.md#10-image-setup-scripts).

8. **Build the image and start the container:**

    ```bash
    docker compose up -d --build
    ```

9. **Check the startup log:**

    ```bash
    docker compose logs -f mcpy
    ```

The `MCP` server is now available at `http://localhost:8000/mcp`. Tool panels are **not published by default**, see [Changing the port](#changing-the-port).

> ℹ️ **INFO** `compose.yaml` publishes the ports **only on `127.0.0.1`**, so the server is unreachable from other computers. To change that, see [Changing the port](#changing-the-port).

## Configuration ##

All server settings live in `config/.env`. Missing or empty values take defaults from `src/helpers/settings_helpers.py`, with the exception of `MCP_AUTH_TOKEN`.

- `MCP_AUTH_TOKEN` - the token every client sends as `Authorization: Bearer <token>`, **min. 32** characters. Several tokens separated by commas are several clients.

    The line **must be there**, otherwise the server stops. Leaving it empty (`MCP_AUTH_TOKEN=`) turns authentication off, with a warning in the log.

    > ℹ️ **INFO** Calls of one client to the same tool run **one at a time**, other calls run together. Without a token all clients count as one. Give every tool a `timeout`, so a hung call does not block it.

- `MCP_ALLOWED_HOSTS` - the names or addresses clients connect to the server by, comma-separated, in addition to `localhost`, `127.0.0.1`, and `::1`. Patterns like *\*.example.com* work, and a bare `*` is rejected. Any other `Host` header gets a `421` return code.
- `MCP_PORT` - the proxy port **inside the container**, default `8000`.
- `MCP_HOST` - the listen address inside the container, default `0.0.0.0`. **Normally leave it as is**: with `127.0.0.1` the server is reachable only from inside the container, so neither the host nor other containers can connect. To limit who can reach the server, change the published address in [`compose.override.yaml`](#changing-the-port) instead.
- `MCP_VERBOSE_LEVEL` - console log verbosity: `NONE`, `LOW`, `MID`, or `HIGH`, in any letter case. The log file is always at `HIGH`.
- `MCP_RELOAD_PACKAGES` - `true` removes and reinstalls all tools' packages on **every** start.

    > ⚠️ **WARNING** After the reinstall, **set it back to `false`**, otherwise every container restart downloads all the packages again and requires internet access.

> ℹ️ **INFO** After changing `config/.env`, restart the container: `docker compose down` and `docker compose up -d`. A plain `docker compose restart` keeps the old environment variables.

## Connecting a client ##

The server speaks `MCP` over `Streamable HTTP`, path `/mcp`. If `MCP_AUTH_TOKEN` is set, every request must carry the `Authorization: Bearer <token>` header. With an empty token no header is needed, so leave it out of the examples below.

### Client on the same host ###

Address: `http://localhost:8000/mcp`. Example for `Claude Code`:

```bash
claude mcp add --transport http mcpy http://localhost:8000/mcp --header "Authorization: Bearer <token>"
```

Many clients take a `JSON` configuration in this form:

```json
{
    "mcpServers": {
        "mcpy": {
            "url": "http://localhost:8000/mcp",
            "headers": {
                "Authorization": "Bearer <token>"
            }
        }
    }
}
```

### Client in another container, e.g. llama.cpp ###

When the client runs in another container (*e.g. with a `llama.cpp` proxy on the server side*), it connects to `MCPy` by container name, not by `localhost`:

1. **Make sure both containers share a `Docker` network.**
    - Both in one `compose` project (*e.g. `MCPy` added with `include`*): nothing to do, `compose` connects them on its own.
    - Separate projects: attach the client container to the `MCPy` network:

        ```bash
        docker network connect mcpy_default <client-container>
        ```

2. Append the container name to `config/.env`:

    ```text
    MCP_ALLOWED_HOSTS=mcpy
    ```

    > ⚠️ **WARNING** **Without this, the connection will not work.** The client sends the `Host: mcpy:8000` header, and `mcpy` is not in the default list, so the proxy answers `421 Misdirected Request`.

3. Restart the container (`docker compose down`, `docker compose up -d`).
4. Point the client at `http://mcpy:8000/mcp` and provide the token, if one is set. In the `llama.cpp` web UI also **tick "Use llama-server proxy"** for this server (*`llama-server` has to be started with `--ui-mcp-proxy`*), so that `llama-server` itself connects to `mcpy`, not your browser.

> ℹ️ **INFO** Other containers connect to the **container port** (`MCP_PORT`), while the host uses the **published port**. With an `8015:8000` mapping, another container connects to `mcpy:8000` and the host to `localhost:8015`.

### Access from the network ###

> ⚠️ **WARNING** The server speaks plain **HTTP**, so the token, the arguments of calls and their results travel in **clear text**. Whoever listens on the network can read them and use the token. When the server or a tool panel is reachable from **outside localhost**, put it behind a **reverse proxy with HTTPS** (*a server in front of it that encrypts the connection, e.g. `nginx` or `Caddy`*).

To connect from another computer, publish the port on a network address (*see [Changing the port](#changing-the-port)*) and append to `MCP_ALLOWED_HOSTS` the name clients connect to the server by, e.g. *MCP_ALLOWED_HOSTS=mcpy,my-server.example.com*.

## Changing the port ##

Ports are changed in `compose.override.yaml`, which `docker compose` uses automatically alongside `compose.yaml`:

If you have not created it in [Quick start](#quick-start) yet, copy the example:

```bash
cp compose.override.example.yaml compose.override.yaml
```

> ⚠️ **WARNING** `!override` **replaces the whole `ports` list** of `compose.yaml`, so **repeat every port you want to keep**, also the ones you do not change. A port left out is no longer published. Without `!override`, `compose` would append the new ports to the old ones.

`compose.yaml` publishes only the server. To **add the panel of a tool** (*here `greeting`*), a list without `!override` is enough, because it is appended:

```yaml
services:
    mcpy:
        ports:
            - "127.0.0.1:8001:8001" # greeting panel
```

To **change the server port** to `8015`, `!override` is needed. The panel port does not change, but still has to be listed:

```yaml
services:
    mcpy:
        ports: !override
            - "127.0.0.1:8015:8015" # server, changed
            - "127.0.0.1:8001:8001" # greeting panel
```

On top of that, in `config/.env`:

```text
MCP_PORT=8015
```

To expose the server on the network, replace `127.0.0.1` with the host's address or remove it entirely (*listen on all interfaces*) and set `MCP_ALLOWED_HOSTS`. Read the warning in [Access from the network](#access-from-the-network) first.

## Adding tools ##

> ⚠️ **WARNING** **Add only tools you trust.** A tool is code that runs on your server, and so are the packages it installs. Before you add a tool from someone else, read its code, `requirements.txt` and `manifest.json`.

Each tool is one folder in `tools/`. **The folder name is the tool name.** It may hold only `A-Z`, `a-z`, `0-9`, `_`, `-` and `.` (*at most 128 characters*) and cannot be `runner` or `proxy`, otherwise the tool is skipped. The simplest tool looks like this:

```text
tools/
    hello/
        manifest.json
        tool.py
```

`manifest.json` - the description and parameters the model sees:

```json
{
    "description": "Greets a person by name.",
    "timeout": 10,
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Name of the person to greet."
            }
        },
        "required": ["name"],
        "additionalProperties": false
    }
}
```

`tool.py` - the `runTool` function, whose arguments correspond to the parameters in the manifest:

```python
def runTool(name: str) -> str:
    return f"Hello, {name}!"
```

Optional:

- `requirements.txt` - the tool's packages in `pip` format.
- `.env` - the tool's settings and secrets, e.g. an `API` key. The tool loads it with `dotenv.load_dotenv(pathlib.Path(__file__).parent / ".env")`, other tools cannot read it. Variables from `compose.yaml` and `config/.env`, including `TZ`, **do not reach the tools**, see [Settings and secrets of a tool](docs/MCPy_architecture.md#settings-and-secrets-of-a-tool).
- `runService` in `tool.py` - an `HTTP` panel launched in the tool's thread. It requires a `port` key in the manifest (**min. port `1024`**) and that port published in `compose.override`. The panel is **not protected** by `MCP_AUTH_TOKEN`, and other containers in the same `Docker` network can reach it even when its port is not published, see [MCPy Service](docs/MCPy_architecture.md#mcpy-service).
- `limits` in the manifest - `memory_mb`, `cpus`, `max_file_mb`, `max_threads`, `max_open_files`.
- `programs` in the manifest - names of system programs the tool may start, e.g. `["ffmpeg"]`. They must be installed in the image with a script in `scripts/`, see [Programs a tool may start](docs/MCPy_architecture.md#programs-a-tool-may-start).
- `resend` in the manifest - set it to `false` when a call **must not run twice** (*e.g. it sends a message*). By default a call interrupted by a crash or restart of the tool is sent once more.
- subfolders with helper modules, imported relatively (`from .helpers import ...`).

> ⚠️ **WARNING** Tools run **with restrictions**, so some libraries do not work in them. Before you write a tool, see [What does not work in a tool](docs/MCPy_architecture.md#what-does-not-work-in-a-tool).

> ℹ️ **INFO** **Good practice**: when a model writes your tools, give it the **`skills/mcpy-tool-writing/` skill**. It describes how to write a tool and holds `scripts/tool_checker.py`, which checks a tool folder the way the server does. The model runs it on the tool and fixes the reported problems **before** handing the tool to you. The skill works on its own, without the rest of the repository.

Ready examples are in `tools_example/sleep` (*the simplest tool*) and `tools_example/greeting` (*web panel, dependencies, settings in `.env`, limits*). The full description of the manifest, the limits, and the tool lifecycle is in [docs/MCPy_architecture.md](docs/MCPy_architecture.md).

> ⚠️ **WARNING** There is **no disk space limit** for a tool, so a single tool can fill the volume and, with it, the host's disk. When you run tools you do not fully trust, keep the volume on a **separate filesystem of a fixed size**.

## Daily operations ##

- **Adding or modifying a tool** - `tools/` is mounted into the container, so **no image rebuild is needed**. Just restart the container:

    ```bash
    docker compose down
    docker compose up -d
    ```

- **Changing the server code** (`src/`, `requirements.txt`, `Dockerfile`) or the image setup scripts in `scripts/` - requires an image rebuild:

    ```bash
    docker compose up -d --build
    ```

- **Live log** - `docker compose logs -f mcpy`. The log file is in `/app_store/logs` on the `mcpy-store` volume.
- **Stopping** - `docker compose down`. The tools' data, their packages, and the log remain on the `mcpy-store` volume.

> ⚠️ **WARNING** `docker compose down -v` **deletes the `mcpy-store` volume** along with all the tools' data.

## Managing tool data ##

### Removing a tool ###

Deleting the folder of a tool from `tools/` and restarting the container removes the tool, but **its data stays** on the volume. A new tool with the same name would get that data. To delete it too:

1. **Delete the folder** of the tool from `tools/` and restart the container:

    ```bash
    docker compose down
    docker compose up -d
    ```

2. **Find the `uid`** of the tool:

    ```bash
    docker compose exec mcpy cat /app_store/tool_users.json
    ```

3. **Delete its data and packages**, with that number in place of `<uid>`:

    ```bash
    docker compose exec mcpy rm -rf /app_store/tool_data/mcpy_<uid> /app_store/tool_packages/mcpy_<uid>
    ```

> ⚠️ **WARNING** **Do not edit or delete `tool_users.json`**. It connects every tool with its data. The entry of the removed tool can stay there.

### Backup and restore ###

The data of all tools is on the `mcpy-store` volume. To save it to `mcpy-backup.tar.gz` in the current folder:

```bash
docker compose down
docker compose run --rm -v "${PWD}:/backup" mcpy tar -czf /backup/mcpy-backup.tar.gz -C /app_store .
docker compose up -d
```

Your tools and settings are not on the volume, so **also copy** `tools/`, `config/.env`, `compose.override.yaml` and `scripts/`.

To restore the data, run in the folder with the backup:

```bash
docker compose down -v
docker compose run --rm -v "${PWD}:/backup" mcpy tar -xzpf /backup/mcpy-backup.tar.gz -C /app_store
docker compose up -d
```

> ⚠️ **WARNING** Restoring **replaces all current data** of the tools, because `down -v` deletes the volume first.

## Updating the server ##

1. **Download the new version:**

    ```bash
    git pull
    ```

2. **Compare `config/.env.example` with your `config/.env`** and add the settings that are new.

3. **Rebuild the image and restart the container:**

    ```bash
    docker compose up -d --build
    ```

4. **Check the startup log** for tools that did not start:

    ```bash
    docker compose logs -f mcpy
    ```

5. **Replace your copies of the [skills](#skills)**, if you use them.

Your tools, `config/.env`, `compose.override.yaml`, `scripts/` and the data of the tools **stay as they are**.

> ⚠️ **WARNING** A new version may bring **other versions of the server packages**. A tool that requires a different version of one of them will no longer install and is skipped. Change the version in its `requirements.txt`, see [Packages shared with the server](docs/MCPy_architecture.md#packages-shared-with-the-server).

## Troubleshooting ##

- **The container does not start, the log mentions `MCP_AUTH_TOKEN`** - `config/.env` or the variable in it is missing. See [Quick start](#quick-start), step **2**.
- **`421 Misdirected Request`** - the client connects by a name that is not in `MCP_ALLOWED_HOSTS` (*e.g. `mcpy` from another container*).
- **`403 Forbidden Origin`** - a web page in a browser connects to the server directly from a different address or port than the server's. Connect through the client's proxy instead (*e.g. "Use llama-server proxy"*). Clients outside the browser are not affected.
- **`401 Unauthorized`** - the token in the `Authorization` header is missing or wrong.
- **`Connection refused` from another container** - wrong port (*`MCP_PORT` counts, not the host port*) or the client container does not share a `Docker` network with `MCPy`.
- **`Landlock is not available`** - the host kernel is too old or `Landlock` is disabled. See [Requirements](#requirements).
- **`The container runs without a seccomp profile`** - the container was started with `seccomp=unconfined` or `privileged: true`. Remove that option, the runner does not start without the profile of the container runtime.
- **`The code of the server can be changed by users other than root`** - files in `/app` are writable for their group or for other users, e.g. the code is mounted from the host. Rebuild the image, or run `chmod -R go-w` on the mounted folder.
- **The tool is not in the list** - an error in the manifest, a failed package installation, or the tool did not start within **30** s. The cause is in the log.
- **`program(s) ... not found in the image`** - the tool needs a system program that is not installed. Add a script that installs it to `scripts/` and run `docker compose up -d --build`, see [Image setup scripts](docs/MCPy_architecture.md#10-image-setup-scripts).
- **The server answers only after a long while** - it waits until every tool has started or failed. Look in the log for a tool that was `not ready within 30 s` or whose packages install slowly.
- **A library fails with `PermissionError` or cannot find a system library** - see [What does not work in a tool](docs/MCPy_architecture.md#what-does-not-work-in-a-tool).
- **An empty `tools/` owned by `root`** - the container started before `tools/` existed, so `Docker` created it on its own. Change the owner (`sudo chown $USER: tools`) or delete the folder and redo [Quick start](#quick-start), step **5**.
- **A tool crashes because it runs out of resources** - there are limits per tool (*`limits` in its `manifest.json`*) and for the whole container (*`4g` of memory and `2048` processes and threads in `compose.yaml`*). The values are arbitrary, raise the one you hit (*container limits in `compose.override.yaml`*). The client only gets `Error calling tool`, so look for these in the log:
    - `MemoryError` - `memory_mb` of the tool. It cannot go above `mem_limit` of the container.
    - `can't start new thread` - `max_threads` or `memory_mb` of the tool (*every thread reserves 8 MB*), or `pids_limit` of the container.
    - `wrote more than 50 KB to the log within 60 s` - the tool logs too much (*every line counts as at least 200 bytes, and a tool is killed for it*). Make it log less, the line logged just before this message shows what it was writing. This limit cannot be changed without rebuilding the image.
    - `was killed by signal 9` without one of the messages above and without `at the request of the proxy` just before it - the container ran out of memory, raise `mem_limit` and `memswap_limit`.
- **The server refuses to start because of the port** - the tool's `port` equals `MCP_PORT`, or two tools declare the same port.

## Repository structure ##

- `src/` - the server code: `MCPy_runner.py` (*the startup process*), `MCPy_proxy.py` (*the `MCP` server for clients*), `MCPy_tool.py` (*the tool wrapper*), `helpers/`.
- `tools_example/` - example tools to copy into `tools/`.
- `skills/` - skills for models: writing tools (`mcpy-tool-writing`, with `scripts/tool_checker.py` that checks a tool folder the way the server does) and helping with the server (`mcpy-user-guide`).
- `tools/` - your tools, outside the repository (*`.gitignore`*), mounted into the container read-only.
- `config/.env.example` - the configuration template.
- `compose.yaml`, `compose.override.example.yaml`, `Dockerfile` - the `Docker` setup.
- `docs/` - the architecture documentation.

## License ##

`MCPy` is released under the [MIT License](LICENSE).
