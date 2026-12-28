---
name: mcpy-user-guide
description: Helps the user run and configure the MCPy server - setup, config/.env, ports, compose.override.yaml, adding MCPy to the user's own compose project, adding tools, connecting clients, reading logs and troubleshooting. Use whenever the user asks how to install, configure, run or fix their MCPy server.
---

# MCPy user guide

MCPy is an MCP server in Docker. Every tool is a folder in `tools/`, and every tool runs as its own sandboxed process. You help the user install, configure, connect and fix the server. This file holds only the basics. For everything else, open the linked section.

To write or fix the code of a tool, use the `mcpy-tool-writing` skill. If it is missing, tell the user to give it to you.

## Sources (MCPy v1.1.0)

- [README](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md) - install, configuration, ports, clients, troubleshooting. Read the section you need first.
- [Architecture docs](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md) - how the server works, every limit and error in detail. The file is huge. Never read it whole. Open only the section a link below points to.

If the user has the repository locally, read the same files there instead.

## Check for a new version

Do this once per conversation, before you help with an error or an update:

1. Read the installed version: the `**Version:**` line at the top of `README.md` in the user's MCPy folder. If you cannot read the file, ask the user for that line.
2. Read the newest version: the same line in <https://raw.githubusercontent.com/Mateusz-Chwistek/MCPy/main/README.md>. If you cannot open it, tell the user that you could not check, and continue.
3. Compare them number by number from the left: `1.10.0` is newer than `1.9.0`.
4. If the newest version is higher, tell the user both versions and point to [Updating the server](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#updating-the-server). Never update without the user's consent.
5. If the installed version is not `1.1.0`, tell the user that this skill is for another version and that they should copy the skill again from the `skills/` folder of their MCPy.

## Rules

- Never guess the cause of an error. Ask the user for the exact log lines first, see the log commands under Commands.
- Ask what you do not know: host OS (Linux, or Windows with Docker Desktop), where the client runs (same host, another container, another computer), and what the user changed.
- Change only `config/.env`, `compose.override.yaml`, `tools/` and `scripts/`. Never edit `src/`, `compose.yaml`, `Dockerfile` or the `*.example*` files: they belong to MCPy and an update changes them. The only exception is a value in `src/helpers/constants.py` that the user clearly told you to change.
- Never ask for a token. Never show a token in your answer. If the user pastes one, tell them to generate a new one.
- Never suggest `docker compose down -v`. It deletes the `mcpy-store` volume with the data of every tool. The only exception is restoring a backup, see [Backup and restore](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#backup-and-restore). Before that, make sure the backup file exists and warn the user that all current data will be replaced.
- Never suggest `privileged: true`, `seccomp=unconfined`, `network_mode: host` or removing `cap_drop`. They break the isolation, and with the first two the server refuses to start.
- If you can run commands on the user's machine, ask before every command that changes something (`down`, `up`, `--build`, editing files).

## Basics

Files the user edits:

- `config/.env` - server settings, copied from `config/.env.example`. Without it the server does not start.
- `compose.override.yaml` - ports, time zone (`TZ`), container limits, copied from `compose.override.example.yaml`. Docker Compose merges it into `compose.yaml` on its own.
- `tools/` - one folder per tool. Created by the user, not in the repository.
- `scripts/` - optional `*.sh` files run as `root` during the image build. See [Image setup scripts](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#10-image-setup-scripts).

Without `compose.override.yaml`, or for every setting it does not set, the values of `compose.yaml` apply:

- `ports` - only `127.0.0.1:8000:8000`, the server on the host only. No tool panel is published.
- `TZ` - not set, so log timestamps are in UTC.
- `mem_limit` and `memswap_limit` - `4g`, no swap.
- `pids_limit` - `2048` processes and threads together.
- `restart` - `unless-stopped`.
- Docker console log - `10m` per file, `10` files.

Settings in `config/.env`. Full list: [Configuration](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#configuration).

- `MCP_AUTH_TOKEN` - must be declared. A token of at least 32 characters, several tokens comma-separated (every token is one client). Declared empty turns authentication off.
- `MCP_ALLOWED_HOSTS` - names or addresses clients connect by, besides `localhost`, `127.0.0.1`, `::1`. Comma-separated, only the name, no scheme, no port.
- `MCP_PORT` - port inside the container, default `8000`. Must match the container port in `compose.override.yaml`.
- `MCP_HOST` - the address the server listens on inside the container, default `0.0.0.0`. Leave `0.0.0.0` unless there is a special reason. With `127.0.0.1` neither the host nor other containers can connect.
- `MCP_VERBOSE_LEVEL` - console log level: `NONE`, `LOW`, `MID`, `HIGH`.
- `MCP_RELOAD_PACKAGES` - `true` reinstalls all tool packages on every start. Tell the user to set it back to `false` afterwards.

Commands:

- After a change in `config/.env`, `compose.override.yaml` or `tools/`: `docker compose down`, then `docker compose up -d`. Never `docker compose restart`: it keeps the old environment.
- After a change in `scripts/`, or after an update of MCPy (`git pull`): `docker compose up -d --build`.
- Live log: `docker compose logs -f mcpy`. It shows only the records at `MCP_VERBOSE_LEVEL` or above, so with `LOW` or `MID` it can miss the line you need. For full messages, read the log file, or set `MCP_VERBOSE_LEVEL=HIGH` and restart.
- Log file: `/app_store/logs/log-<date>.log` on the `mcpy-store` volume, always at `HIGH`. List the files with `docker compose exec mcpy ls /app_store/logs`, then read one with `docker compose exec mcpy tail -n 200 /app_store/logs/<file>`.

MCPy in the user's own compose project (e.g. next to `llama.cpp`): never copy the `mcpy` service into their file. Add MCPy with `include`, listing both MCPy files by absolute paths, and keep every change in MCPy's `compose.override.yaml`:

```yaml
include:
    - path:
        - /path/to/MCPy/compose.yaml
        - /path/to/MCPy/compose.override.yaml
```

On Windows the paths look like `D:\Docker\MCPy\compose.yaml`.

If MCPy already ran on its own, its volume was `mcpy_mcpy-store`, and in the user's project it gets a new, empty one. To keep the tool data, add a top-level `volumes:` with `mcpy-store:` and `name: mcpy_mcpy-store` to MCPy's `compose.override.yaml`.

Requirements: Docker with Compose v2, host kernel 6.7 or newer with Landlock enabled, x86_64. On Windows the kernel of WSL2 counts. See [Requirements](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#requirements).

Connecting: `http://localhost:8000/mcp`, transport Streamable HTTP, header `Authorization: Bearer <token>`. See [Connecting a client](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#connecting-a-client).

Ports are published only on `127.0.0.1`. The server speaks plain HTTP. Before you help expose it to the network, tell the user to put it behind a reverse proxy with HTTPS. See [Access from the network](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#access-from-the-network).

Tool panels (`runService`) have no authentication from MCPy, and other containers on the same Docker network can reach them. See [MCPy Service](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#mcpy-service).

## Where to look

Setup and configuration:

- First install - [Quick start](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#quick-start)
- Change or add a port, publish a tool panel - [Changing the port](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#changing-the-port)
- Client in another container (e.g. llama.cpp) - [Client in another container](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#client-in-another-container-eg-llamacpp)
- Add a tool written by someone else, what to check first - [Adding tools](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#adding-tools)
- Remove a tool together with its data - [Removing a tool](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#removing-a-tool)
- Back up or restore the data of tools - [Backup and restore](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#backup-and-restore)
- Update MCPy to a new version - [Updating the server](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#updating-the-server)
- Add a tool, tool folder and manifest - [Adding tools](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#adding-tools)
- Settings and secrets of a tool (its own `.env`) - [Settings and secrets of a tool](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#settings-and-secrets-of-a-tool)
- Where a tool keeps its data - [Where a tool keeps its files](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#where-a-tool-keeps-its-files)
- Limits of a tool (`limits` in the manifest) - [Resource limits](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#resource-limits)
- Limits of the whole container - [Limits of the whole container](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#limits-of-the-whole-container)
- Tool packages and `requirements.txt` - [Tool dependencies](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#7-tool-dependencies)
- Log format and log limits - [Logging](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#8-logging)
- Disk usage of tools - [Disk space is not limited](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#disk-space-is-not-limited)

Troubleshooting. Start with the [Troubleshooting](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#troubleshooting) section of the README, then open the link of the matching symptom:

- Container does not start, log mentions `MCP_AUTH_TOKEN` - `config/.env` or the variable is missing. [Client and proxy](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#client-and-proxy)
- `401 Unauthorized` - token missing or wrong. [Client and proxy](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#client-and-proxy)
- `421 Misdirected Request` - the name or address the client uses is not in `MCP_ALLOWED_HOSTS`, also the IP of the host. [Checks on the Host and Origin headers](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#checks-on-the-host-and-origin-headers)
- `403 Forbidden Origin` - a web page in a browser connects directly. Use the proxy of the client. [Checks on the Host and Origin headers](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#checks-on-the-host-and-origin-headers)
- `Connection refused` or no answer on the host port - the container port in `compose.override.yaml` does not match `MCP_PORT`. [Changing the port](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#changing-the-port)
- `Connection refused` from another container - wrong port (`MCP_PORT` counts, not the host port) or no shared Docker network. [Client in another container](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#client-in-another-container-eg-llamacpp)
- `Landlock is not available` or `cannot restrict TCP ports` - host kernel too old or Landlock off. [Host requirements](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#host-requirements)
- `Landlock ABI ... cannot scope abstract unix sockets` - only a warning, kernel older than 6.12. [No abstract unix sockets between tools](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#no-abstract-unix-sockets-between-tools)
- `The container runs without a seccomp profile` - `seccomp=unconfined` or `privileged: true` is set. [Host requirements](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#host-requirements)
- `The code of the server can be changed by users other than root` - code mounted from the host or wrong modes. [Tools cannot change the server](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#tools-cannot-change-the-server)
- `ip6tables` or `iptables` errors at start - [No connections to the container itself](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#no-connections-to-the-container-itself)
- Server refuses to start because of a port - a tool `port` equals `MCP_PORT`, or two tools share one. [Only its own port](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#only-its-own-port)
- Empty `tools/` owned by `root` - Docker created it. [Quick start](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#quick-start), step 5
- Tool missing from the list - bad folder name, bad manifest, failed install or no start within 30 s, the log says which. [Names](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#names), [Start, calls and timeouts](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#start-calls-and-timeouts)
- `program(s) ... not found in the image` - the tool declares a system program that is not installed. Put a script that installs it in `scripts/` next to the `Dockerfile`, then `docker compose up -d --build`. [Image setup scripts](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#10-image-setup-scripts)
- Server answers only after a long time - it waits for every tool to start or fail. [Start, calls and timeouts](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#start-calls-and-timeouts)
- Package install fails, conflicting version - [Packages shared with the server](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#packages-shared-with-the-server)
- Removed package still installed, broken packages - [Reinstalling all packages](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#reinstalling-all-packages)
- `Code of tool '<name>' changed since the last start` - only a warning. [Changed code](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#changed-code)
- Registry error at start - [A lost or broken registry](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#a-lost-or-broken-registry)
- Client gets only `Error calling tool '<name>'` - the message is hidden, the traceback is in the log. [Errors the client gets](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#errors-the-client-gets)
- `Tool '<name>' is busy`, calls wait for each other - [One call at a time](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#one-call-at-a-time)
- `The response of tool '<name>' is larger than 10 MB` - [Size of a response](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#size-of-a-response)
- Call times out, tool restarts - [Start, calls and timeouts](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#start-calls-and-timeouts)
- A call ran twice - [When a tool crashes](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#when-a-tool-crashes)
- Tool permanently unavailable until restart - it crashed too often. [Restart limit](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#restart-limit), [A tool that was given up](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#a-tool-that-was-given-up)
- `Server disconnected without sending a response` - the proxy restarted. [Restarting the proxy](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#restarting-the-proxy)
- `MemoryError`, `can't start new thread` - [Resource limits](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#resource-limits)
- `was killed by signal 9` without another reason - container out of memory. [Limits of the whole container](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#limits-of-the-whole-container)
- `wrote more than 50 KB to the log within 60 s` - the tool logs too much. [What stops a tool from abusing the log](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#what-stops-a-tool-from-abusing-the-log)
- `PermissionError` in a tool, missing system library - [What does not work in a tool](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#what-does-not-work-in-a-tool)
- `No space left on device` - [Disk space is not limited](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#disk-space-is-not-limited)
- Tool panel not reachable - `port` missing in the manifest or not published in `compose.override.yaml`. [Changing the port](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/README.md#changing-the-port), [Only its own port](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#only-its-own-port)
- Change in `config/.env` has no effect - `docker compose restart` was used. Use `down` and `up -d`.

If no symptom matches, search the architecture docs for the exact error text and open only the section that holds it.
