import argparse
import ast
import dataclasses
import difflib
import importlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import shutil
import site
import stat
import subprocess
import sys
import tempfile
import traceback
import types
import typing

import jsonschema
import jsonschema.exceptions
import jsonschema.validators

#################### Server ####################

# Copies of src/helpers/constants.py of MCPy, under the same names. The checker is
# handed out without the server code, so change them here when the server changes

# Name of the manifest file inside every tool folder
TOOLS_MANIFEST_FILE: str = "manifest.json"

# Bytes, largest manifest the server reads
TOOLS_MAX_MANIFEST_SIZE: int = 256 * 1024

# Deepest nesting of a manifest
TOOLS_MAX_MANIFEST_DEPTH: int = 100

# Optional file with the packages of a tool, in pip format
TOOLS_REQUIREMENTS_FILE: str = "requirements.txt"

# Module inside a tool folder with the entry points of the tool
TOOLS_TOOL_FILE: str = "tool.py"

# Function of the tool module served as the MCP tool
TOOLS_TOOL_ENTRYPOINT: str = "runTool"

# Optional function of the tool module started in its own thread, e.g. a web panel
TOOLS_SERVICE_ENTRYPOINT: str = "runService"

# Lowest port a manifest may declare
TOOLS_MIN_PORT: int = 1024

# Tool names the server accepts
TOOLS_NAME_PATTERN: str = r"^[A-Za-z0-9_.-]{1,128}$"

# Environment of a tool process, HOME and TMPDIR are added per tool
TOOLS_ENVIRONMENT: dict[str, str] = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "MALLOC_ARENA_MAX": "2",
}

# Lowest and highest value a manifest may give every limit
TOOLS_LIMIT_RANGES: dict[str, tuple[int, int]] = {
    "memory_mb": (256, 1048576),
    "cpus": (1, 1024),
    "max_file_mb": (1, 1048576),
    "max_threads": (8, 65536),
    "max_open_files": (64, 1048576),
}

# Names of programs a manifest may declare, a name and never a path
TOOLS_PROGRAM_PATTERN: str = r"^[A-Za-z0-9_.+-]{1,64}$"

# Programs no manifest may declare
TOOLS_DENIED_PROGRAMS: frozenset[str] = frozenset(
    {
        # Shells, a mistake in a tool would let a model run any command line
        *("sh", "bash", "dash", "ash", "zsh", "fish", "ksh", "mksh", "csh", "tcsh"),
        *("busybox", "toybox"),
        # Another root folder, namespaces and containers
        *("chroot", "pivot_root", "switch_root", "unshare", "nsenter", "bwrap"),
        *("firejail", "runc", "crun", "docker", "podman"),
        # Another user or more rights
        *("sudo", "su", "doas", "pkexec", "runuser", "gosu", "setpriv", "capsh"),
        *("setcap", "login", "newgrp", "sg", "newuidmap", "newgidmap"),
        # Users, owners and modes of files
        *("chown", "chgrp", "chmod", "chattr", "setfacl", "passwd", "chpasswd"),
        *("chsh", "gpasswd", "useradd", "usermod", "userdel", "groupadd"),
        # Mounts, kernel modules and kernel settings
        *("mount", "umount", "losetup", "swapon", "swapoff", "modprobe", "insmod"),
        *("rmmod", "kmod", "kexec", "sysctl"),
        # Network settings, iptables is a link to one of the xtables programs
        *("iptables", "ip6tables", "xtables-nft-multi", "xtables-legacy-multi"),
        *("nft", "ip", "tc"),
        # Limits and CPU cores of processes
        *("prlimit", "taskset", "chrt"),
        # Memory and system calls of other processes
        *("gdb", "strace", "ltrace", "perf", "bpftrace"),
        # The loader starts any other program
        *("ld.so", "ld-linux-x86-64.so.2"),
    }
)

# Package the tool folder is imported as
WRAPPER_PACKAGE: str = "mcpy_tool"

# Seconds a tool may take from start to ready
WRAPPER_READY_TIMEOUT: int = 30

# Seconds for one install of the packages of a tool
DEPENDENCIES_INSTALL_TIMEOUT: int = 600

# Names of the server processes in the log, no tool may take them
LOG_RUNNER_NAME: str = "runner"
LOG_PROXY_NAME: str = "proxy"

# Python of the server image, from the FROM line of the Dockerfile
SERVER_PYTHON_VERSION: tuple[int, int] = (3, 14)

# Default of MCP_PORT, from src/helpers/settings_helpers.py
SERVER_DEFAULT_PORT: int = 8000

# Keys of the manifest and their types, as in _parseManifest of tools_helpers.py
MANIFEST_REQUIRED_KEYS: dict[str, type] = {"description": str, "parameters": dict}
MANIFEST_OPTIONAL_KEYS: dict[str, type] = {
    "timeout": int,
    "port": int,
    "resend": bool,
    "limits": dict,
    "programs": list,
}

#################### Checker ####################

# Bytes, a larger file in the tool folder gets a warning. The server has no limit,
# but it copies the whole folder on every start
CHECKER_MAX_FILE_SIZE: int = 10 * 1024 * 1024

# Bytes, a larger tool folder gets a warning
CHECKER_MAX_TOTAL_SIZE: int = 100 * 1024 * 1024

# Last lines of a traceback or of the uv output shown in the report
CHECKER_OUTPUT_LINES: int = 30


@dataclasses.dataclass
class Finding:
    """
    One problem found in a tool, with optional output such as a traceback.
    """

    message: str
    details: str | None = None


@dataclasses.dataclass
class Report:
    """
    Problems found in a tool, sorted into critical ones and warnings.
    """

    # Problems that make the server skip the tool or fail its calls
    critical: list[Finding] = dataclasses.field(default_factory=list)
    # Problems that are probably mistakes but may be intended
    warning: list[Finding] = dataclasses.field(default_factory=list)


def _tail(text: str) -> str:
    """
    Keep the last ``CHECKER_OUTPUT_LINES`` lines of a text.

    :param text: The text, e.g. a traceback.
    :type text: str

    :return: The last lines, without trailing whitespace.
    :rtype: str
    """

    return "\n".join(text.rstrip().splitlines()[-CHECKER_OUTPUT_LINES:])


def _suggest(name: str, known_names: typing.Iterable[str]) -> str:
    """
    Build a hint with the known name closest to a misspelled one.

    :param name: The unknown name.
    :type name: str

    :param known_names: The names that are allowed.
    :type known_names: Iterable[str]

    :return: A text like `` (did you mean 'timeout'?)`` or an empty string.
    :rtype: str
    """

    matches: list[str] = difflib.get_close_matches(name, list(known_names), n=1)
    return f" (did you mean {matches[0]!r}?)" if matches else ""


def _isHiddenFolder(path: pathlib.Path) -> bool:
    """
    Tell whether a path is a hidden folder, which the server leaves out of the
    copy of a tool.

    :param path: The path to check.
    :type path: pathlib.Path

    :return: True for a folder whose name starts with a dot, False for a file
        and for a symbolic link.
    :rtype: bool
    """

    return path.name.startswith(".") and path.is_dir() and not path.is_symlink()


def _measureDepth(value: typing.Any) -> int:
    """
    Count how many levels of objects and lists a JSON value has, like the server.

    :param value: The parsed JSON value.
    :type value: Any

    :return: The number of levels, 0 for a value that is neither.
    :rtype: int
    """

    depth: int = 0
    level: list[typing.Any] = [value]
    while level := [item for item in level if isinstance(item, (dict, list))]:
        depth += 1
        level = [
            child
            for item in level
            for child in (item.values() if isinstance(item, dict) else item)
        ]
    return depth


def checkName(tool_dir: pathlib.Path, report: Report) -> None:
    """
    Check the folder name, which is the tool name, and that the folder is not a link.

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :param report: Report the problems are added to.
    :type report: Report
    """

    name: str = tool_dir.name
    if tool_dir.is_symlink():
        report.critical.append(
            Finding(
                "[name] the tool folder is a symbolic link, the server skips it. "
                "Use a real folder"
            )
        )
    if name.startswith((".", "__")):
        report.critical.append(
            Finding(
                f"[name] folder name {name!r} starts with '.' or '__', the server "
                "skips such folders as hidden or cache folders"
            )
        )
    if not re.fullmatch(TOOLS_NAME_PATTERN, name):
        report.critical.append(
            Finding(
                f"[name] folder name {name!r} is not a valid tool name: only A-Z, "
                "a-z, 0-9, '_', '-' and '.' are allowed, 1 to 128 characters. The "
                "folder name is the tool name"
            )
        )
    if name.casefold() in (LOG_RUNNER_NAME, LOG_PROXY_NAME):
        report.critical.append(
            Finding(f"[name] tool name {name!r} is reserved by the server")
        )


def _checkLink(path: pathlib.Path, tool_dir: pathlib.Path, report: Report) -> None:
    """
    Check that a symbolic link in the tool folder is relative and stays inside it.

    :param path: The symbolic link.
    :type path: pathlib.Path

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :param report: Report the problems are added to.
    :type report: Report
    """

    if os.path.isabs(os.readlink(path)) or not path.resolve().is_relative_to(
        tool_dir.resolve()
    ):
        report.critical.append(
            Finding(
                f"[files] symbolic link {path.relative_to(tool_dir).as_posix()!r} "
                "is absolute or leads out of the tool folder, the server skips the "
                "tool. Use a relative link inside the folder or copy the file"
            )
        )


def _checkSyntax(path: pathlib.Path, relative: str, report: Report) -> None:
    """
    Compile a Python file of the tool to find syntax errors, also in modules that
    are imported only later.

    :param path: The ``.py`` file.
    :type path: pathlib.Path

    :param relative: Path of the file inside the tool folder, for the report.
    :type relative: str

    :param report: Report the problems are added to.
    :type report: Report
    """

    try:
        compile(path.read_bytes(), relative, "exec", dont_inherit=True)
    except SyntaxError as error:
        report.critical.append(
            Finding(f"[syntax] {relative} line {error.lineno}: {error.msg}")
        )
    except (OSError, ValueError) as error:
        report.critical.append(Finding(f"[syntax] cannot compile {relative}: {error}"))


def checkFiles(tool_dir: pathlib.Path, report: Report) -> None:
    """
    Check the required files, symbolic links, file sizes and the syntax of every
    Python file the server copies.

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :param report: Report the problems are added to.
    :type report: Report
    """

    file_name: str
    for file_name in (TOOLS_MANIFEST_FILE, TOOLS_TOOL_FILE):
        if (tool_dir / file_name).is_symlink():
            report.critical.append(
                Finding(
                    f"[files] {file_name} is a symbolic link, the server requires a "
                    "real file"
                )
            )
        elif not (tool_dir / file_name).is_file():
            report.critical.append(
                Finding(f"[files] {file_name} not found, it is required")
            )
    if (tool_dir / TOOLS_REQUIREMENTS_FILE).is_symlink():
        report.critical.append(
            Finding(
                f"[files] {TOOLS_REQUIREMENTS_FILE} is a symbolic link, the "
                "server requires a real file"
            )
        )

    def reportWalkError(error: OSError) -> None:
        """
        Report a folder that cannot be listed.

        :param error: The error of ``os.walk``.
        :type error: OSError
        """

        report.critical.append(
            Finding(
                f"[files] cannot read {error.filename}: {error.strerror}, the server "
                "cannot copy the tool"
            )
        )

    total_size: int = 0
    directory: str
    dir_names: list[str]
    file_names: list[str]
    for directory, dir_names, file_names in os.walk(tool_dir, onerror=reportWalkError):
        directory_path: pathlib.Path = pathlib.Path(directory)

        kept_dir_names: list[str] = []
        dir_name: str
        for dir_name in dir_names:
            dir_path: pathlib.Path = directory_path / dir_name
            if dir_name == "__pycache__":
                continue
            if _isHiddenFolder(dir_path):
                report.warning.append(
                    Finding(
                        f"[files] hidden folder "
                        f"{dir_path.relative_to(tool_dir).as_posix()!r} is not copied "
                        "to the server, the tool cannot read anything inside it"
                    )
                )
                continue
            if dir_path.is_symlink():
                _checkLink(dir_path, tool_dir, report)
            kept_dir_names.append(dir_name)
        # os.walk then skips the folders the server does not copy
        dir_names[:] = kept_dir_names

        for file_name in file_names:
            file_path: pathlib.Path = directory_path / file_name
            relative: str = file_path.relative_to(tool_dir).as_posix()
            if file_name == "__pycache__":
                continue
            if file_path.is_symlink():
                _checkLink(file_path, tool_dir, report)
                continue

            file_stat: os.stat_result = file_path.lstat()
            if not stat.S_ISREG(file_stat.st_mode):
                report.warning.append(
                    Finding(
                        f"[files] {relative!r} is not a file, a folder or a link, the "
                        "server does not copy it"
                    )
                )
                continue

            total_size += file_stat.st_size
            if file_stat.st_size > CHECKER_MAX_FILE_SIZE:
                report.warning.append(
                    Finding(
                        f"[size] {relative!r} has {file_stat.st_size // 1024} KiB, the "
                        "server copies the whole tool folder on every start. Data the "
                        "tool creates belongs in its working directory instead"
                    )
                )
            if file_path.suffix == ".py":
                _checkSyntax(file_path, relative, report)

    if total_size > CHECKER_MAX_TOTAL_SIZE:
        report.warning.append(
            Finding(
                f"[size] the tool folder has {total_size // (1024 * 1024)} MiB, the "
                "server copies all of it on every start"
            )
        )


def _readManifest(
    manifest_path: pathlib.Path, report: Report
) -> dict[str, typing.Any] | None:
    """
    Read the manifest and check its size, JSON syntax and nesting.

    :param manifest_path: Path to ``manifest.json``.
    :type manifest_path: pathlib.Path

    :param report: Report the problems are added to.
    :type report: Report

    :return: The parsed manifest, or None when the server would stop reading it.
    :rtype: dict[str, Any] | None
    """

    try:
        with manifest_path.open("rb") as manifest_file:
            raw_manifest: bytes = manifest_file.read(TOOLS_MAX_MANIFEST_SIZE + 1)
    except OSError as error:
        report.critical.append(Finding(f"[manifest] cannot read the file: {error}"))
        return None
    if len(raw_manifest) > TOOLS_MAX_MANIFEST_SIZE:
        report.critical.append(
            Finding(
                "[manifest] the file is larger than "
                f"{TOOLS_MAX_MANIFEST_SIZE} bytes, the server skips the tool"
            )
        )
        return None

    duplicate_keys: list[str] = []

    def collectPairs(pairs: list[tuple[str, typing.Any]]) -> dict[str, typing.Any]:
        """
        Build a JSON object and note keys that appear in it more than once.

        :param pairs: The keys and values of the object, in file order.
        :type pairs: list[tuple[str, Any]]

        :return: The object, the last value of a repeated key wins.
        :rtype: dict[str, Any]
        """

        seen_keys: set[str] = set()
        key: str
        for key, _ in pairs:
            if key in seen_keys:
                duplicate_keys.append(key)
            seen_keys.add(key)
        return dict(pairs)

    try:
        # utf-8-sig like the server, which accepts a file with a BOM
        manifest: typing.Any = json.loads(
            raw_manifest.decode("utf-8-sig"), object_pairs_hook=collectPairs
        )
    except UnicodeDecodeError as error:
        report.critical.append(Finding(f"[manifest] the file is not UTF-8: {error}"))
        return None
    except json.JSONDecodeError as error:
        report.critical.append(Finding(f"[manifest] not valid JSON: {error}"))
        return None

    key: str
    for key in sorted(set(duplicate_keys)):
        report.warning.append(
            Finding(
                f"[manifest] key {key!r} appears more than once in one object, only "
                "the last value counts"
            )
        )

    if not isinstance(manifest, dict):
        report.critical.append(Finding("[manifest] must be a JSON object"))
        return None
    if _measureDepth(manifest) > TOOLS_MAX_MANIFEST_DEPTH:
        report.critical.append(
            Finding(
                "[manifest] nested deeper than "
                f"{TOOLS_MAX_MANIFEST_DEPTH} levels, the server skips the tool"
            )
        )
        return None
    return manifest


def _checkParameters(parameters: dict[str, typing.Any], report: Report) -> None:
    """
    Check that ``parameters`` is a valid JSON Schema of an object, and look for
    parameters the model cannot understand or send.

    :param parameters: The ``parameters`` key of the manifest.
    :type parameters: dict[str, Any]

    :param report: Report the problems are added to.
    :type report: Report
    """

    if parameters.get("type") != "object":
        report.critical.append(
            Finding('[manifest] \'parameters\' must be a schema with "type": "object"')
        )
    if not isinstance(parameters.get("$schema", ""), str):
        report.critical.append(
            Finding("[manifest] '$schema' in 'parameters' must be a string")
        )
        return
    try:
        jsonschema.validators.validator_for(parameters).check_schema(parameters)
    except jsonschema.exceptions.SchemaError as error:
        report.critical.append(
            Finding(
                f"[manifest] 'parameters' is not a valid JSON Schema: {error.message} "
                f"(at {'/'.join(str(part) for part in error.path) or 'the top level'})"
            )
        )
        return
    except Exception as error:  # noqa: BLE001
        # The server skips the tool on any error of this check too
        report.critical.append(
            Finding(f"[manifest] checking 'parameters' failed: {error!r}")
        )
        return

    properties: typing.Any = parameters.get("properties", {})
    if not isinstance(properties, dict):
        return
    name: str
    schema: typing.Any
    for name, schema in properties.items():
        if isinstance(schema, dict) and not str(schema.get("description", "")).strip():
            report.warning.append(
                Finding(
                    f"[manifest] parameter {name!r} has no description, the model "
                    "sees only its name"
                )
            )
    required: typing.Any = parameters.get("required", [])
    for name in required if isinstance(required, list) else []:
        if name not in properties:
            report.warning.append(
                Finding(f"[manifest] {name!r} is in 'required' but not in 'properties'")
            )


def _checkLimits(limits: dict[str, typing.Any], report: Report) -> None:
    """
    Check the names, types and ranges of the ``limits`` of the manifest.

    :param limits: The ``limits`` key of the manifest.
    :type limits: dict[str, Any]

    :param report: Report the problems are added to.
    :type report: Report
    """

    limit_name: str
    limit_value: typing.Any
    for limit_name, limit_value in limits.items():
        if limit_name not in TOOLS_LIMIT_RANGES:
            report.critical.append(
                Finding(
                    f"[limits] unknown limit {limit_name!r}"
                    f"{_suggest(limit_name, TOOLS_LIMIT_RANGES)}. Known limits: "
                    f"{', '.join(TOOLS_LIMIT_RANGES)}"
                )
            )
            continue
        # type() instead of isinstance(), because bool is a subclass of int
        if type(limit_value) is not int:
            report.critical.append(
                Finding(
                    f"[limits] {limit_name!r} must be a whole number, got "
                    f"{json.dumps(limit_value)}"
                )
            )
            continue
        low: int
        high: int
        low, high = TOOLS_LIMIT_RANGES[limit_name]
        if not low <= limit_value <= high:
            report.critical.append(
                Finding(
                    f"[limits] {limit_name!r} must be between {low} and {high}, got "
                    f"{limit_value}"
                )
            )


def _checkPrograms(programs: list[typing.Any], report: Report) -> None:
    """
    Check the names in the ``programs`` of the manifest. Whether they are installed
    in the image of the server cannot be checked here.

    :param programs: The ``programs`` key of the manifest.
    :type programs: list[Any]

    :param report: Report the problems are added to.
    :type report: Report
    """

    valid_programs: list[str] = []
    program: typing.Any
    for program in programs:
        if type(program) is not str:
            report.critical.append(
                Finding(
                    "[programs] every program must be a string, got "
                    f"{json.dumps(program)[:80]}"
                )
            )
        elif not re.fullmatch(TOOLS_PROGRAM_PATTERN, program):
            report.critical.append(
                Finding(
                    f"[programs] {program[:80]!r} must be the name of a program, "
                    "without a path or arguments"
                )
            )
        elif program in TOOLS_DENIED_PROGRAMS:
            report.critical.append(
                Finding(
                    f"[programs] {program!r} is not allowed, the server skips the "
                    "tool. Declare the program you need directly and start it with a "
                    "list of arguments, without a shell"
                )
            )
        else:
            valid_programs.append(program)

    if valid_programs:
        report.warning.append(
            Finding(
                f"[programs] NOT CHECKED: {', '.join(valid_programs)} must be "
                "installed in the image of the server, otherwise it skips the tool. "
                "Give the user a script for the scripts/ folder of MCPy that "
                "installs what the image does not have"
            )
        )


def _jsonTypeName(key_type: type) -> str:
    """
    Name a Python type the way JSON calls it.

    :param key_type: One of the types of the manifest keys.
    :type key_type: type

    :return: The JSON name, e.g. ``integer`` for ``int``.
    :rtype: str
    """

    return {
        str: "string",
        dict: "object",
        list: "array",
        int: "integer",
        bool: "boolean",
    }[key_type]


def checkManifest(
    tool_dir: pathlib.Path, report: Report
) -> dict[str, typing.Any] | None:
    """
    Check ``manifest.json`` the way the server does, but report every problem
    instead of stopping at the first one.

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :param report: Report the problems are added to.
    :type report: Report

    :return: The parsed manifest, or None when it is missing or cannot be read
        as a JSON object.
    :rtype: dict[str, Any] | None
    """

    manifest_path: pathlib.Path = tool_dir / TOOLS_MANIFEST_FILE
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return None
    manifest: dict[str, typing.Any] | None = _readManifest(manifest_path, report)
    if manifest is None:
        return None

    known_keys: dict[str, type] = MANIFEST_REQUIRED_KEYS | MANIFEST_OPTIONAL_KEYS
    key: str
    for key in manifest:
        if key not in known_keys:
            report.critical.append(
                Finding(
                    f"[manifest] unknown key {key!r}{_suggest(key, known_keys)}. Known "
                    f"keys: {', '.join(known_keys)}"
                )
            )
    for key in MANIFEST_REQUIRED_KEYS:
        if key not in manifest:
            report.critical.append(Finding(f"[manifest] missing required key {key!r}"))
    key_type: type
    for key, key_type in known_keys.items():
        # null means the same as a missing key, the server allows it for optional keys
        if key not in manifest or (
            manifest[key] is None and key in MANIFEST_OPTIONAL_KEYS
        ):
            continue
        if type(manifest[key]) is not key_type:
            report.critical.append(
                Finding(
                    f"[manifest] key {key!r} must be of JSON type "
                    f"{_jsonTypeName(key_type)}, got {json.dumps(manifest[key])[:80]}"
                )
            )

    timeout: typing.Any = manifest.get("timeout")
    if type(timeout) is int and timeout <= 0:
        report.critical.append(
            Finding(f"[manifest] 'timeout' must be greater than 0, got {timeout}")
        )
    if timeout is None:
        report.warning.append(
            Finding(
                "[manifest] no 'timeout': a call that hangs is never cut off and "
                "blocks the tool for that client until the server restarts"
            )
        )

    port: typing.Any = manifest.get("port")
    if type(port) is int and not TOOLS_MIN_PORT <= port <= 65535:
        report.critical.append(
            Finding(
                f"[manifest] 'port' must be between {TOOLS_MIN_PORT} and "
                f"65535, got {port}"
            )
        )
    if port == SERVER_DEFAULT_PORT:
        report.warning.append(
            Finding(
                f"[manifest] port {port} is the default port of the MCPy server, the "
                "whole server does not start when MCP_PORT is left at its default"
            )
        )

    description: typing.Any = manifest.get("description")
    if isinstance(description, str) and not description.strip():
        report.warning.append(
            Finding(
                "[manifest] 'description' is empty, the model cannot tell what the tool does"
            )
        )

    if type(manifest.get("parameters")) is dict:
        _checkParameters(manifest["parameters"], report)
    if type(manifest.get("limits")) is dict:
        _checkLimits(manifest["limits"], report)
    if type(manifest.get("programs")) is list:
        _checkPrograms(manifest["programs"], report)

    return manifest


def _definesService(tool_file: pathlib.Path) -> bool | None:
    """
    Tell whether ``tool.py`` binds the name ``runService`` at module level, by
    reading its code without running it.

    :param tool_file: Path to ``tool.py``.
    :type tool_file: pathlib.Path

    :return: True when the name is defined, assigned or imported, None when the
        file cannot be parsed.
    :rtype: bool | None
    """

    try:
        tree: ast.Module = ast.parse(tool_file.read_bytes())
    except (OSError, SyntaxError, ValueError):
        return None

    names: set[str] = set()
    node: ast.stmt
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(alias.asname or alias.name for alias in node.names)
    return TOOLS_SERVICE_ENTRYPOINT in names


def checkService(
    tool_dir: pathlib.Path, manifest: dict[str, typing.Any], report: Report
) -> None:
    """
    Check that a tool with ``runService`` declares a port and a tool with a port
    has ``runService``.

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :param manifest: The parsed manifest.
    :type manifest: dict[str, Any]

    :param report: Report the problems are added to.
    :type report: Report
    """

    has_service: bool | None = _definesService(tool_dir / TOOLS_TOOL_FILE)
    port: typing.Any = manifest.get("port")
    if has_service and port is None:
        report.warning.append(
            Finding(
                f"[service] tool.py has {TOOLS_SERVICE_ENTRYPOINT} but the "
                "manifest has no 'port': the service cannot listen on any TCP port, "
                "binding one raises PermissionError and the tool is restarted. Fine "
                "only when the service does not listen on the network"
            )
        )
    if has_service is False and port is not None:
        report.warning.append(
            Finding(
                f"[service] the manifest declares 'port' {port} but tool.py has no "
                f"{TOOLS_SERVICE_ENTRYPOINT}: nothing listens on it unless "
                f"{TOOLS_TOOL_ENTRYPOINT} does"
            )
        )


def _ignoreInCopy(directory: str, names: list[str]) -> set[str]:
    """
    Choose what the copy of a tool leaves out, like the server: caches, hidden
    folders and everything that is not a file, a folder or a symbolic link.

    :param directory: The folder being copied.
    :type directory: str

    :param names: Names of its entries.
    :type names: list[str]

    :return: Names to leave out.
    :rtype: set[str]
    """

    ignored: set[str] = set()
    name: str
    for name in names:
        path: pathlib.Path = pathlib.Path(directory) / name
        if name == "__pycache__" or _isHiddenFolder(path):
            ignored.add(name)
            continue
        mode: int = path.lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            ignored.add(name)
    return ignored


def _writeConstraints(uv_path: str, constraints_path: pathlib.Path) -> None:
    """
    Write the versions of the packages the checker runs with as a constraints
    file, like the server does with its own packages.

    :param uv_path: Path to ``uv``.
    :type uv_path: str

    :param constraints_path: Where to write the constraints.
    :type constraints_path: pathlib.Path

    :raises OSError: When ``uv`` cannot be started or the file cannot be written.
    :raises CalledProcessError: When ``uv pip freeze`` fails.
    """

    result: subprocess.CompletedProcess[str] = subprocess.run(
        [uv_path, "pip", "freeze", "--python", sys.executable],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    )
    constraints_path.write_text(result.stdout, encoding="utf-8")


def installRequirements(
    code_dir: pathlib.Path, work_dir: pathlib.Path, report: Report
) -> pathlib.Path | None:
    """
    Install ``requirements.txt`` of the tool into a temporary folder, with the
    versions of the server packages as constraints, like the server does.

    :param code_dir: Copy of the tool folder.
    :type code_dir: pathlib.Path

    :param work_dir: Temporary folder of the checker.
    :type work_dir: pathlib.Path

    :param report: Report the problems are added to.
    :type report: Report

    :return: Folder of the installed packages, or None when the install failed
        or could not run.
    :rtype: pathlib.Path | None
    """

    uv_path: str | None = shutil.which("uv")
    if uv_path is None:
        report.warning.append(
            Finding(
                "[requirements] NOT CHECKED: 'uv' not found, so requirements.txt, the "
                f"imports, {TOOLS_TOOL_ENTRYPOINT} and its parameters were "
                "not checked. Install uv and run the checker again"
            )
        )
        return None

    packages_dir: pathlib.Path = work_dir / "packages"
    constraints_path: pathlib.Path = work_dir / "constraints.txt"
    try:
        _writeConstraints(uv_path, constraints_path)
    except (OSError, subprocess.CalledProcessError) as error:
        report.warning.append(
            Finding(
                "[requirements] NOT CHECKED: listing the packages of the checker "
                f"failed: {error}"
            )
        )
        return None
    command: list[str] = [
        uv_path,
        "pip",
        "install",
        "--no-config",
        "--python",
        sys.executable,
        "--target",
        str(packages_dir),
        "--constraint",
        str(constraints_path),
        "-r",
        str(code_dir / TOOLS_REQUIREMENTS_FILE),
    ]
    try:
        # The folder of the requirements, so relative paths in it mean the same
        result: subprocess.CompletedProcess[str] = subprocess.run(
            command,
            cwd=code_dir,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=DEPENDENCIES_INSTALL_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        report.critical.append(
            Finding(
                "[requirements] installing took longer than "
                f"{DEPENDENCIES_INSTALL_TIMEOUT} s, the server gives up and "
                "skips the tool"
            )
        )
        return None
    except OSError as error:
        report.warning.append(
            Finding(f"[requirements] NOT CHECKED: cannot run uv: {error}")
        )
        return None

    if result.returncode != 0:
        report.critical.append(
            Finding(
                "[requirements] installing requirements.txt failed, the server skips "
                "the tool. Packages that come with the server keep its versions, a "
                "conflicting pin fails the install. If the output shows a network "
                "error, the tool may be fine, run the checker again with network access",
                _tail(result.stderr),
            )
        )
        return None
    return packages_dir


def _compareParameters(
    manifest_parameters: dict[str, typing.Any],
    function_parameters: dict[str, typing.Any],
    report: Report,
) -> None:
    """
    Compare the parameters of the manifest with the ones ``runTool`` takes, like
    the wrapper of the server, and look for parameters the model may leave out.

    :param manifest_parameters: The ``parameters`` key of the manifest.
    :type manifest_parameters: dict[str, Any]

    :param function_parameters: Schema ``fastmcp`` built from ``runTool``.
    :type function_parameters: dict[str, Any]

    :param report: Report the problems are added to.
    :type report: Report
    """

    properties: typing.Any = manifest_parameters.get("properties", {})
    required: typing.Any = manifest_parameters.get("required", [])
    if not isinstance(properties, dict) or not isinstance(required, list):
        return

    entry: str = TOOLS_TOOL_ENTRYPOINT
    manifest_names: set[str] = set(properties)
    function_names: set[str] = set(function_parameters.get("properties", {}))
    function_required: set[str] = set(function_parameters.get("required", []))

    name: str
    for name in sorted(manifest_names - function_names):
        report.critical.append(
            Finding(
                f"[parameters] parameter {name!r} of the manifest is not taken by "
                f"{entry}, the server refuses to start the tool"
            )
        )
    for name in sorted(function_required - manifest_names):
        report.critical.append(
            Finding(
                f"[parameters] {entry} requires {name!r} but the manifest does not "
                "have it, the server refuses to start the tool. Add it to the "
                "manifest or give it a default"
            )
        )
    for name in sorted(function_names - function_required - manifest_names):
        report.warning.append(
            Finding(
                f"[parameters] {entry} parameter {name!r} has a default and is not in "
                "the manifest: the model never sees it, so it always gets the default"
            )
        )
    for name in sorted((function_required & manifest_names) - set(required)):
        report.warning.append(
            Finding(
                f"[parameters] {entry} requires {name!r} but the manifest does not list "
                "it in 'required': the model may leave it out and then the call fails"
            )
        )


def checkImport(
    tool_dir: pathlib.Path, manifest: dict[str, typing.Any] | None, report: Report
) -> None:
    """
    Copy the tool like the server, install its requirements, import ``tool.py`` in
    a separate process and check ``runTool`` and ``runService``.

    Neither ``runTool`` nor ``runService`` is called.

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :param manifest: The parsed manifest, or None when it cannot be read.
    :type manifest: dict[str, Any] | None

    :param report: Report the problems are added to.
    :type report: Report
    """

    with tempfile.TemporaryDirectory(prefix="mcpy_tool_checker_") as work_name:
        work_dir: pathlib.Path = pathlib.Path(work_name)
        # Named after the tool, like the copy the server runs it from
        code_dir: pathlib.Path = work_dir / "code" / tool_dir.name
        try:
            shutil.copytree(tool_dir, code_dir, symlinks=True, ignore=_ignoreInCopy)
        except OSError as error:
            report.critical.append(
                Finding(f"[files] copying the tool folder failed: {error}")
            )
            return

        packages_dir: pathlib.Path | None = None
        if (code_dir / TOOLS_REQUIREMENTS_FILE).is_file():
            packages_dir = installRequirements(code_dir, work_dir, report)
            if packages_dir is None:
                return

        # Working directory, HOME and TMPDIR of the tool, like its data folder
        data_dir: pathlib.Path = work_dir / "data"
        data_dir.mkdir()
        result_path: pathlib.Path = work_dir / "result.json"
        command: list[str] = [
            sys.executable,
            # Only the packages of the checker, no folder of the user on sys.path
            "-I",
            # No __pycache__ written anywhere
            "-B",
            str(pathlib.Path(__file__).resolve()),
            str(code_dir),
            "--probe-result",
            str(result_path),
        ]
        if packages_dir is not None:
            command += ["--probe-packages", str(packages_dir)]

        try:
            probe: subprocess.CompletedProcess[str] = subprocess.run(
                command,
                cwd=data_dir,
                # The tool gets only these variables from the server
                env=TOOLS_ENVIRONMENT
                | {"HOME": str(data_dir), "TMPDIR": str(data_dir)},
                capture_output=True,
                text=True,
                errors="replace",
                timeout=WRAPPER_READY_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            report.critical.append(
                Finding(
                    "[import] importing tool.py took longer than "
                    f"{WRAPPER_READY_TIMEOUT} s, the server stops such a "
                    "tool. Move slow work out of module level, e.g. into the first "
                    f"call of {TOOLS_TOOL_ENTRYPOINT}"
                )
            )
            return

        if not result_path.is_file():
            report.critical.append(
                Finding(
                    "[import] the process importing tool.py ended without a result, "
                    f"exit code {probe.returncode}. The tool may call os._exit or "
                    "crash the interpreter while it is imported",
                    _tail(probe.stderr) or None,
                )
            )
            return
        # Paths of the original folder, which the model can open and fix
        result: dict[str, typing.Any] = json.loads(
            result_path.read_text(encoding="utf-8").replace(
                json.dumps(str(code_dir))[1:-1], json.dumps(str(tool_dir))[1:-1]
            )
        )

    _reportProbe(result, manifest, report)


def _reportProbe(
    result: dict[str, typing.Any],
    manifest: dict[str, typing.Any] | None,
    report: Report,
) -> None:
    """
    Turn the result of the import process into findings.

    :param result: What ``runProbe`` wrote.
    :type result: dict[str, Any]

    :param manifest: The parsed manifest, or None when it cannot be read.
    :type manifest: dict[str, Any] | None

    :param report: Report the problems are added to.
    :type report: Report
    """

    entry: str = TOOLS_TOOL_ENTRYPOINT
    if result["import_error"] is not None:
        report.critical.append(
            Finding(
                "[import] importing tool.py failed, the server skips the tool. Own "
                "modules of the tool need relative imports (from .helpers import x), "
                "third-party packages belong in requirements.txt",
                result["import_error"],
            )
        )
        return

    if not result["has_run_tool"]:
        report.critical.append(
            Finding(f"[import] tool.py has no {entry} function at module level")
        )
    if result["bad_service"]:
        report.critical.append(
            Finding(f"[import] {TOOLS_SERVICE_ENTRYPOINT} in tool.py is not a function")
        )
    if result["function_error"] is not None:
        report.critical.append(
            Finding(
                f"[parameters] the server cannot turn {entry} into an MCP tool. "
                "**kwargs and parameter types pydantic cannot describe are not allowed",
                result["function_error"],
            )
        )

    if (
        result["parameters"] is not None
        and manifest is not None
        and type(manifest.get("parameters")) is dict
    ):
        _compareParameters(manifest["parameters"], result["parameters"], report)


def _formatToolError(error: BaseException) -> str:
    """
    Format an exception raised while importing a tool, without the frames of the
    checker and of the import machinery.

    :param error: The exception.
    :type error: BaseException

    :return: The traceback, cut to its last lines.
    :rtype: str
    """

    hidden_files: set[str] = {os.path.abspath(__file__), importlib.__file__ or ""}
    frames: list[traceback.FrameSummary] = [
        frame
        for frame in traceback.extract_tb(error.__traceback__)
        if frame.filename not in hidden_files and not frame.filename.startswith("<")
    ]
    return _tail(
        "".join(
            [
                "Traceback (most recent call last):\n",
                *traceback.format_list(frames),
                *traceback.format_exception_only(error),
            ]
        )
    )


def runProbe(
    code_dir: pathlib.Path,
    packages_dir: pathlib.Path | None,
    result_path: pathlib.Path,
) -> None:
    """
    Import ``tool.py`` of a tool copy the way the wrapper of the server does, then
    write what was found to a JSON file and end the process.

    Runs in a separate process started by ``checkImport``.

    :param code_dir: Copy of the tool folder, named after the tool.
    :type code_dir: pathlib.Path

    :param packages_dir: Folder with the packages of the tool, or None.
    :type packages_dir: pathlib.Path | None

    :param result_path: Where to write the result.
    :type result_path: pathlib.Path
    """

    # The wrapper has fastmcp loaded before the tool is imported
    import fastmcp.tools

    result: dict[str, typing.Any] = {
        "import_error": None,
        "has_run_tool": False,
        "bad_service": False,
        "function_error": None,
        "parameters": None,
    }

    # Appended, so the packages of the server come first, like in the wrapper
    if packages_dir is not None:
        site.addsitedir(str(packages_dir))

    # Same package setup as importTool of MCPy_tool.py, so relative imports work
    package_spec: importlib.machinery.ModuleSpec = importlib.machinery.ModuleSpec(
        WRAPPER_PACKAGE, None, is_package=True
    )
    package_spec.submodule_search_locations = [str(code_dir)]
    sys.modules[WRAPPER_PACKAGE] = importlib.util.module_from_spec(package_spec)

    tool_module_name: str = pathlib.Path(TOOLS_TOOL_FILE).stem
    try:
        tool_module: types.ModuleType = importlib.import_module(
            f"{WRAPPER_PACKAGE}.{tool_module_name}"
        )
    except BaseException as error:  # noqa: BLE001
        # Also SystemExit and KeyboardInterrupt raised by the code of the tool
        result["import_error"] = _formatToolError(error)
    else:
        run_tool: typing.Any = getattr(tool_module, TOOLS_TOOL_ENTRYPOINT, None)
        run_service: typing.Any = getattr(tool_module, TOOLS_SERVICE_ENTRYPOINT, None)
        result["has_run_tool"] = callable(run_tool)
        result["bad_service"] = run_service is not None and not callable(run_service)
        if callable(run_tool):
            try:
                tool: fastmcp.tools.Tool = fastmcp.tools.Tool.from_function(
                    run_tool, name=code_dir.name
                )
                result["parameters"] = tool.parameters
            except Exception as error:  # noqa: BLE001
                # The frames of fastmcp say nothing about the tool, the message does
                result["function_error"] = "".join(
                    traceback.format_exception_only(error)
                ).rstrip()

    result_path.write_text(json.dumps(result, default=str), encoding="utf-8")
    # Threads the tool started on import must not keep the process alive
    os._exit(0)


def formatReport(tool_dir: pathlib.Path, report: Report) -> str:
    """
    Format the report as Markdown for a model to read.

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :param report: The finished report.
    :type report: Report

    :return: The Markdown text.
    :rtype: str
    """

    def formatFindings(findings: list[Finding]) -> list[str]:
        """
        Format findings as a Markdown list, with details in code blocks.

        :param findings: The findings of one level.
        :type findings: list[Finding]

        :return: The lines of the list, or a single line when it is empty.
        :rtype: list[str]
        """

        if not findings:
            return ["None."]
        lines: list[str] = []
        finding: Finding
        for finding in findings:
            lines.append(f"- {finding.message}")
            if finding.details:
                lines += ["", "  ```text"]
                lines += [f"  {line}" for line in finding.details.splitlines()]
                lines += ["  ```", ""]
        return lines[:-1] if lines[-1] == "" else lines

    status: str = "FAIL" if report.critical else "PASS"
    lines: list[str] = [
        "# TOOL CHECKER - RESULT",
        "",
        f"- Tool: `{tool_dir.name}`",
        f"- Folder: `{tool_dir}`",
        (
            f"- Result: **{status}** - {len(report.critical)} critical, "
            f"{len(report.warning)} warning(s)"
        ),
        "",
        "## CRITICAL - MUST FIX",
        "",
        *formatFindings(report.critical),
        "",
        "## WARNING - CHECK IF IT'S INTENDED BEHAVIOUR, NOT A MISTAKE",
        "",
        *formatFindings(report.warning),
    ]
    return "\n".join(lines).rstrip() + "\n"


def main() -> None:
    """
    Check one tool folder and print the report.

    Exits with code 1 when anything critical was found, 2 when the checker
    itself cannot run, 0 otherwise.
    """

    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        description="Check an MCPy tool folder before it is added to the server."
    )
    parser.add_argument("tool_dir", help="Folder of the tool, e.g. tools/weather.")
    # Used only by the import process the checker starts itself
    parser.add_argument("--probe-result", help=argparse.SUPPRESS)
    parser.add_argument("--probe-packages", help=argparse.SUPPRESS)
    arguments: argparse.Namespace = parser.parse_args()

    if arguments.probe_result is not None:
        runProbe(
            pathlib.Path(arguments.tool_dir),
            pathlib.Path(arguments.probe_packages)
            if arguments.probe_packages
            else None,
            pathlib.Path(arguments.probe_result),
        )
        return

    if importlib.util.find_spec("fastmcp") is None:
        print(
            "fastmcp is not installed for this Python, install the checker "
            "requirements first, see README.md next to this script",
            file=sys.stderr,
        )
        sys.exit(2)

    # abspath without resolving links, so "." gets a name and a linked folder is seen
    tool_dir: pathlib.Path = pathlib.Path(os.path.abspath(arguments.tool_dir))
    report: Report = Report()

    if not tool_dir.is_dir():
        report.critical.append(Finding(f"[name] {tool_dir} is not a folder"))
        print(formatReport(tool_dir, report), end="")
        sys.exit(1)

    if sys.version_info[:2] != SERVER_PYTHON_VERSION:
        report.warning.append(
            Finding(
                f"[checker] the checker runs on Python {sys.version_info[0]}."
                f"{sys.version_info[1]}, the server on {SERVER_PYTHON_VERSION[0]}."
                f"{SERVER_PYTHON_VERSION[1]}: the import check may differ"
            )
        )
    if sys.platform != "linux":
        report.warning.append(
            Finding(
                f"[checker] the checker runs on {sys.platform}, the server on Linux: "
                "the import check may differ"
            )
        )

    checkName(tool_dir, report)
    checkFiles(tool_dir, report)
    manifest: dict[str, typing.Any] | None = checkManifest(tool_dir, report)
    if manifest is not None:
        checkService(tool_dir, manifest, report)

    tool_file: pathlib.Path = tool_dir / TOOLS_TOOL_FILE
    if tool_file.is_file() and not tool_file.is_symlink():
        checkImport(tool_dir, manifest, report)

    print(formatReport(tool_dir, report), end="")
    sys.exit(1 if report.critical else 0)


if __name__ == "__main__":
    main()
