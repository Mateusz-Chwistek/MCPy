import dataclasses
import hashlib
import json
import os
import pathlib
import re
import resource
import shutil
import stat
import subprocess
import typing

import jsonschema
import jsonschema.exceptions
import jsonschema.validators
import loguru

from .constants import (
    LOG_PROXY_NAME,
    LOG_RUNNER_NAME,
    TOOLS_CODE_DIR,
    TOOLS_CODE_DIR_MODE,
    TOOLS_DEFAULT_LIMITS,
    TOOLS_DENIED_PROGRAMS,
    TOOLS_DIR,
    TOOLS_ENVIRONMENT,
    TOOLS_LIMIT_RANGES,
    TOOLS_MANIFEST_FILE,
    TOOLS_MAX_MANIFEST_DEPTH,
    TOOLS_MAX_MANIFEST_SIZE,
    TOOLS_MIN_PORT,
    TOOLS_NAME_PATTERN,
    TOOLS_PROGRAM_PATTERN,
    TOOLS_REQUIREMENTS_FILE,
    TOOLS_TOOL_FILE,
)


@dataclasses.dataclass(frozen=True)
class Tool:
    """
    A tool found in the tools directory, described by its manifest.
    """

    id: int
    name: str
    description: str
    parameters: dict[str, typing.Any]
    timeout: int | None
    tool_requirements_path: pathlib.Path | None
    tool_file_path: pathlib.Path
    # TOOLS_DEFAULT_LIMITS with the values of the manifest, already capped
    limits: dict[str, int]
    # Only TCP port the tool may bind, None for no port at all
    port: int | None
    # False when a call interrupted by the end of the process must not run again
    resend: bool
    # Real paths of the only programs the tool may start, empty for none at all
    programs: list[str]

    def getToolAsDict(self) -> dict[str, typing.Any]:
        """
        Build the tool definition sent to the proxy.

        :return: The id, name, description, parameters, timeout and resend setting
            of the tool.
        :rtype: dict[str, Any]
        """

        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "timeout": self.timeout,
            "resend": self.resend,
        }


def _measureDepth(value: typing.Any) -> int:
    """
    Count how many levels of objects and lists a JSON value has.

    :param value: The parsed JSON value.
    :type value: Any

    :return: The number of levels, 0 for a value that is neither.
    :rtype: int
    """

    depth: int = 0
    # Level by level, a recursive function would fail on the values it has to find
    level: list[typing.Any] = [value]
    while level := [item for item in level if isinstance(item, (dict, list))]:
        depth += 1
        level = [
            child
            for item in level
            for child in (item.values() if isinstance(item, dict) else item)
        ]
    return depth


def _parseManifest(manifest_path: pathlib.Path) -> dict[str, typing.Any]:
    """
    Read a tool manifest and check its keys and their types.

    :param manifest_path: Path to the ``manifest.json`` file of the tool.
    :type manifest_path: pathlib.Path

    :return: The parsed manifest.
    :rtype: dict[str, Any]

    :raises OSError: When the file cannot be read.
    :raises json.JSONDecodeError: When the file is not valid JSON.
    :raises ValueError: When the file is too large or nested too deep, a key
        is unknown or missing, a value is outside its allowed range, or
        ``parameters`` is not a valid JSON Schema of an object.
    :raises TypeError: When the manifest is not a JSON object or a key has
        the wrong type.
    """

    # One byte more than the limit tells a file at the limit from a larger one,
    # and a huge file is never read as a whole
    with manifest_path.open("rb") as manifest_file:
        raw_manifest: bytes = manifest_file.read(TOOLS_MAX_MANIFEST_SIZE + 1)
    if len(raw_manifest) > TOOLS_MAX_MANIFEST_SIZE:
        raise ValueError(
            f"the definition is too large, the limit is {TOOLS_MAX_MANIFEST_SIZE} bytes"
        )

    # utf-8-sig also reads a file that starts with a BOM, which Windows editors add
    manifest: typing.Any = json.loads(raw_manifest.decode("utf-8-sig"))
    if not isinstance(manifest, dict):
        raise TypeError("manifest must be a JSON object")
    if _measureDepth(manifest) > TOOLS_MAX_MANIFEST_DEPTH:
        raise ValueError(
            f"nested too deep, the limit is {TOOLS_MAX_MANIFEST_DEPTH} levels"
        )

    required_keys: list[tuple[str, type]] = [("description", str), ("parameters", dict)]
    optional_keys: list[tuple[str, type]] = [
        ("timeout", int),
        ("port", int),
        ("resend", bool),
        ("limits", dict),
        ("programs", list),
    ]

    # First, so a typo in a required key is named instead of called missing
    known_keys: set[str] = {name for name, _ in required_keys + optional_keys}
    key: str
    for key in manifest:
        if key not in known_keys:
            raise ValueError(f"unknown key {key!r}")

    key_type: type
    for key, key_type in required_keys:
        if key not in manifest:
            raise ValueError(f"missing required key '{key}'")

        # type() instead of isinstance(), because bool is a subclass of int
        if type(manifest[key]) is not key_type:
            raise TypeError(f"key '{key}' must be of type {key_type.__name__}")

    for key, key_type in optional_keys:
        # null in the manifest means the same as a missing key
        if manifest.get(key) is None:
            continue

        if type(manifest[key]) is not key_type:
            raise TypeError(f"key '{key}' must be of type {key_type.__name__}")

    timeout: int | None = manifest.get("timeout")
    if timeout is not None and timeout <= 0:
        raise ValueError(f"key 'timeout' must be greater than 0, got {timeout}")

    port: int | None = manifest.get("port")
    if port is not None and not TOOLS_MIN_PORT <= port <= 65535:
        raise ValueError(
            f"key 'port' must be between {TOOLS_MIN_PORT} and 65535, got {port}"
        )

    # A broken schema is caught here instead of by a client
    parameters: dict[str, typing.Any] = manifest["parameters"]
    if parameters.get("type") != "object":
        raise ValueError("key 'parameters' must be a schema of type 'object'")
    # jsonschema itself fails with an unrelated error on any other type
    if not isinstance(parameters.get("$schema", ""), str):
        raise TypeError("key '$schema' in 'parameters' must be of type str")
    try:
        jsonschema.validators.validator_for(parameters).check_schema(parameters)
    except jsonschema.exceptions.SchemaError as error:
        raise ValueError(
            f"key 'parameters' is not a valid JSON Schema: {error.message}"
        ) from None

    limits: typing.Any = manifest.get("limits")
    if limits is not None:
        limit_name: typing.Any
        limit_value: typing.Any
        low: int
        high: int
        for limit_name, limit_value in limits.items():
            # A typo would otherwise silently fall back to the default
            if limit_name not in TOOLS_DEFAULT_LIMITS:
                raise ValueError(f"unknown limit '{limit_name}'")
            if type(limit_value) is not int:
                raise TypeError(f"limit '{limit_name}' must be of type int")
            low, high = TOOLS_LIMIT_RANGES[limit_name]
            if not low <= limit_value <= high:
                raise ValueError(
                    f"limit '{limit_name}' must be between {low} and {high}, "
                    f"got {limit_value}"
                )

    program: typing.Any
    for program in manifest.get("programs") or []:
        if type(program) is not str:
            raise TypeError("key 'programs' must be a list of str")
        if not re.fullmatch(TOOLS_PROGRAM_PATTERN, program):
            raise ValueError(
                f"program {program!r} must be the name of a program, without a path "
                "or arguments"
            )
        if program in TOOLS_DENIED_PROGRAMS:
            raise ValueError(f"program {program!r} is not allowed")

    return manifest


def _findPrograms(names: list[str]) -> list[str]:
    """
    Find the programs of a manifest in the image and check that a tool user can
    start them.

    :param names: The ``programs`` key of the manifest, already checked.
    :type names: list[str]

    :return: The real path of every program, without symbolic links.
    :rtype: list[str]

    :raises FileNotFoundError: When programs are missing, with all of them listed.
    :raises ValueError: When a program is a link to a denied one, is a script or
        cannot be reached by a tool user.
    :raises OSError: When a program cannot be read.
    """

    found: dict[str, str | None] = {
        name: shutil.which(name, path=TOOLS_ENVIRONMENT["PATH"]) for name in names
    }
    missing: list[str] = [name for name, path in found.items() if path is None]
    if missing:
        raise FileNotFoundError(
            f"program(s) {', '.join(missing)} not found in the image. Install them "
            "with a script in scripts/, then run docker compose up -d --build"
        )

    programs: list[str] = []
    name: str
    path: str | None
    for name, path in found.items():
        real_path: pathlib.Path = pathlib.Path(typing.cast(str, path)).resolve()
        if real_path.name in TOOLS_DENIED_PROGRAMS:
            raise ValueError(
                f"program {name!r} is a link to {real_path.name!r}, which is not "
                "allowed"
            )
        # The runner is root, so which() also finds what only root can start
        if not all(
            entry.stat().st_mode & stat.S_IXOTH
            for entry in (real_path, *real_path.parents)
        ):
            raise ValueError(
                f"program {name!r} cannot be started by a tool, {real_path} or a "
                "folder above it is closed to other users"
            )
        # The kernel starts the interpreter of a script, which is not on the list
        with real_path.open("rb") as program_file:
            if program_file.read(2) == b"#!":
                raise ValueError(
                    f"program {name!r} is a script. Declare its interpreter instead "
                    "and pass the path of the script to it"
                )
        programs.append(str(real_path))
    return programs


def _getAvailableMemoryMb() -> int:
    """
    Return how much memory the container may use.

    :return: The memory limit of the container's cgroup in MB, or the RAM of
        the machine when the container has no limit.
    :rtype: int
    """

    try:
        cgroup_limit: str = (
            pathlib.Path("/sys/fs/cgroup/memory.max")
            .read_text(encoding="utf-8")
            .strip()
        )
        if cgroup_limit != "max":
            return int(cgroup_limit) // (1024 * 1024)
    except (OSError, ValueError):
        pass

    return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)


def _buildLimits(
    tool_name: str, manifest_limits: dict[str, int] | None
) -> dict[str, int]:
    """
    Merge the limits of a manifest into the defaults and cap them to what
    the container has.

    :param tool_name: Name of the tool, shown in the log.
    :type tool_name: str

    :param manifest_limits: The ``limits`` key of the manifest, already
        checked, or ``None``.
    :type manifest_limits: dict[str, int] | None

    :return: Every limit of ``TOOLS_DEFAULT_LIMITS`` with its final value.
    :rtype: dict[str, int]
    """

    limits: dict[str, int] = TOOLS_DEFAULT_LIMITS | (manifest_limits or {})
    available: dict[str, int] = {
        "memory_mb": _getAvailableMemoryMb(),
        "cpus": len(os.sched_getaffinity(0)),
        # A process without root cannot go above the hard limit it inherits
        "max_open_files": resource.getrlimit(resource.RLIMIT_NOFILE)[1],
    }

    limit_name: str
    available_value: int
    for limit_name, available_value in available.items():
        if limits[limit_name] > available_value:
            loguru.logger.warning(
                "Tool {!r} asks for {} {}, capped to the {} available",
                tool_name,
                limits[limit_name],
                limit_name,
                available_value,
            )
            limits[limit_name] = available_value

    return limits


def _rejectSymlink(path: pathlib.Path) -> None:
    """
    Refuse a file of a tool that is a symbolic link.

    :param path: The file, which may be missing.
    :type path: pathlib.Path

    :raises FileNotFoundError: When ``path`` is a symbolic link.
    """

    if path.is_symlink():
        raise FileNotFoundError(f"{path.name} is a symbolic link, it is not followed")


def _isHiddenFolder(path: pathlib.Path) -> bool:
    """
    Tell whether a path is a hidden folder, which is left out of the copy of a tool.

    :param path: The path to check.
    :type path: pathlib.Path

    :return: True for a folder whose name starts with a dot, False for a file
        such as ``.env`` and for a symbolic link.
    :rtype: bool
    """

    return path.name.startswith(".") and path.is_dir() and not path.is_symlink()


def _rejectOutsideLinks(tool_dir: pathlib.Path) -> None:
    """
    Refuse a tool with a symbolic link that leads out of its folder.

    :param tool_dir: Folder of the tool.
    :type tool_dir: pathlib.Path

    :raises FileNotFoundError: When a link is absolute or leads out of the folder.
    """

    real_tool_dir: pathlib.Path = tool_dir.resolve()
    directory: str
    dir_names: list[str]
    file_names: list[str]
    # A folder that cannot be listed is skipped here, copying the tool fails on it
    for directory, dir_names, file_names in os.walk(tool_dir):
        # Not copied, e.g. a .venv whose links point to the system Python
        dir_names[:] = [
            dir_name
            for dir_name in dir_names
            if not _isHiddenFolder(pathlib.Path(directory) / dir_name)
        ]
        name: str
        for name in [*dir_names, *file_names]:
            path: pathlib.Path = pathlib.Path(directory) / name
            if not path.is_symlink():
                continue
            # An absolute link would lead to the original, which the tool cannot read
            if os.path.isabs(os.readlink(path)) or not path.resolve().is_relative_to(
                real_tool_dir
            ):
                raise FileNotFoundError(
                    f"symbolic link {str(path.relative_to(tool_dir))!r} leads out "
                    "of the tool folder, it would not work in the copy the tool "
                    "runs from"
                )


def _ignoreInToolCopy(directory: str, names: list[str]) -> set[str]:
    """
    Choose what ``shutil.copytree`` leaves out of the copy of a tool: caches,
    hidden folders and everything that is not a file, a folder or a symbolic
    link.

    :param directory: The folder being copied.
    :type directory: str

    :param names: Names of its entries.
    :type names: list[str]

    :return: Names to leave out.
    :rtype: set[str]
    """

    ignored: set[str] = set(shutil.ignore_patterns("__pycache__")(directory, names))
    name: str
    for name in names:
        # e.g. .git, .venv or .ruff_cache. Hidden files such as .env are copied
        if _isHiddenFolder(pathlib.Path(directory) / name):
            ignored.add(name)
            continue
        mode: int = os.lstat(os.path.join(directory, name)).st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            loguru.logger.warning(
                "Not copying {!r} in {}: it is not a file, a folder or a link",
                name,
                directory,
            )
            ignored.add(name)
    return ignored


def listTools() -> list[Tool]:
    """
    Find all tools in ``TOOLS_DIR``.

    A broken tool is skipped with an error in the log.

    :return: The tools found, with ids assigned in alphabetical order of
        their names.
    :rtype: list[Tool]

    :raises NotADirectoryError: When ``TOOLS_DIR`` does not exist or is not
        a directory.
    :raises OSError: When ``TOOLS_DIR`` cannot be listed.
    """

    tools_dir: pathlib.Path = pathlib.Path(TOOLS_DIR)
    if not tools_dir.is_dir():
        raise NotADirectoryError(f"Tools directory not found: {tools_dir}")

    loguru.logger.info("Looking for tools in {}", tools_dir)

    tools: list[Tool] = []
    tool_dir: pathlib.Path
    tool_id: int = 0
    # Sorted, so every start assigns the same ids
    for tool_dir in sorted(tools_dir.iterdir()):
        if not tool_dir.is_dir():
            loguru.logger.info("Skipping {!r}: not a directory", tool_dir.name)
            continue

        # Hidden directories, e.g. caches of editors and linters, and caches such
        # as __pycache__
        if tool_dir.name.startswith((".", "__")):
            loguru.logger.info(
                "Skipping {!r}: hidden or cache directory", tool_dir.name
            )
            continue

        # The copy of a link would hold what it points to
        if tool_dir.is_symlink():
            loguru.logger.warning(
                "Skipping {!r}: a symbolic link is not followed", tool_dir.name
            )
            continue

        if not re.fullmatch(TOOLS_NAME_PATTERN, tool_dir.name):
            loguru.logger.error(
                "Skipping tool {!r}: the name has characters outside A-Z, a-z, 0-9, "
                "'_', '-', '.' or is longer than 128 characters",
                tool_dir.name,
            )
            continue
        # The log shows these names as the origin of records of the server
        if tool_dir.name.casefold() in (LOG_RUNNER_NAME, LOG_PROXY_NAME):
            loguru.logger.error(
                "Skipping tool {!r}: the name is taken by the server", tool_dir.name
            )
            continue

        try:
            tool_manifest: pathlib.Path = tool_dir / TOOLS_MANIFEST_FILE
            _rejectSymlink(tool_manifest)
            if not tool_manifest.is_file():
                raise FileNotFoundError(f"{TOOLS_MANIFEST_FILE} not found")

            tool_manifest_parsed: dict[str, typing.Any] = _parseManifest(tool_manifest)

            tool_file: pathlib.Path = tool_dir / TOOLS_TOOL_FILE
            _rejectSymlink(tool_file)
            if not tool_file.is_file():
                raise FileNotFoundError(f"{TOOLS_TOOL_FILE} not found")

            tool_requirements: pathlib.Path = tool_dir / TOOLS_REQUIREMENTS_FILE
            _rejectSymlink(tool_requirements)
            _rejectOutsideLinks(tool_dir)

            tools.append(
                Tool(
                    tool_id,
                    tool_dir.name,
                    tool_manifest_parsed["description"],
                    tool_manifest_parsed["parameters"],
                    tool_manifest_parsed.get("timeout"),
                    tool_requirements if tool_requirements.is_file() else None,
                    tool_file,
                    _buildLimits(tool_dir.name, tool_manifest_parsed.get("limits")),
                    tool_manifest_parsed.get("port"),
                    # A missing key and null both mean True
                    tool_manifest_parsed.get("resend") is not False,
                    _findPrograms(tool_manifest_parsed.get("programs") or []),
                )
            )
            loguru.logger.info("Found tool {!r} (id {})", tool_dir.name, tool_id)
            tool_id += 1
        except FileNotFoundError as error:
            loguru.logger.error("Skipping tool {!r}: {}", tool_dir.name, error)
        except json.JSONDecodeError as error:
            loguru.logger.error(
                "Skipping tool {!r}: {} is not valid JSON: {}",
                tool_dir.name,
                TOOLS_MANIFEST_FILE,
                error,
            )
        except (ValueError, TypeError) as error:
            loguru.logger.error(
                "Skipping tool {!r}: invalid {}: {}",
                tool_dir.name,
                TOOLS_MANIFEST_FILE,
                error,
            )
        except OSError as error:
            loguru.logger.error(
                "Skipping tool {!r}: cannot read {}: {}",
                tool_dir.name,
                TOOLS_MANIFEST_FILE,
                error,
            )
        except Exception as error:  # noqa: BLE001
            # One broken tool must not stop the others, whatever its manifest causes
            loguru.logger.error(
                "Skipping tool {!r}: checking {} failed: {!r}",
                tool_dir.name,
                TOOLS_MANIFEST_FILE,
                error,
            )

    loguru.logger.info("Found {} tool(s)", len(tools))
    return tools


def checkPortConflicts(tools: list[Tool], proxy_port: int) -> None:
    """
    Make sure no tool declares the port of the proxy and no two tools
    declare the same port.

    :param tools: The tools found by ``listTools``.
    :type tools: list[Tool]

    :param proxy_port: Port the proxy listens on.
    :type proxy_port: int

    :raises ValueError: When any port is in conflict, with every conflict
        listed.
    """

    tools_by_port: dict[int, list[str]] = {}
    tool: Tool
    for tool in tools:
        if tool.port is not None:
            tools_by_port.setdefault(tool.port, []).append(tool.name)

    conflicts: list[str] = []
    port: int
    tool_names: list[str]
    for port, tool_names in sorted(tools_by_port.items()):
        if port == proxy_port:
            conflicts.append(f"port {port} of the proxy is declared by {tool_names}")
        elif len(tool_names) > 1:
            conflicts.append(f"port {port} is declared by {tool_names}")

    if conflicts:
        raise ValueError("Conflicting tool ports:\n" + "\n".join(conflicts))


def checkToolsDirPrivate() -> None:
    """
    Make sure tool users cannot reach the original tool folders.

    :raises PermissionError: When the parent of ``TOOLS_DIR`` does not belong
        to root or other users may enter it.
    :raises OSError: When the parent cannot be read, e.g. it is missing.
    """

    parent: pathlib.Path = pathlib.Path(TOOLS_DIR).parent
    parent_stat: os.stat_result = parent.stat()
    if parent_stat.st_uid != 0 or parent_stat.st_mode & 0o077:
        raise PermissionError(
            f"{parent} must belong to root with mode 700, otherwise every tool "
            f"can read all tools in {TOOLS_DIR}"
        )


def removeOldToolCopies() -> None:
    """
    Remove the copies of the tools from the previous start, also of tools that
    are gone from ``TOOLS_DIR``.

    :raises OSError: When a copy cannot be removed.
    """

    code_dir: pathlib.Path = pathlib.Path(TOOLS_CODE_DIR)
    if code_dir.exists():
        # rmtree removes symbolic links without following them
        shutil.rmtree(code_dir)


def copyToolCode(tool: Tool, user_name: str) -> pathlib.Path:
    """
    Copy a tool to a folder that its user can read but not change.

    :param tool: The tool to copy.
    :type tool: Tool

    :param user_name: The tool user, also the name of its folder in
        ``TOOLS_CODE_DIR``.
    :type user_name: str

    :return: Folder of the copy, named after the tool.
    :rtype: pathlib.Path

    :raises OSError: When the tool cannot be copied or the folder cannot be
        given its owner and mode, ``chmod`` included.
    :raises LookupError: When the group of the tool user does not exist.
    """

    user_dir: pathlib.Path = pathlib.Path(TOOLS_CODE_DIR) / user_name
    # A copy from the previous start may be outdated
    if user_dir.exists():
        shutil.rmtree(user_dir)

    user_dir.mkdir(parents=True)
    shutil.chown(user_dir, user="root", group=user_name)
    user_dir.chmod(TOOLS_CODE_DIR_MODE)

    code_dir: pathlib.Path = user_dir / tool.name
    shutil.copytree(
        tool.tool_file_path.parent,
        code_dir,
        symlinks=True,
        ignore=_ignoreInToolCopy,
    )
    # copytree keeps the modes from the host, which may hide files from the group
    # or carry setuid and setgid bits. Folders keep setgid unless it is removed
    result: subprocess.CompletedProcess[str] = subprocess.run(
        ["chmod", "-R", "u=rwX,go=rX,u-s,g-s", str(code_dir)],
        check=False,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if result.returncode != 0:
        # The message of chmod names the file, the exit code alone says nothing
        raise OSError(
            f"chmod exited with code {result.returncode}: {result.stderr.strip()}"
        )

    loguru.logger.info("Copied tool {!r} to {}", tool.name, code_dir)
    return code_dir


def hashToolCode(code_dir: pathlib.Path) -> str:
    """
    Hash the code of a tool: every ``.py`` file and ``requirements.txt``.

    :param code_dir: Folder of the copy, from ``copyToolCode``.
    :type code_dir: pathlib.Path

    :return: SHA-256 of the paths and contents of the files, in hex.
    :rtype: str

    :raises OSError: When a file cannot be read.
    """

    code_files: list[pathlib.Path] = list(code_dir.rglob("*.py"))
    requirements_path: pathlib.Path = code_dir / TOOLS_REQUIREMENTS_FILE
    if requirements_path.is_file():
        code_files.append(requirements_path)

    digest: hashlib._Hash = hashlib.sha256()
    code_file: pathlib.Path
    # Sorted, so the order of the folder listing does not change the hash
    for code_file in sorted(code_files):
        content: bytes = code_file.read_bytes()
        # The path and the length too, so a renamed or a moved file counts as a change
        digest.update(code_file.relative_to(code_dir).as_posix().encode("utf-8"))
        digest.update(b"\0" + str(len(content)).encode("ascii") + b"\0")
        digest.update(content)
    return digest.hexdigest()
