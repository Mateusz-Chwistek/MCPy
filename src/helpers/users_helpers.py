import contextlib
import grp
import pathlib
import pwd
import shutil
import subprocess

import loguru

from .constants import USERS_MAX_UID, USERS_MIN_UID, USERS_NAME_PREFIX


def _addGroup(uid: int, user_name: str) -> None:
    """
    Create the system group of a tool user with ``groupadd``.

    :param uid: UID of the tool user, also the GID of the group.
    :type uid: int

    :param user_name: Name of the tool user, also the name of the group.
    :type user_name: str

    :raises OSError: When ``groupadd`` cannot be started.
    :raises CalledProcessError: When ``groupadd`` fails, e.g. because the
        GID is already taken.
    """

    # Explicit GID equal to UID, so neither ID collides with anything on the host
    command: list[str] = ["groupadd", "--system", "--gid", str(uid), user_name]
    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        loguru.logger.error(
            "Command {!r} exited with code {}: {}",
            command,
            error.returncode,
            error.stderr.strip(),
        )
        raise


def _addUser(uid: int, user_name: str) -> None:
    """
    Create a locked system user in the group of the same name with
    ``useradd``.

    :param uid: UID of the user, also the GID of its group.
    :type uid: int

    :param user_name: Name of the user and of its group.
    :type user_name: str

    :raises OSError: When ``useradd`` cannot be started.
    :raises CalledProcessError: When ``useradd`` fails, e.g. because the UID
        is already taken.
    """

    command: list[str] = [
        "useradd",
        "--system",
        "--uid",
        str(uid),
        "--gid",
        str(uid),
        # Avoids a huge sparse /var/log/lastlog in the container for high UIDs
        "--no-log-init",
        "--no-create-home",
        "--home-dir",
        "/nonexistent",
        "--shell",
        "/usr/sbin/nologin",
        user_name,
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        loguru.logger.error(
            "Command {!r} exited with code {}: {}",
            command,
            error.returncode,
            error.stderr.strip(),
        )
        raise


def _deleteGroup(user_name: str) -> None:
    """
    Remove the group of a tool user with ``groupdel``.

    :param user_name: Name of the tool user, also the name of the group.
    :type user_name: str

    :raises OSError: When ``groupdel`` cannot be started.
    :raises CalledProcessError: When ``groupdel`` fails.
    """

    command: list[str] = ["groupdel", user_name]
    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        loguru.logger.error(
            "Command {!r} exited with code {}: {}",
            command,
            error.returncode,
            error.stderr.strip(),
        )
        raise


def createToolUser(uid: int) -> str:
    """
    Create a locked system user and a group named after the UID.

    An existing user or leftover group with matching ids is reused.

    :param uid: UID of the new user, also the GID of its group.
    :type uid: int

    :return: Name of the created or already existing user.
    :rtype: str

    :raises ValueError: When ``uid`` is outside ``USERS_MIN_UID`` -
        ``USERS_MAX_UID``, or the user or its group already exists with a
        different UID or GID.
    :raises OSError: When ``groupadd`` or ``useradd`` cannot be started.
    :raises CalledProcessError: When ``groupadd`` or ``useradd`` fails, e.g.
        because the UID or GID is already taken.
    """

    if not USERS_MIN_UID <= uid <= USERS_MAX_UID:
        raise ValueError(
            f"UID must be between {USERS_MIN_UID} and {USERS_MAX_UID}, got {uid}"
        )

    user_name: str = f"{USERS_NAME_PREFIX}{uid}"

    try:
        existing_uid: int = pwd.getpwnam(user_name).pw_uid
    except KeyError:
        pass
    else:
        if existing_uid != uid:
            raise ValueError(
                f"User {user_name!r} already exists with UID {existing_uid}, "
                f"expected {uid}"
            )
        loguru.logger.debug("User {!r} already exists", user_name)
        return user_name

    # Only a group created here may be removed when useradd fails
    group_created: bool = False
    try:
        existing_gid: int = grp.getgrnam(user_name).gr_gid
    except KeyError:
        _addGroup(uid, user_name)
        group_created = True
    else:
        if existing_gid != uid:
            raise ValueError(
                f"Group {user_name!r} already exists with GID {existing_gid}, "
                f"expected {uid}"
            )
        loguru.logger.warning(
            "Reusing group {!r} left over without its user", user_name
        )

    try:
        _addUser(uid, user_name)
    except subprocess.CalledProcessError:
        if group_created:
            # A failed groupdel must not hide the useradd error raised below,
            # and _deleteGroup has already logged it
            with contextlib.suppress(subprocess.CalledProcessError):
                _deleteGroup(user_name)
        raise

    # No password is set on purpose: the account stays locked ("!" in /etc/shadow)
    loguru.logger.info("Created user {!r}", user_name)
    return user_name


def createUserDir(path: pathlib.Path, user_name: str, mode: int) -> None:
    """
    Create a folder owned by a tool user if missing and set its mode.

    Files already inside keep their owner and mode.

    :param path: Folder to create.
    :type path: pathlib.Path

    :param user_name: Tool user that owns the folder, its group too.
    :type user_name: str

    :param mode: Permission bits of the folder, e.g. ``0o700``.
    :type mode: int

    :raises OSError: When the folder cannot be created or given its owner
        and mode.
    :raises LookupError: When the user or its group does not exist.
    """

    path.mkdir(parents=True, exist_ok=True)
    shutil.chown(path, user=user_name, group=user_name)
    path.chmod(mode)


def createDataDir(path: pathlib.Path, user_name: str, mode: int) -> None:
    """
    Create the data folder of a tool if missing, owned by ``root`` with the
    group of the tool, and set its mode.

    The tool does not own the folder, so it cannot change its mode. Files
    already inside keep their owner and mode.

    :param path: Folder to create.
    :type path: pathlib.Path

    :param user_name: Tool user whose group gets the folder.
    :type user_name: str

    :param mode: Permission bits of the folder, e.g. ``0o770``.
    :type mode: int

    :raises OSError: When the path is a symbolic link, or the folder cannot be
        created or given its owner and mode.
    :raises LookupError: When the group does not exist.
    """

    # chown and chmod would follow a link a tool left here and give it the target
    if path.is_symlink():
        raise OSError(f"{path} is a symbolic link, refusing to use it")
    path.mkdir(parents=True, exist_ok=True)
    shutil.chown(path, user="root", group=user_name)
    path.chmod(mode)
