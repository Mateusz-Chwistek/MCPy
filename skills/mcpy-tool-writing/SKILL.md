---
name: mcpy-tool-writing
description: How to write a tool for the MCPy server - folder layout, manifest.json, runTool, optional runService and requirements.txt, and checking the tool with tool_checker before handing it to the user. Use whenever the user asks to write, change or fix an MCPy tool.
---

# Writing MCPy tools

MCPy already does MCP, HTTP, auth and isolation. You write only the tool: a manifest and plain Python functions. Never write MCP or server code. Never edit MCPy files.

Design every tool for a local network, unless the user says otherwise. Other people and devices on that network can reach the tool, not only the user. The tool must defend itself against them.

## Examples and docs (MCPy v1.1.0)

Read exactly one example before you write a tool. Never read both:

- [sleep](https://github.com/Mateusz-Chwistek/MCPy/tree/v1.1.0/tools_example/sleep) - shows the minimum: manifest with description and parameters, `runTool`, argument validation with `Annotated`. Read it when the tool needs nothing that `greeting` shows.
- [greeting](https://github.com/Mateusz-Chwistek/MCPy/tree/v1.1.0/tools_example/greeting) - shows: full manifest (`timeout`, `resend`, `port`, `limits`), `runService` with a web panel, `requirements.txt`, settings from `.env`, data kept across restarts, a helper folder, `ToolError`. Read it when the tool needs any of these.

Both examples only show how a tool is built. They are not secured and not production-ready. Never copy them as they are into a real tool:

- `greeting` runs Flask with its development server. Never do that: build a panel with `starlette` and serve it with `uvicorn`, with `log_level="warning"` and `access_log=False`. Both come with the server. For HTML templates add `jinja2` to `requirements.txt`.
- `greeting` has no authentication, see `runService` below.

[Architecture docs](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md) are long. Never read them whole. Open only the section you need:

- [Tool layout](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#3-tool-layout)
- [Where a tool keeps its files](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#where-a-tool-keeps-its-files)
- [Settings and secrets](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#settings-and-secrets-of-a-tool)
- [Service](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#mcpy-service)
- [How arguments are checked](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#how-arguments-are-checked)
- [Errors the client gets](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#errors-the-client-gets)
- [Logging](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#8-logging)
- [What does not work in a tool](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#what-does-not-work-in-a-tool)
- [Image setup scripts](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#10-image-setup-scripts)

## Folder

```text
<tool_name>/
    manifest.json       required
    tool.py             required
    requirements.txt    optional
    .env.example        optional
    helpers/            optional, any name, with __init__.py
```

- The folder name is the tool name. Use only `A-Z a-z 0-9 _ - .`, at most 128 characters.
- Never name it `runner` or `proxy`. Never start it with `.` or `__`.
- Never use symbolic links.
- Hidden folders (`.venv`, `.git`) and `__pycache__` are not copied to the server. Never put files the tool needs there.
- Import your own modules only relatively: `from .helpers import storage`. `from helpers import storage` fails.

## manifest.json

Use only these keys. Any other key breaks the tool. An optional key that is left out, or set to `null`, takes its default.

- `description` - required, string. Tell the model what the tool does and when to use it.
- `parameters` - required, JSON Schema with `"type": "object"`. Give every property a `description`. List every argument without a default in `required`. Set `"additionalProperties": false`.
- `timeout` - integer seconds, greater than 0. Default: no timeout. Always set it. A call that runs longer kills and restarts the tool.
- `resend` - boolean, default `true`. When the tool restarts during a call, the server runs that call once more. Ask yourself: if the same call runs twice, does something happen twice (two messages sent, two payments, two records added)? If yes, set `false`. If the call only reads data, or sets something to a fixed value, leave the default.
- `port` - integer 1024-65535. Default: no port, the tool cannot listen at all. The only TCP port the tool may listen on. Required for a web panel. If the user has not told you the port of MCPy (`MCP_PORT`) and the ports of their other tools, ask before you pick one. Never use any of them. On a port conflict (the same port as MCPy or as another tool) the server does not start.
- `limits` - object of integers. A limit left out takes its default:
    - `memory_mb` - reserved memory in MB. Reserve more than the RAM the tool really uses. Every thread takes 8 MB of it. The tool and every program it starts get this limit separately. 256-1048576, default 2048.
    - `cpus` - CPUs the tool gets, counted like `nproc` counts them. 1-1024, default 1.
    - `max_file_mb` - largest file the tool may write, in MB. 1-1048576, default 1024.
    - `max_threads` - how many threads and processes the tool and its programs may have together. 8-65536, default 128.
    - `max_open_files` - files and sockets open at once. 64-1048576, default 1024.
- `programs` - array of program names, e.g. `["ffmpeg", "ffprobe"]`. Default: none, the tool cannot start any program. See System programs below.

The file must be UTF-8, at most 256 KiB, at most 100 levels deep.

## tool.py

- You must define `runTool` at module level. What it returns is the answer the model gets.
- The parameter names of `runTool` must match the manifest `properties` exactly. Never use `*args` or `**kwargs`.
- Constraints in the manifest (`minimum`, `maximum`, `enum`, `pattern`) are only hints. Nothing enforces them. You must validate every argument in `runTool`, either in the signature or in code:

    ```python
    from typing import Annotated, Literal

    from pydantic import Field


    def runTool(seconds: Annotated[float, Field(ge=0, le=60)], unit: Literal["s", "ms"]) -> str:
        ...
    ```

- To tell the model what went wrong, raise `fastmcp.exceptions.ToolError("message")`. Any other exception reaches the model without its message.
- Log with `logging` or `print`. MCPy captures `logging`, stdout and stderr into one common log, with the tool name added. Never log secrets. Log little: more than 50 KB within 60 s kills the tool. Never log once per request or call: a flood of requests from a user or an attacker then fills the log and kills the tool. Many libraries log every bad request: set their logging to warnings or errors only.
- Importing `tool.py` must finish within 30 s. Never do slow work at module level.

`runService` is optional. For background work, start a `threading.Thread` instead. Use `runService` only for a web panel or another server that listens on `port`:

- It starts once, in a thread next to `runTool`, and shares memory with it.
- It must never return. When it returns or raises, the whole tool restarts.
- A web panel must listen on `0.0.0.0` and on the `port` from the manifest. Without `port` it cannot listen at all.
- MCPy adds no authentication to what `runService` serves. Add your own if it shows or changes anything private.

## Runtime rules

- The tool runs on Linux x86_64 in a Docker container, also when the user has Windows or macOS. Write code and pick packages for Linux.
- Python is 3.14.
- The working directory is the tool's private data folder. It survives restarts. Save data with relative paths (e.g. `./data.db`).
- Never write to the tool folder or `/tmp`. Use `tempfile` for temporary files.
- Open files shipped with the tool through `pathlib.Path(__file__).parent / "<file>"`, never by a bare relative path.
- Put settings and secrets in `.env` next to `tool.py` and load them with `dotenv.load_dotenv(pathlib.Path(__file__).parent / ".env")`. No other environment variable reaches the tool.
- Ship `.env.example` with every setting and no real secret. Never read or print the user's `.env`.
- The time zone is UTC. Use `zoneinfo` for local time.
- Use `subprocess` only for programs listed in `programs` of the manifest, see System programs below. Every other program ends in `PermissionError`.
- Never use `os.system`, `shell=True`, `os.fork` or `multiprocessing` (also `multiprocessing.pool.ThreadPool`). Use `threading` or `concurrent.futures.ThreadPoolExecutor`.
- Never connect to `localhost` or the container's own addresses, not even to the tool's own panel.
- Use `os.process_cpu_count()`, never `os.cpu_count()`.
- Keep a result under 10 MB.
- Return all data as the normal return value (`str`, `dict`, `list`). The server removes `structured_content`, so data put only there never reaches the model.
- Do not return an empty list or `None`, the model would get no answer at all. Return a text such as `No results`.

## Packages

- Put every Python package the tool needs in `requirements.txt`, pinned with `==`. Never install Python libraries with a script.
- These come with the server. Never list them, write code for these versions: `fastmcp==4.2.11`, `mcp==2.4.1`, `pydantic==2.14.4`, `uvicorn==0.58.0`, `jsonschema==4.26.0`, `loguru==0.8.0`, `httpx2==2.18.2`, `python-dotenv==1.2.4`, `starlette==1.11.2`, `cryptography==51.0.1`, and their dependencies.
- A package that needs another version of them fails to install, and the tool is skipped.

## System programs

A system program is anything that is not a Python package, e.g. `ffmpeg`. A system library, e.g. `libmagic1`, counts too.

Choose in this order:

1. Use a Python package with a good reputation: widely used, maintained, with recent releases. Put it in `requirements.txt`. Always prefer it over a system program.
2. Use a system program only when no such package does the job, or when the package itself needs the program. Install it with a script, as described below.

Never put a Python library in the script. Never put a system program in `requirements.txt`. Never install anything from the code of the tool: it has no root. Never give up on a task because a program is missing: write the script.

Declare the programs in the manifest:

- List every program the tool starts in `programs`. Write only names, no paths and no arguments.
- List also the programs a package starts for you. Example: the package `yt-dlp` goes to `requirements.txt`, and `ffmpeg`, `ffprobe` and `deno`, which it starts, go to `programs`.
- Do not list system libraries. They need only the script.
- Never list shells or programs that change users, rights, mounts, namespaces or the network, e.g. `bash`, `sudo`, `chmod`, `mount`. The server refuses them. Read the rules in [Programs a tool may start](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/docs/MCPy_architecture.md#programs-a-tool-may-start). Find the full list under `TOOLS_DENIED_PROGRAMS` in [constants.py](https://github.com/Mateusz-Chwistek/MCPy/blob/v1.1.0/src/helpers/constants.py).
- Never list a program that is a script (its file starts with `#!`). List its interpreter, e.g. `perl`, and pass the path of the script to it.

Write the install script:

- Name it `install_<tool_name>.sh`. Put it next to the tool folder, never inside it.
- Write it for bash on Debian. It runs as root while the image is built. Do not use `sudo`.
- Make every command non-interactive. Nobody can type an answer during the build, so a command that waits for input breaks it. Use `-y` and `DEBIAN_FRONTEND=noninteractive`.
- Install with `apt-get` when Debian has the program:

    ```bash
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y --no-install-recommends ffmpeg
    rm -rf /var/lib/apt/lists/*
    ```

- When Debian does not have the program, download it to `/usr/local/bin`. Never install it under `/root`: the tool cannot reach it there.
- When a program is published on PyPI, e.g. `deno`, install it in the script with `uv pip install --system --no-cache <package>==<version>`. Do this only for programs, never for libraries.

Start the program from the tool:

- Pass a list of arguments: `subprocess.run(["ffmpeg", "-nostdin", "-i", path, "out.mp3"], capture_output=True, timeout=60, check=True)`.
- Make the program non-interactive too, e.g. `-nostdin` for `ffmpeg`. A tool has no keyboard input.
- Always set `timeout`. Make it shorter than `timeout` in the manifest.
- Always capture the output. Output that is not captured fills the log.
- Check every argument that comes from the model. Refuse a value that starts with `-`, otherwise the program reads it as an option.

## Security

Treat every input as hostile: tool arguments, panel requests, files, network data.

- Limit the size of every input.
- Set a timeout on every connection, incoming and outgoing.
- Serve every panel over HTTPS. Use the certificate the user gives you, put in the tool folder and opened through `__file__`. Without one, generate a self-signed certificate with `cryptography` (it comes with the server) on the first start, save it in the data folder and reuse it.
- Escape everything you put into HTML.
- Protect every form against CSRF: check the `Origin` header of every POST.
- Compare tokens and passwords with `hmac.compare_digest`.
- Limit login attempts.
- Build SQL only with parameters, never with string formatting.
- Keep secrets out of code, logs, answers and `.env.example`.

## Checklist

Answer every question before you run the checker. Every answer should be yes. For every no: fix the tool, or, if the no is intended, tell the user why. Skip questions about the panel when the tool has no `runService`.

1. Does `runTool` validate every argument?
2. Is `timeout` set?
3. Is `resend` right: `false` if a repeated call does something twice?
4. Does the tool keep working when someone floods it with calls or requests?
5. During such a flood, does the tool stay under the log limit of 50 KB within 60 s?
6. Does an open, idle connection time out?
7. Is every input size limited?
8. If the panel shows or changes anything private: does it refuse every request without a valid token or password?
9. Does the panel reject a POST sent from another website?
10. Does the panel serve only HTTPS?
11. Can `runTool` and `runService` change the same data at the same time safely?
12. Is data saved with relative paths, so it survives a restart?
13. Are the `limits` in the manifest high enough for the tool, also under load?
14. Does the tool avoid everything listed in Runtime rules (`shell=True`, `/tmp`, `localhost`)?
15. Is every program the tool or its libraries start listed in `programs`, and installed by a script you give the user?

## Check the tool

You must check every tool you write or change, with `scripts/tool_checker.py` of this skill:

1. On the first run, read `scripts/README.md` and set the checker up. Never read `scripts/tool_checker.py`, only run it. If something is missing (e.g. `uv`), ask the user to install it. Never change the tool so that the checker can run without it.
2. Run it with the path of the tool folder.
3. Fix every item under CRITICAL. Run it again. Repeat until CRITICAL is empty.
4. For every WARNING: fix it, or tell the user why it is intended.
5. If a warning starts with `NOT CHECKED`, tell the user the tool is not fully verified.

Never hand over a tool with CRITICAL items.

## Hand over

Never install the tool yourself. Tell the user to:

1. Copy the folder `<tool_name>` into the `tools/` folder of MCPy.
2. If there is `.env.example`: copy it to `.env` in the same folder and fill it in.
3. If there is `port`: add `"127.0.0.1:<port>:<port>"` under `ports` in `compose.override.yaml` (copy it from `compose.override.example.yaml` if missing) and keep the line of the server port.
4. If you wrote `install_<tool_name>.sh`: read it, then copy it into the `scripts/` folder next to the `Dockerfile` of MCPy. Create the folder if it does not exist.
5. Restart MCPy: `docker compose down`, then `docker compose up -d`. With a new or changed script: `docker compose up -d --build`, a restart alone does not run it.
6. Check the log for errors: `docker compose logs -f mcpy`.
7. If there is a panel: open `https://127.0.0.1:<port>/`. With a self-signed certificate the browser shows a security warning, accept it to continue.
