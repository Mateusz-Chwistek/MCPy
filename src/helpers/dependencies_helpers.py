import os
import pathlib
import pwd
import shutil
import signal
import subprocess
import sys
import threading
import time
import typing

import loguru

from .constants import (
    DEPENDENCIES_CACHE_DIR,
    DEPENDENCIES_COMMAND_TIMEOUT,
    DEPENDENCIES_CONSTRAINTS_FILE,
    DEPENDENCIES_DIR_MODE,
    DEPENDENCIES_INSTALL_TIMEOUT,
    DEPENDENCIES_MAX_PROCESSES,
    DEPENDENCIES_ORPHAN_CHECK_INTERVAL,
    DEPENDENCIES_OUTPUT_TAIL,
    DEPENDENCIES_OUTPUT_WAIT,
    DEPENDENCIES_PACKAGES_MODE,
    TOOLS_ENVIRONMENT,
)
from .users_helpers import createUserDir

#################### Cleanup ####################

# Kills every process of the user it runs as, except itself
_KILL_ALL_CODE: str = (
    "import contextlib, os, signal\n"
    "with contextlib.suppress(ProcessLookupError):\n"
    "    os.kill(-1, signal.SIGKILL)\n"
)


def _getUvEnvironment(cache_dir: pathlib.Path) -> dict[str, str]:
    """
    Build the environment of a ``uv`` command run as a tool user.

    :param cache_dir: The temporary uv cache of the install.
    :type cache_dir: pathlib.Path

    :return: ``TOOLS_ENVIRONMENT`` with the uv settings added.
    :rtype: dict[str, str]
    """

    return TOOLS_ENVIRONMENT | {
        # The tool user has no home, and build code may write there
        "HOME": str(cache_dir),
        "UV_CACHE_DIR": str(cache_dir),
        # /tmp is closed to tool users, builds of packages go here instead
        "TMPDIR": str(cache_dir),
        # Ignores any uv.toml or pyproject.toml around the working directory
        "UV_NO_CONFIG": "1",
    }


def _runCommand(
    command: list[str],
    timeout: int,
    user_name: str | None = None,
    environment: dict[str, str] | None = None,
) -> None:
    """
    Run a command, as root or as a tool user, and log why it failed.

    :param command: The command as an argument list.
    :type command: list[str]

    :param timeout: Seconds the command may run.
    :type timeout: int

    :param user_name: Tool user the command runs as, ``None`` for root.
    :type user_name: str | None

    :param environment: Environment of the command, ``None`` for the one of
        the runner.
    :type environment: dict[str, str] | None

    :raises OSError: When the command cannot be started, e.g. it is missing.
    :raises LookupError: When the user does not exist.
    :raises TimeoutExpired: When the command runs longer than ``timeout``.
    :raises CalledProcessError: When the command exits with a non-zero code.
    """

    try:
        subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
            env=environment,
            user=user_name,
            group=user_name,
            # Without it a command run as a tool user would keep the
            # supplementary groups of root
            extra_groups=None if user_name is None else [],
        )
    except subprocess.CalledProcessError as error:
        # repr, because the output may name files the tool user created
        loguru.logger.error(
            "Command {!r} exited with code {}: {!r}",
            command,
            error.returncode,
            error.stderr.strip(),
        )
        raise
    except subprocess.TimeoutExpired:
        loguru.logger.error("Command {!r} timed out after {} s", command, timeout)
        raise
    except OSError as error:
        loguru.logger.error("Command {!r} could not be started: {}", command, error)
        raise


def _readTail(stream: typing.IO[bytes], tail: bytearray) -> None:
    """
    Read a stream to its end and keep only its last bytes.

    :param stream: The stream to read, e.g. ``stderr`` of a process.
    :type stream: IO[bytes]

    :param tail: Filled with the last bytes of the stream.
    :type tail: bytearray
    """

    chunk: bytes
    while chunk := stream.read(DEPENDENCIES_OUTPUT_TAIL):
        tail += chunk
        del tail[:-DEPENDENCIES_OUTPUT_TAIL]


def _killUserProcesses(user_name: str) -> None:
    """
    Kill every process of a tool user.

    Only for a tool that is not started.

    :param user_name: The tool user.
    :type user_name: str

    :raises OSError: When the interpreter cannot be started.
    :raises LookupError: When the user does not exist.
    :raises TimeoutExpired: When the command runs longer than
        ``DEPENDENCIES_COMMAND_TIMEOUT``.
    :raises CalledProcessError: When the command fails.
    """

    _runCommand(
        [sys.executable, "-I", "-c", _KILL_ALL_CODE],
        DEPENDENCIES_COMMAND_TIMEOUT,
        user_name,
        # Not the environment of the runner, which a process of the tool user
        # could read while this one runs
        TOOLS_ENVIRONMENT,
    )


def _killOrphans(uid: int) -> None:
    """
    Kill the processes of a tool user that left the process tree of ``uv``.

    :param uid: UID of the tool user.
    :type uid: int
    """

    killed_count: int = 0
    entry: pathlib.Path
    for entry in pathlib.Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # Opened before the checks, so a PID reused in between is never hit
            pidfd: int = os.pidfd_open(int(entry.name))
        except OSError:
            # The process has ended already
            continue
        try:
            status: str = (entry / "status").read_text()
            fields: dict[str, str] = dict(
                line.split(":", 1) for line in status.splitlines() if ":" in line
            )
            real_uid: int = int(fields["Uid"].split()[0])
            parent_pid: int = int(fields["PPid"])
            # A zombie has ended already and waits for PID 1 to collect it
            is_zombie: bool = fields["State"].strip().startswith("Z")
            if real_uid == uid and parent_pid == 1 and not is_zombie:
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                killed_count += 1
        except (OSError, KeyError, ValueError):
            # The process ended while it was checked
            pass
        finally:
            os.close(pidfd)

    # One line per check, so build code cannot flood the log with orphans
    if killed_count:
        loguru.logger.warning(
            "Killed {} process(es) of UID {} left behind during an install",
            killed_count,
            uid,
        )


def _runUv(
    command: list[str], user_name: str, cache_dir: pathlib.Path, work_dir: pathlib.Path
) -> None:
    """
    Run a ``uv`` command as a tool user, then kill every process of that user.

    The output is logged only when the command fails.

    :param command: The ``uv`` command as an argument list.
    :type command: list[str]

    :param user_name: Tool user the command runs as.
    :type user_name: str

    :param cache_dir: The temporary uv cache of the install.
    :type cache_dir: pathlib.Path

    :param work_dir: Working directory of ``uv``, which resolves relative paths
        in the requirements against it.
    :type work_dir: pathlib.Path

    :raises OSError: When ``uv`` cannot be started or the processes cannot
        be killed.
    :raises LookupError: When the user does not exist.
    :raises TimeoutExpired: When ``uv`` runs longer than
        ``DEPENDENCIES_INSTALL_TIMEOUT``.
    :raises CalledProcessError: When ``uv`` exits with a non-zero code or
        the processes cannot be killed.
    """

    try:
        process: subprocess.Popen[bytes] = subprocess.Popen(
            # Soft and hard limit alike, so the build code cannot raise it again
            ["prlimit", f"--nproc={DEPENDENCIES_MAX_PROCESSES}", "--", *command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            # uv writes its progress and errors to stderr
            stderr=subprocess.PIPE,
            env=_getUvEnvironment(cache_dir),
            cwd=work_dir,
            user=user_name,
            group=user_name,
            # Without it the command would keep the supplementary groups of root
            extra_groups=[],
            # Ctrl+C in the terminal of the runner does not reach it
            start_new_session=True,
        )
    except OSError as error:
        loguru.logger.error("Command {!r} could not be started: {}", command, error)
        raise

    output: bytearray = bytearray()
    reader: threading.Thread = threading.Thread(
        target=_readTail,
        args=(process.stderr, output),
        name=f"uv-{user_name}",
        # Does not keep the runner alive should the pipe never close
        daemon=True,
    )
    reader.start()

    # A process that left the tree of uv may hold a pipe uv reads from, and uv
    # would wait for it until the timeout
    uid: int = pwd.getpwnam(user_name).pw_uid
    deadline: float = time.monotonic() + DEPENDENCIES_INSTALL_TIMEOUT
    is_timed_out: bool = False
    while True:
        try:
            process.wait(DEPENDENCIES_ORPHAN_CHECK_INTERVAL)
            break
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                is_timed_out = True
                break
            _killOrphans(uid)

    # Also closes any pipe held in the background, so the reader ends
    _killUserProcesses(user_name)
    process.wait()
    reader.join(DEPENDENCIES_OUTPUT_WAIT)

    # Logged with repr, so the build code of a package cannot add fake lines to the log
    output_text: str = output.decode("utf-8", errors="replace").strip()
    if is_timed_out:
        loguru.logger.error(
            "Command {!r} timed out after {} s: {!r}",
            command,
            DEPENDENCIES_INSTALL_TIMEOUT,
            output_text,
        )
        raise subprocess.TimeoutExpired(command, DEPENDENCIES_INSTALL_TIMEOUT)
    if process.returncode != 0:
        loguru.logger.error(
            "Command {!r} exited with code {}: {!r}",
            command,
            process.returncode,
            output_text,
        )
        raise subprocess.CalledProcessError(process.returncode, command)


def _unlockPackages(packages_dir: pathlib.Path, user_name: str) -> None:
    """
    Give the packages folder of a tool and everything in it to the tool
    user, so ``uv`` can change it.

    :param packages_dir: Folder of the packages of the tool.
    :type packages_dir: pathlib.Path

    :param user_name: The tool user, its group too.
    :type user_name: str

    :raises OSError: When ``chown`` cannot be started.
    :raises TimeoutExpired: When ``chown`` runs longer than
        ``DEPENDENCIES_COMMAND_TIMEOUT``.
    :raises CalledProcessError: When ``chown`` fails.
    """

    _runCommand(
        ["chown", "-R", f"{user_name}:{user_name}", str(packages_dir)],
        DEPENDENCIES_COMMAND_TIMEOUT,
    )


def _lockPackages(packages_dir: pathlib.Path, user_name: str) -> None:
    """
    Give the packages of a tool to root, so the tool can read but not change them.

    :param packages_dir: Folder of the packages of the tool.
    :type packages_dir: pathlib.Path

    :param user_name: The tool user, whose group keeps read access.
    :type user_name: str

    :raises OSError: When ``chown`` or ``chmod`` cannot be started.
    :raises TimeoutExpired: When a command runs longer than
        ``DEPENDENCIES_COMMAND_TIMEOUT``.
    :raises CalledProcessError: When ``chown`` or ``chmod`` fails.
    """

    # chown -R and chmod -R do not follow symbolic links
    _runCommand(
        ["chown", "-R", f"root:{user_name}", str(packages_dir)],
        DEPENDENCIES_COMMAND_TIMEOUT,
    )
    _runCommand(
        ["chmod", "-R", DEPENDENCIES_PACKAGES_MODE, str(packages_dir)],
        DEPENDENCIES_COMMAND_TIMEOUT,
    )


def installToolDependencies(
    user_name: str,
    packages_dir: pathlib.Path,
    requirements_path: pathlib.Path | None,
    rebuild: bool = False,
) -> None:
    """
    Install the requirements of a tool into its packages folder as the tool user,
    then lock the folder.

    A tool without requirements is skipped.

    :param user_name: Name of the tool user, also the name of its cache.
    :type user_name: str

    :param packages_dir: Folder of the packages of the tool.
    :type packages_dir: pathlib.Path

    :param requirements_path: Path to the ``requirements.txt`` of the tool,
        or ``None`` when the tool has no dependencies.
    :type requirements_path: pathlib.Path | None

    :param rebuild: Delete the existing packages first and install them from
        scratch.
    :type rebuild: bool

    :raises OSError: When a folder cannot be prepared or a command cannot be
        started.
    :raises LookupError: When the tool user does not exist.
    :raises TimeoutExpired: When a command runs longer than its timeout.
    :raises CalledProcessError: When a command exits with a non-zero code.
    """

    if rebuild and packages_dir.is_dir():
        loguru.logger.info("Deleting packages {} to rebuild them", packages_dir)
        # rmtree removes symbolic links without following them
        shutil.rmtree(packages_dir)

    if requirements_path is None:
        return

    cache_dir: pathlib.Path = pathlib.Path(DEPENDENCIES_CACHE_DIR) / user_name
    # Left over by an install that was cut short, its files may be planted
    if cache_dir.exists():
        shutil.rmtree(cache_dir)

    # The tool user cannot create folders next to the ones of other tools
    createUserDir(cache_dir, user_name, DEPENDENCIES_DIR_MODE)
    createUserDir(packages_dir, user_name, DEPENDENCIES_DIR_MODE)

    command: list[str] = [
        "uv",
        "pip",
        "install",
        # The interpreter the wrapper runs on, so the packages fit it
        "--python",
        sys.executable,
        "--target",
        str(packages_dir),
        # Packages shared with the server get its versions
        "--constraint",
        DEPENDENCIES_CONSTRAINTS_FILE,
        "-r",
        str(requirements_path),
    ]
    try:
        _unlockPackages(packages_dir, user_name)
        loguru.logger.info("Installing {} into {}", requirements_path, packages_dir)
        # The folder of the requirements, so a path like ./helpers means the same
        # as for pip run next to the file
        _runUv(command, user_name, cache_dir, requirements_path.parent)
    finally:
        # Also after a failed install, so the tool cannot change its packages
        shutil.rmtree(cache_dir)
        _lockPackages(packages_dir, user_name)
