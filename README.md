# MCPy #
**Version:** `0.1.0-alpha` \
**License:** `MIT`

**Plug-and-play** `MCP` server running in `Docker`. You add your own tools in `Python` by **dropping a folder into `tools/`** - no writing a server, no rebuilding the image.

Each tool runs as a **separate process, under its own user**, with its own packages, data, and resource limits. The architecture and isolation details are described in [docs/MCPy_architecture.md](docs/MCPy_architecture.md).

## Table of contents ##

1. [Features](#features)
2. [Requirements](#requirements)
3. [Quick start](#quick-start)
4. [Configuration](#configuration)
5. [Connecting a client](#connecting-a-client)
6. [Changing the port](#changing-the-port)
7. [Adding tools](#adding-tools)
8. [Daily operations](#daily-operations)
9. [Troubleshooting](#troubleshooting)
10. [Repository structure](#repository-structure)
11. [License](#license)

## Features ##

- **Tool = folder** - a `manifest.json` with the description and parameter schema, and a `tool.py` with a `runTool` function. `MCPy` creates the `FastMCP` server around it.
- **Own dependencies** - an optional `requirements.txt` installed separately for each tool, so tools do not conflict with each other over package versions.
- **Optional `HTTP` panel** - a `runService` function in `tool.py` launches, for example, a web panel in a thread of the tool's process.
- **Timeouts and restarts** - a hung tool is killed after its `timeout`, and a tool that crashed is restarted (**max. 3** consecutive restarts).
- **Isolation** - a separate user, `seccomp` (no new processes), `Landlock` (only its own `TCP` port), `iptables` (no connections to the container itself), and hard limits on memory, CPU, files, and threads.
- **Authentication** - a `Bearer` token, plus `Host` and `Origin` header checks against `DNS rebinding`.
- **Single log** - the output of all processes goes to a single file, with the tool name added by the server.

## Requirements ##

- `Docker` with `Docker Compose` v2.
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

> ⚠️ **WARNING** The container uses **the host kernel**. On an older kernel or without `Landlock`, **neither the proxy nor any tool will start**, and the log will show `Landlock is not available`.

> ℹ️ **INFO** The container receives the `NET_ADMIN` capability (*already set in `compose.yaml`*), needed for the `iptables` rules.

## Quick start ##

The commands work the same in a `Linux` shell and in `PowerShell` on `Windows`, except where a separate `Windows` version is given.

1. **Clone the repository** and enter it:

    ```bash
    git clone https://github.com/Mateusz-Chwistek/MCPy.git
    cd MCPy
    ```

2. **Copy the example configuration file.**:

    ```bash
    cp config/.env.example config/.env
    ```

    > ⚠️ **WARNING** **Without `config/.env` the server will not start.** `compose.yaml` does not require the file, but without it the `MCP_AUTH_TOKEN` variable **is not declared**, and the `runner` then exits deliberately.

3. **Generate a token** and **write it into `config/.env`** as `MCP_AUTH_TOKEN=<token>` (**min. 32** characters):
    > ℹ️ **INFO** The token is optional but recommended for security. The `MCP_AUTH_TOKEN=` variable must be defined in `.env` file.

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

    > ⚠️ **WARNING** In a mapping `127.0.0.1:<host port>:<container port>`, the **container port of the server must match `MCP_PORT`** in `config/.env` (*default `8000`*), otherwise nothing answers on the published port. For a tool panel it must match the `port` in the tool's `manifest.json`.

    > ⚠️ **WARNING** The example is not neutral: **edit it before the start**. As copied, it sets the time zone `Europe/Warsaw` and publishes the server on port `8015` and the `greeting` panel on port `8081`. See [Changing the port](#changing-the-port).

7. **Build the image and start the container:**

    ```bash
    docker compose up -d --build
    ```

8. **Check the startup log:**

    ```bash
    docker compose logs -f mcpy
    ```

The `MCP` server is now available at `http://localhost:8000/mcp`. Tool panels are **not published by default**, see [Changing the port](#changing-the-port).

> ℹ️ **INFO** `compose.yaml` publishes the ports **only on `127.0.0.1`**, so the server is unreachable from other computers. To change that, see [Changing the port](#changing-the-port).

## Configuration ##

All server settings live in `config/.env`. Missing or empty values take defaults from `src/helpers/settings_helpers.py`, with the exception of `MCP_AUTH_TOKEN`.

- `MCP_AUTH_TOKEN` - the token every client sends as `Authorization: Bearer <token>`, **min. 32** characters. **Required**: if undeclared, the server stops. Declared empty (`MCP_AUTH_TOKEN=`) disables authentication, with a warning in the log.
- `MCP_ALLOWED_HOSTS` - the names or addresses clients connect to the server by, comma-separated, in addition to `localhost`, `127.0.0.1`, and `::1`. Patterns like *\*.example.com* work, and a bare `*` is rejected. Any other `Host` header gets a `421` return code.
- `MCP_PORT` - the proxy port **inside the container**, default `8000`.
- `MCP_HOST` - the listen address inside the container, default `0.0.0.0`. **Normally leave it as is**: with `127.0.0.1` the server is reachable only from inside the container, so neither the host nor other containers can connect. To limit who can reach the server, change the published address in [`compose.override.yaml`](#changing-the-port) instead.
- `MCP_VERBOSE_LEVEL` - console log verbosity: `NONE`, `LOW`, `MID`, or `HIGH`. The log file is always at `HIGH`.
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

To expose the server on the network, replace `127.0.0.1` with the host's address or remove it entirely (*listen on all interfaces*) and set `MCP_ALLOWED_HOSTS`.

## Adding tools ##

Each tool is one folder in `tools/`. **The folder name is the tool name.** The simplest tool looks like this:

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
- `runService` in `tool.py` - an `HTTP` panel launched in the tool's thread. It requires a `port` key in the manifest (**min. port `1024`**) and that port published in `compose.override`.
- `limits` in the manifest - `memory_mb`, `cpus`, `max_file_mb`, `max_threads`, `max_open_files`.
- subfolders with helper modules, imported relatively (`from .helpers import ...`).

> ⚠️ **WARNING** A tool **cannot spawn processes** (`subprocess` and `os.system` end in `PermissionError`) and **cannot connect to other services in the container**. It saves files with **relative paths** (`./data.db`) - its working directory is its data folder on the volume, not the tool's folder.

Ready examples are in `tools_example/sleep` (*the simplest tool*) and `tools_example/greeting` (*web panel, dependencies, limits*). The full description of the manifest, the limits, and the tool lifecycle is in [docs/MCPy_architecture.md](docs/MCPy_architecture.md).

## Daily operations ##

- **Adding or modifying a tool** - `tools/` is mounted into the container, so **no image rebuild is needed**. Just restart the container:

```bash
    docker compose down
    docker compose up -d
```

- **Changing the server code** (`src/`, `requirements.txt`, `Dockerfile`) - requires an image rebuild:
    
```bash
    docker compose up -d --build
```

- **Live log** - `docker compose logs -f mcpy`. The log file is in `/app_store/logs` on the `mcpy-store` volume.
- **Stopping** - `docker compose down`. The tools' data, their packages, and the log remain on the `mcpy-store` volume.

> ⚠️ **WARNING** `docker compose down -v` **deletes the `mcpy-store` volume** along with all the tools' data.

> ⚠️ **WARNING** There is **no disk space limit** for a tool, so a single tool can fill the volume and, with it, the host's disk. When you run tools you do not fully trust, keep the volume on a **separate filesystem of a fixed size**.

## Troubleshooting ##

- **The container does not start, the log mentions `MCP_AUTH_TOKEN`** - `config/.env` or the variable in it is missing. See [Quick start](#quick-start), step **2**.
- **`421 Misdirected Request`** - the client connects by a name that is not in `MCP_ALLOWED_HOSTS` (*e.g. `mcpy` from another container*).
- **`403 Forbidden Origin`** - a web page in a browser connects to the server directly from a different address or port than the server's. Connect through the client's proxy instead (*e.g. "Use llama-server proxy"*). Clients outside the browser are not affected.
- **`401 Unauthorized`** - the token in the `Authorization` header is missing or wrong.
- **`Connection refused` from another container** - wrong port (*`MCP_PORT` counts, not the host port*) or the client container does not share a `Docker` network with `MCPy`.
- **`Landlock is not available`** - the host kernel is too old or `Landlock` is disabled. See [Requirements](#requirements).
- **The tool is not in the list** - an error in the manifest, a failed package installation, or the tool did not start within **60** s. The cause is in the log.
- **An empty `tools/` owned by `root`** - the container started before `tools/` existed, so `Docker` created it on its own. Change the owner (`sudo chown $USER: tools`) or delete the folder and redo [Quick start](#quick-start), step **5**.
- **The server refuses to start because of the port** - the tool's `port` equals `MCP_PORT`, or two tools declare the same port.

## Repository structure ##

- `src/` - the server code: `MCPy_runner.py` (*the startup process*), `MCPy_proxy.py` (*the `MCP` server for clients*), `MCPy_tool.py` (*the tool wrapper*), `helpers/`.
- `tools_example/` - example tools to copy into `tools/`.
- `tools/` - your tools, outside the repository (*`.gitignore`*), mounted into the container read-only.
- `config/.env.example` - the configuration template.
- `compose.yaml`, `compose.override.example.yaml`, `Dockerfile` - the `Docker` setup.
- `docs/` - the architecture documentation.