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


def _loadRegistry() -> dict[str, int]:
    """
    Read the ``tool name`` -> ``UID`` registry from ``USERS_REGISTRY_FILE``.

    A missing file means an empty registry, a broken one is an error.

    :return: The registry, tool names mapped to UIDs.
    :rtype: dict[str, int]

    :raises OSError: When the file exists but cannot be read.
    :raises ValueError: When the file is not valid JSON, does not map
        strings to integers or gives one UID to several tools.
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

    # type() instead of isinstance(), because bool is a subclass of int
    if not isinstance(registry, dict) or not all(
        isinstance(tool_name, str) and type(uid) is int
        for tool_name, uid in registry.items()
    ):
        loguru.logger.error("Registry {} must map tool names to UIDs", registry_path)
        raise ValueError(f"Registry {registry_path} must map tool names to UIDs")

    # Tools with one UID would share their user, folders and socket
    tools_by_uid: dict[int, list[str]] = {}
    tool_name: str
    uid: int
    for tool_name, uid in registry.items():
        tools_by_uid.setdefault(uid, []).append(tool_name)
    shared: list[str] = [
        f"UID {uid} is given to {', '.join(repr(name) for name in names)}"
        for uid, names in tools_by_uid.items()
        if len(names) > 1
    ]
    if shared:
        message: str = (
            f"Registry {registry_path} gives one UID to several tools: "
            f"{'; '.join(shared)}. Fix the file by hand, no UID may belong to "
            "two tools"
        )
        loguru.logger.error("{}", message)
        raise ValueError(message)

    return registry


def _saveRegistry(registry: dict[str, int]) -> None:
    """
    Write the registry atomically, so a crash never leaves a half-written file.

    :param registry: Tool names mapped to UIDs.
    :type registry: dict[str, int]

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

    return max(_loadRegistry().values(), default=USERS_MIN_UID)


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

    return _loadRegistry().get(tool_name)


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

    registry: dict[str, int] = _loadRegistry()

    if tool_name in registry:
        raise ValueError(
            f"Tool {tool_name!r} already has UID {registry[tool_name]} in the registry"
        )

    # Two tools with one UID would share their user, packages and data
    owner: str | None = next(
        (name for name, owner_uid in registry.items() if owner_uid == uid), None
    )
    if owner is not None:
        raise ValueError(f"UID {uid} already belongs to tool {owner!r}")

    registry[tool_name] = uid
    _saveRegistry(registry)
    loguru.logger.info("Registered tool {!r} with UID {}", tool_name, uid)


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
        registry: dict[str, int] = _loadRegistry()
        # Nothing to start over, the folders are left over from an earlier reset
        if not registry:
            return
        max_registry_uid: int = max(registry.values())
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
