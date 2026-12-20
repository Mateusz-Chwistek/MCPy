import json
import os
import pathlib
import re
import shutil
import tempfile
import typing

import loguru

from .constants import (
    DEPENDENCIES_CACHE_DIR,
    DEPENDENCIES_DIR,
    TOOLS_DATA_DIR,
    USERS_MIN_UID,
    USERS_NAME_PREFIX,
    USERS_REGISTRY_FILE,
)

#################### User folders ####################

# Name of a folder that belongs to a tool user, e.g. mcpy_100001
_USER_DIR_REGEX: re.Pattern[str] = re.compile(rf"^{re.escape(USERS_NAME_PREFIX)}(\d+)$")

# Folders that hold one subfolder per tool user
_USER_DIR_PARENTS: tuple[str, ...] = (
    TOOLS_DATA_DIR,
    DEPENDENCIES_DIR,
    DEPENDENCIES_CACHE_DIR,
)


class RegistryEntry(typing.TypedDict):
    """
    What the registry keeps about one tool.
    """

    uid: int
    # Hash of the code at the last start, None until the first one
    code_hash: str | None


def _toEntry(value: typing.Any) -> RegistryEntry | None:
    """
    Turn one value of the registry file into an entry.

    :param value: The value of a tool in the file.
    :type value: Any

    :return: The entry, or ``None`` when the value is not a valid entry.
    :rtype: RegistryEntry | None
    """

    # Registries written before code hashes map tool names to UIDs only.
    # type() instead of isinstance(), because bool is a subclass of int
    if type(value) is int:
        return {"uid": value, "code_hash": None}

    if (
        isinstance(value, dict)
        and set(value) == {"uid", "code_hash"}
        and type(value["uid"]) is int
        and (value["code_hash"] is None or isinstance(value["code_hash"], str))
    ):
        return {"uid": value["uid"], "code_hash": value["code_hash"]}
    return None


def _loadRegistry() -> dict[str, RegistryEntry]:
    """
    Read the registry of tools from ``USERS_REGISTRY_FILE``.

    A missing file means an empty registry, a broken one is an error.

    :return: The registry, tool names mapped to their entries.
    :rtype: dict[str, RegistryEntry]

    :raises OSError: When the file exists but cannot be read.
    :raises ValueError: When the file is not valid JSON, holds an entry that
        is not valid or gives one UID to several tools.
    """

    registry_path: pathlib.Path = pathlib.Path(USERS_REGISTRY_FILE)
    if not registry_path.is_file():
        return {}

    try:
        # utf-8-sig also reads a file that starts with a BOM, e.g. after a manual fix
        registry: typing.Any = json.loads(registry_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as error:
        loguru.logger.error("Registry {} is not valid JSON: {}", registry_path, error)
        raise

    if not isinstance(registry, dict):
        loguru.logger.error("Registry {} must map tool names to entries", registry_path)
        # ValueError like every other broken registry, which is what callers catch
        raise ValueError(  # noqa: TRY004
            f"Registry {registry_path} must map tool names to entries"
        )

    entries: dict[str, RegistryEntry] = {}
    tool_name: str
    value: typing.Any
    for tool_name, value in registry.items():
        entry: RegistryEntry | None = _toEntry(value)
        if entry is None:
            message: str = (
                f"Registry {registry_path} has an invalid entry for tool "
                f"{tool_name!r}, expected a UID and a code hash"
            )
            loguru.logger.error("{}", message)
            raise ValueError(message)
        entries[tool_name] = entry

    # Tools with one UID would share their user, folders and socket
    tools_by_uid: dict[int, list[str]] = {}
    for tool_name, entry in entries.items():
        tools_by_uid.setdefault(entry["uid"], []).append(tool_name)
    shared: list[str] = [
        f"UID {uid} is given to {', '.join(repr(name) for name in names)}"
        for uid, names in tools_by_uid.items()
        if len(names) > 1
    ]
    if shared:
        message = (
            f"Registry {registry_path} gives one UID to several tools: "
            f"{'; '.join(shared)}. Fix the file by hand, no UID may belong to "
            "two tools"
        )
        loguru.logger.error("{}", message)
        raise ValueError(message)

    return entries


def _saveRegistry(registry: dict[str, RegistryEntry]) -> None:
    """
    Write the registry atomically, so a crash never leaves a half-written file.

    :param registry: Tool names mapped to their entries.
    :type registry: dict[str, RegistryEntry]

    :raises OSError: When the file cannot be written.
    """

    registry_path: pathlib.Path = pathlib.Path(USERS_REGISTRY_FILE)
    registry_path.parent.mkdir(parents=True, exist_ok=True)

    # NamedTemporaryFile creates the file with mode 600, readable by root only
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=registry_path.parent,
        prefix=f".{registry_path.name}.",
        delete=False,
    ) as temporary_file:
        try:
            json.dump(registry, temporary_file, indent=4, ensure_ascii=False)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        except BaseException:
            os.unlink(temporary_file.name)
            raise

    try:
        os.replace(temporary_file.name, registry_path)
    except BaseException:
        os.unlink(temporary_file.name)
        raise

    # The rename lives in the folder, which is flushed on its own. A lost entry would
    # make checkRegistry start a new registry for every tool
    folder_fd: int = os.open(registry_path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(folder_fd)
    finally:
        os.close(folder_fd)


def _findMaxRegistryUid() -> int:
    """
    Return the highest UID in the registry.

    :return: The highest UID, or ``USERS_MIN_UID`` when the registry is
        empty or missing.
    :rtype: int

    :raises OSError: When the registry cannot be read.
    :raises ValueError: When the registry is broken.
    """

    return max(
        (entry["uid"] for entry in _loadRegistry().values()), default=USERS_MIN_UID
    )


def findToolUid(tool_name: str) -> int | None:
    """
    Look up the UID assigned to a tool.

    :param tool_name: Name of the tool (its folder name).
    :type tool_name: str

    :return: The UID of the tool, or ``None`` when it has none yet.
    :rtype: int | None

    :raises OSError: When the registry cannot be read.
    :raises ValueError: When the registry is broken.
    """

    entry: RegistryEntry | None = _loadRegistry().get(tool_name)
    return None if entry is None else entry["uid"]


def addToolUid(tool_name: str, uid: int) -> None:
    """
    Assign a UID to a tool and save the registry.

    :param tool_name: Name of the tool (its folder name).
    :type tool_name: str

    :param uid: UID to assign.
    :type uid: int

    :raises ValueError: When the tool already has a UID, the UID already
        belongs to another tool, or the registry is broken.
    :raises OSError: When the registry cannot be read or written.
    """

    registry: dict[str, RegistryEntry] = _loadRegistry()

    if tool_name in registry:
        raise ValueError(
            f"Tool {tool_name!r} already has UID {registry[tool_name]['uid']} in "
            "the registry"
        )

    # Two tools with one UID would share their user, packages and data
    owner: str | None = next(
        (name for name, entry in registry.items() if entry["uid"] == uid), None
    )
    if owner is not None:
        raise ValueError(f"UID {uid} already belongs to tool {owner!r}")

    # The hash is set by updateCodeHash, right after the code is copied
    registry[tool_name] = {"uid": uid, "code_hash": None}
    _saveRegistry(registry)
    loguru.logger.info("Registered tool {!r} with UID {}", tool_name, uid)


def updateCodeHash(tool_name: str, code_hash: str) -> None:
    """
    Save the hash of the code of a tool, with a warning when it changed since
    the last start.

    The tool keeps its UID and data either way. The warning is logged once per
    change, because the new hash replaces the old one.

    :param tool_name: Name of the tool, already in the registry.
    :type tool_name: str

    :param code_hash: Hash of its code, from ``hashToolCode``.
    :type code_hash: str

    :raises KeyError: When the tool is not in the registry.
    :raises OSError: When the registry cannot be read or written.
    :raises ValueError: When the registry is broken.
    """

    registry: dict[str, RegistryEntry] = _loadRegistry()
    entry: RegistryEntry = registry[tool_name]
    if entry["code_hash"] == code_hash:
        return

    # A new tool, or a registry from before code hashes, has nothing to compare
    if entry["code_hash"] is not None:
        loguru.logger.warning(
            "Code of tool {!r} changed since the last start, it keeps its data",
            tool_name,
        )
    entry["code_hash"] = code_hash
    _saveRegistry(registry)


def _findUserDirs(parent: pathlib.Path) -> dict[int, pathlib.Path]:
    """
    Find the folders of tool users in one parent folder.

    :param parent: Folder with one subfolder per tool user.
    :type parent: pathlib.Path

    :return: UIDs mapped to their folders, empty when ``parent`` is missing.
    :rtype: dict[int, pathlib.Path]

    :raises OSError: When the folder cannot be listed.
    """

    if not parent.is_dir():
        return {}

    user_dirs: dict[int, pathlib.Path] = {}
    entry: pathlib.Path
    for entry in parent.iterdir():
        match: re.Match[str] | None = _USER_DIR_REGEX.match(entry.name)
        if match is not None and entry.is_dir() and not entry.is_symlink():
            user_dirs[int(match.group(1))] = entry
    return user_dirs


def _findMaxDirUid() -> int | None:
    """
    Return the highest UID that has a data folder, packages or uv cache.

    :return: The highest UID found, or ``None`` when no tool has a folder.
    :rtype: int | None

    :raises OSError: When a folder cannot be listed.
    """

    return max(
        (
            uid
            for parent in _USER_DIR_PARENTS
            for uid in _findUserDirs(pathlib.Path(parent))
        ),
        default=None,
    )


def checkRegistry() -> None:
    """
    Start a new registry when it no longer matches the folders of the tools.

    Data folders are kept.

    :raises OSError: When a folder cannot be listed or deleted, or the
        registry cannot be read or written.
    :raises ValueError: When the registry is broken.
    """

    max_dir_uid: int | None = _findMaxDirUid()
    if max_dir_uid is None:
        return

    registry_path: pathlib.Path = pathlib.Path(USERS_REGISTRY_FILE)
    if not registry_path.is_file():
        loguru.logger.warning(
            "Registry {} is missing, but tool folders exist", registry_path
        )
    else:
        registry: dict[str, RegistryEntry] = _loadRegistry()
        # Nothing to start over, the folders are left over from an earlier reset
        if not registry:
            return
        max_registry_uid: int = max(entry["uid"] for entry in registry.values())
        if max_dir_uid <= max_registry_uid:
            return
        loguru.logger.warning(
            "Registry {} ends at UID {}, but tool folders go up to UID {}",
            registry_path,
            max_registry_uid,
            max_dir_uid,
        )
    loguru.logger.warning(
        "Starting a new registry; data of the old tools stays in {} for "
        "manual recovery",
        TOOLS_DATA_DIR,
    )

    parent: str
    for parent in (DEPENDENCIES_DIR, DEPENDENCIES_CACHE_DIR):
        user_dir: pathlib.Path
        for user_dir in _findUserDirs(pathlib.Path(parent)).values():
            loguru.logger.info("Deleting {}", user_dir)
            # rmtree removes symbolic links without following them
            shutil.rmtree(user_dir)

    _saveRegistry({})


def getMaxToolUid() -> int:
    """
    Return the highest UID in use, in the registry or by tool folders.

    :return: The highest UID in use, or ``USERS_MIN_UID`` when there is
        none.
    :rtype: int

    :raises OSError: When the registry or a folder cannot be read.
    :raises ValueError: When the registry is broken.
    """

    max_registry_uid: int = _findMaxRegistryUid()
    max_dir_uid: int | None = _findMaxDirUid()
    if max_dir_uid is None:
        return max_registry_uid
    return max(max_registry_uid, max_dir_uid)
