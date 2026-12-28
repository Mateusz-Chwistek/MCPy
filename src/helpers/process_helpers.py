import collections.abc
import contextlib
import os
import pathlib
import re
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import typing

import loguru

from .constants import (
    LOG_ANSI_ESCAPE_PATTERN,
    LOG_ORIGIN_PATTERN,
    TOOLS_DATA_DIR,
    TOOLS_DATA_DIR_MODE,
    TOOLS_DATA_HOLDER_MODE,
    TOOLS_DATA_SUBDIR,
    TOOLS_ENVIRONMENT,
    WRAPPER_FILE,
    WRAPPER_LOG_BUDGET,
    WRAPPER_LOG_MIN_LINE_SIZE,
    WRAPPER_LOG_SEPARATOR,
    WRAPPER_LOG_WINDOW,
    WRAPPER_MAX_LINE_LENGTH,
    WRAPPER_MAX_RESTARTS,
    WRAPPER_READY_MARKER,
    WRAPPER_READY_TIMEOUT,
    WRAPPER_STABLE_TIME,
    WRAPPER_STOP_TIMEOUT,
)
from .dependencies_helpers import killUserProcesses
from .restart_helpers import RestartCounter
from .tools_meta import ToolMeta
from .users_helpers import createDataDir

#################### Wrapper ####################

# Folder of MCPy_runner.py and MCPy_tool.py, one level above this package
_SERVER_CODE_DIR: pathlib.Path = pathlib.Path(__file__).resolve().parent.parent

_WRAPPER_PATH: pathlib.Path = _SERVER_CODE_DIR / WRAPPER_FILE

# Paths named in the error about writable server code, the rest are only counted
_WRITABLE_PATHS_LISTED: int = 5

#################### Tool output ####################

# Terminal color codes, removed from a line before it is logged
_ANSI_ESCAPE_REGEX: re.Pattern[str] = re.compile(LOG_ANSI_ESCAPE_PATTERN)

# Origin of a record, a record with any other is logged with the tool name only
_ORIGIN_REGEX: re.Pattern[str] = re.compile(LOG_ORIGIN_PATTERN)

# One escape written by writeMessage in MCPy_common.py, \\ or \n
_MESSAGE_ESCAPE_REGEX: re.Pattern[str] = re.compile(r"\\(.)")

# Python logging levels that loguru knows under the same names
_LOG_LEVELS: frozenset[str] = frozenset(
    {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
)


class ToolStoppingError(RuntimeError):
    """
    Error of a tool start cut short because the tool is being stopped for good.
    """


class _LogBudget:
    """
    Log output a process may still write in the current time window.
    """

    def __init__(self) -> None:
        """
        Start the first window.
        """

        self._window_start: float = time.monotonic()
        self._used_size: int = 0

    def spend(self, size: int) -> bool:
        """
        Count one line of output.

        :param size: Bytes of the line.
        :type size: int

        :return: False when the window holds more than ``WRAPPER_LOG_BUDGET``.
        :rtype: bool
        """

        now: float = time.monotonic()
        if now - self._window_start >= WRAPPER_LOG_WINDOW:
            self._window_start = now
            self._used_size = 0
        self._used_size += max(size, WRAPPER_LOG_MIN_LINE_SIZE)
        return self._used_size <= WRAPPER_LOG_BUDGET


def _unescapeMessage(text: str) -> str:
    """
    Reverse the escaping of ``writeMessage`` in ``MCPy_common.py``.

    :param text: Message text as it came in one line.
    :type text: str

    :return: The original message, newlines included.
    :rtype: str
    """

    return _MESSAGE_ESCAPE_REGEX.sub(
        lambda match: "\n" if match.group(1) == "n" else match.group(1), text
    )


def _logToolLine(tool_name: str, line: str, is_cut: bool) -> None:
    """
    Log one output line of a tool with the logger of the runner, with the level
    and origin of the tool when the line is a log record.

    :param tool_name: Name of the tool that wrote the line.
    :type tool_name: str

    :param line: The line without its newline and color codes.
    :type line: str

    :param is_cut: The line was too long and was cut.
    :type is_cut: bool
    """

    level: str = "INFO"
    message: str = line
    origin: dict[str, typing.Any] = {
        "name": f"[{tool_name}]",
        "function": "<output>",
        "line": 0,
    }

    fields: list[str] = line.split(WRAPPER_LOG_SEPARATOR, 2)
    if len(fields) == 3:
        origin_match: re.Match[str] | None = _ORIGIN_REGEX.fullmatch(fields[1])
        if fields[0] in _LOG_LEVELS:
            level = fields[0]
            message = _unescapeMessage(fields[2])
        # A record with a level of its own, e.g. TRACE or Level 25
        elif origin_match is not None:
            level = "WARNING"
            message = f"unknown log level {fields[0]!r}: {_unescapeMessage(fields[2])}"
        if origin_match is not None:
            origin = {
                "name": f"[{tool_name}]/{origin_match[1]}",
                "function": origin_match[2],
                "line": int(origin_match[3]),
            }

    # patch puts the location of the tool in the record, repr stops fake log lines
    loguru.logger.patch(lambda record: record.update(origin)).log(
        level, "{!r}{}", message, " [truncated]" if is_cut else ""
    )


def _forwardProcessOutput(
    process_name: str,
    output: typing.IO[bytes],
    ready: threading.Event,
    limited_process: subprocess.Popen[bytes] | None,
) -> None:
    """
    Log the output of a tool or proxy process line by line until its pipe
    closes.

    :param process_name: Name of the tool, or of the proxy, shown in the log.
    :type process_name: str

    :param output: Read end of the pipe with stdout and stderr of the process.
    :type output: IO[bytes]

    :param ready: Event set when the process sends ``WRAPPER_READY_MARKER``.
    :type ready: threading.Event

    :param limited_process: Process killed when it writes more than its log
        budget, ``None`` for no budget.
    :type limited_process: subprocess.Popen[bytes] | None
    """

    budget: _LogBudget | None = None if limited_process is None else _LogBudget()
    is_over_budget: bool = False

    while raw_line := output.readline(WRAPPER_MAX_LINE_LENGTH):
        # Still read to the end, so the process never blocks on a full pipe
        if is_over_budget:
            continue
        # Counted before the rest of a long line is read, so an endless line is
        # caught too
        if budget is not None:
            is_over_budget = not budget.spend(len(raw_line))

        is_cut: bool = len(raw_line) == WRAPPER_MAX_LINE_LENGTH and not (
            raw_line.endswith(b"\n")
        )
        # The line that goes over the budget is still logged, to show what flooded
        if is_over_budget:
            if len(raw_line) > WRAPPER_LOG_BUDGET:
                raw_line = raw_line[:WRAPPER_LOG_BUDGET]
                is_cut = True
        elif is_cut:
            # Throw away the rest of the cut line, so it is not logged as new lines
            while (rest := output.readline(WRAPPER_MAX_LINE_LENGTH)) and not (
                rest.endswith(b"\n")
            ):
                pass

        # The text comes from the tool, which must not be able to stop the runner
        try:
            line: str = _ANSI_ESCAPE_REGEX.sub(
                "", raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            )
            if line == WRAPPER_READY_MARKER:
                ready.set()
            else:
                _logToolLine(process_name, line, is_cut)
        except Exception:  # noqa: BLE001
            loguru.logger.exception("Cannot log a line of {!r}", process_name)

        if limited_process is not None and is_over_budget:
            loguru.logger.error(
                "Tool {!r} wrote more than {} KB to the log within {} s, killing it",
                process_name,
                WRAPPER_LOG_BUDGET // 1024,
                WRAPPER_LOG_WINDOW,
            )
            if limited_process.poll() is None:
                signalProcessGroup(limited_process, signal.SIGKILL)


def signalProcessGroup(
    process: subprocess.Popen[bytes], signal_number: signal.Signals
) -> None:
    """
    Send a signal to a tool or proxy process and everything it started.

    :param process: The process, the leader of its own process group.
    :type process: subprocess.Popen[bytes]

    :param signal_number: The signal to send.
    :type signal_number: signal.Signals
    """

    # The whole group may have ended already
    with contextlib.suppress(ProcessLookupError):
        # start_new_session made the process a group leader, so its PID is the group ID
        os.killpg(process.pid, signal_number)


def _logExit(
    label: str, return_code: int, is_stopping: bool, was_kill_requested: bool
) -> None:
    """
    Log how a tool or proxy process ended.

    :param label: The process in the message, e.g. ``Tool 'greeting'``.
    :type label: str

    :param return_code: Exit code of the process, negative when a signal
        ended it.
    :type return_code: int

    :param is_stopping: The process is being stopped for good.
    :type is_stopping: bool

    :param was_kill_requested: The proxy asked to kill the process, e.g. after
        a timeout.
    :type was_kill_requested: bool
    """

    if is_stopping and return_code in (0, -signal.SIGTERM, -signal.SIGKILL):
        loguru.logger.info("{} stopped", label)
    elif was_kill_requested and return_code == -signal.SIGKILL:
        # The proxy has logged the reason already
        loguru.logger.warning("{} was killed at the request of the proxy", label)
    elif return_code < 0:
        loguru.logger.error("{} was killed by signal {}", label, -return_code)
    else:
        loguru.logger.error("{} exited with code {}", label, return_code)


def buildWrapperCommand(
    python_path: str,
    script_path: pathlib.Path,
    fds: list[int],
    limits: dict[str, int],
    cpus: list[int],
) -> list[str]:
    """
    Build the command of a tool or proxy process with the arguments both
    take, the sockets and the limits.

    :param python_path: Interpreter the script runs on.
    :type python_path: str

    :param script_path: ``MCPy_tool.py`` or ``MCPy_proxy.py``.
    :type script_path: pathlib.Path

    :param fds: Listening sockets passed to the process, one ``--fd`` each.
    :type fds: list[int]

    :param limits: Limits of the process, keys as in ``TOOLS_DEFAULT_LIMITS``.
        The ``cpus`` key is ignored.
    :type limits: dict[str, int]

    :param cpus: Numbers of the CPU cores the process may run on.
    :type cpus: list[int]

    :return: The command as an argument list.
    :rtype: list[str]
    """

    return [
        python_path,
        # No PYTHON* variables, user site-packages or script folder on sys.path
        "-I",
        # Unbuffered, so every line reaches the log at once
        "-u",
        # No __pycache__ in the server or tool folders
        "-B",
        str(script_path),
        *(argument for fd in fds for argument in ("--fd", str(fd))),
        # The process applies these itself, before it runs anything else
        "--memory-bytes",
        str(limits["memory_mb"] * 1024 * 1024),
        "--max-file-bytes",
        str(limits["max_file_mb"] * 1024 * 1024),
        "--max-threads",
        str(limits["max_threads"]),
        "--max-open-files",
        str(limits["max_open_files"]),
        "--cpus",
        ",".join(str(cpu) for cpu in cpus),
    ]


def spawnWrapperProcess(
    command: list[str],
    user_name: str,
    group_name: str,
    work_dir: str,
    fds: list[int],
    extra_environment: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    """
    Start a tool or proxy process as its own user, with its stdout and
    stderr in one pipe, without waiting for it.

    :param command: Command from ``buildWrapperCommand``.
    :type command: list[str]

    :param user_name: User the process runs as.
    :type user_name: str

    :param group_name: Group the process runs as.
    :type group_name: str

    :param work_dir: Working directory of the process, also its HOME and
        TMPDIR.
    :type work_dir: str

    :param fds: Listening sockets passed to the process.
    :type fds: list[int]

    :param extra_environment: Variables added to ``TOOLS_ENVIRONMENT``.
    :type extra_environment: dict[str, str] | None

    :return: The started process.
    :rtype: subprocess.Popen[bytes]

    :raises OSError: When the process cannot be created.
    :raises LookupError: When the user or the group does not exist.
    """

    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        # Tools write their files relative to the working directory
        cwd=work_dir,
        # /tmp is closed to tool users, so tempfile uses the working directory
        env=TOOLS_ENVIRONMENT
        | {"HOME": work_dir, "TMPDIR": work_dir}
        | (extra_environment or {}),
        user=user_name,
        group=group_name,
        # Without it the process would keep the supplementary groups of root
        extra_groups=[],
        # Own process group: Ctrl+C in the runner's terminal does not reach it
        # and stopping the group also stops everything the process started
        start_new_session=True,
        pass_fds=fds,
    )


def waitUntilReady(process: subprocess.Popen[bytes], ready: threading.Event) -> bool:
    """
    Wait until a tool or proxy process is ready or ends.

    :param process: The process.
    :type process: subprocess.Popen[bytes]

    :param ready: Event of the process, set when it is ready or has ended.
    :type ready: threading.Event

    :return: True when the process is ready and still running, False when it
        has ended or is not ready within ``WRAPPER_READY_TIMEOUT``.
    :rtype: bool
    """

    return ready.wait(WRAPPER_READY_TIMEOUT) and process.poll() is None


def waitForExit(
    process: subprocess.Popen[bytes],
    ready: threading.Event,
    label: str,
    log_name: str,
    stopping: threading.Event,
    has_log_budget: bool = False,
    is_kill_requested: collections.abc.Callable[[], bool] = lambda: False,
    kill_leftovers: collections.abc.Callable[[], None] = lambda: None,
) -> bool:
    """
    Log the output of a tool or proxy process until it ends, then kill what
    it left running and log how it ended.

    :param process: The process, started by ``spawnWrapperProcess``.
    :type process: subprocess.Popen[bytes]

    :param ready: Event set when the process sends ``WRAPPER_READY_MARKER``,
        also set here once it has ended.
    :type ready: threading.Event

    :param label: The process in the messages of the runner, e.g.
        ``Tool 'greeting'``.
    :type label: str

    :param log_name: Origin of the output lines of the process in the log.
    :type log_name: str

    :param stopping: Set when the process is being stopped for good.
    :type stopping: threading.Event

    :param has_log_budget: Kill the process when it writes more than its log
        budget.
    :type has_log_budget: bool

    :param is_kill_requested: Tells, once the process has ended, whether the
        proxy asked to kill it.
    :type is_kill_requested: Callable[[], bool]

    :param kill_leftovers: Called once the process has ended, kills what left its
        process group.
    :type kill_leftovers: Callable[[], None]

    :return: True when the process was ready before it ended.
    :rtype: bool
    """

    # Own thread, so the end is noticed while the pipe is still open
    output_thread: threading.Thread = threading.Thread(
        target=_forwardProcessOutput,
        args=(
            log_name,
            typing.cast(typing.IO[bytes], process.stdout),
            ready,
            process if has_log_budget else None,
        ),
        name=f"output-{log_name}",
        daemon=True,
    )
    output_thread.start()

    try:
        return_code: int = process.wait()
        # Whatever the process left running would keep the pipe open
        signalProcessGroup(process, signal.SIGKILL)
        kill_leftovers()
        output_thread.join(WRAPPER_STOP_TIMEOUT)
        _logExit(label, return_code, stopping.is_set(), is_kill_requested())
    finally:
        was_ready: bool = ready.is_set()
        # Nobody waits any longer for a process that is gone
        ready.set()
    return was_ready


def restartProcess(
    label: str,
    restart_counter: RestartCounter,
    spawn: collections.abc.Callable[
        [], tuple[subprocess.Popen[bytes], threading.Event]
    ],
    stopping_error: type[Exception],
    give_up: collections.abc.Callable[[str], None],
    stopping: threading.Event,
    is_counted: bool = True,
) -> subprocess.Popen[bytes] | None:
    """
    Start a tool or proxy process again after the previous one ended, or give it up
    after too many restarts in a row.

    :param label: The process in the messages of the runner, e.g.
        ``Tool 'greeting'``.
    :type label: str

    :param restart_counter: Restarts in a row of the process.
    :type restart_counter: RestartCounter

    :param spawn: Starts the new process without waiting for it, returns it and
        its event, set when it is ready or has ended.
    :type spawn: Callable[[], tuple[subprocess.Popen[bytes], threading.Event]]

    :param stopping_error: Raised by ``spawn`` when the process is being stopped
        for good.
    :type stopping_error: type[Exception]

    :param give_up: Called with the reason when the process is given up.
    :type give_up: Callable[[str], None]

    :param stopping: Set when the process is being stopped for good.
    :type stopping: threading.Event

    :param is_counted: False after a kill at the request of the proxy, which
        does not count.
    :type is_counted: bool

    :return: The new process once it is ready, ``None`` when it was given up, is
        being stopped, ended or was not ready in time.
    :rtype: subprocess.Popen[bytes] | None
    """

    if not restart_counter.countRestart(is_counted):
        give_up(
            f"ended {WRAPPER_MAX_RESTARTS + 1} times in a row, each within "
            f"{WRAPPER_STABLE_TIME} s of being ready"
        )
        return None

    if is_counted:
        loguru.logger.info(
            "{} is restarting ({} of {} in a row)",
            label,
            restart_counter.count,
            WRAPPER_MAX_RESTARTS,
        )
    else:
        loguru.logger.info("{} is restarting after a timeout", label)

    try:
        process, ready = spawn()
    except stopping_error:
        return None
    except (OSError, LookupError) as error:
        # Without a process there is no watch thread to try again
        give_up(f"cannot be started: {error}")
        return None

    if waitUntilReady(process, ready):
        loguru.logger.info("{} restarted", label)
        return process

    # An ended process is already handled by its own watch thread
    if process.poll() is None and not stopping.is_set():
        loguru.logger.error(
            "{} was not ready within {} s", label, WRAPPER_READY_TIMEOUT
        )
        terminateProcesses([process])
    return None


def abortStart(
    process: subprocess.Popen[bytes], watch_thread: threading.Thread | None
) -> typing.NoReturn:
    """
    End a tool or proxy process whose first start failed and report why.

    :param process: The process, ended or not ready in time.
    :type process: subprocess.Popen[bytes]

    :param watch_thread: Watch thread of the process, waited for before raising.
    :type watch_thread: threading.Thread | None

    :raises RuntimeError: When called, which is always.
    """

    is_running: bool = process.poll() is None
    if is_running:
        terminateProcesses([process])

    if watch_thread is not None:
        watch_thread.join(WRAPPER_STOP_TIMEOUT)

    if is_running:
        raise RuntimeError(f"not ready within {WRAPPER_READY_TIMEOUT} s")
    raise RuntimeError("the process ended before it was ready")


def _notifyChange(tool_meta: ToolMeta) -> None:
    """
    Call ``on_change`` of a tool, if it has one.

    :param tool_meta: The tool whose state changed.
    :type tool_meta: ToolMeta
    """

    if tool_meta.on_change is None:
        return
    try:
        tool_meta.on_change()
    except Exception:  # noqa: BLE001
        # A failed notification must not stop the restart of the tool
        loguru.logger.exception(
            "Reporting the state of tool {!r} failed", tool_meta.tool.name
        )


def _markReady(tool_meta: ToolMeta, process: subprocess.Popen[bytes]) -> None:
    """
    Mark a tool as ready, unless ``process`` is no longer its current one.

    :param tool_meta: The tool.
    :type tool_meta: ToolMeta

    :param process: The process that reported ready.
    :type process: subprocess.Popen[bytes]
    """

    with tool_meta.start_lock:
        if tool_meta.process is not process or process.poll() is not None:
            return
        tool_meta.is_ready = True
        tool_meta.restart_counter.markReady()
    _notifyChange(tool_meta)


def _giveUpTool(tool_meta: ToolMeta, reason: str) -> None:
    """
    Mark a tool as unavailable and serve its socket in unavailable mode, so every
    call returns an error at once.

    :param tool_meta: The tool to give up.
    :type tool_meta: ToolMeta

    :param reason: Why the tool is given up, e.g. ``cannot be started: ...``.
    :type reason: str
    """

    tool_name: str = tool_meta.tool.name
    with tool_meta.start_lock:
        tool_meta.is_available = False
    loguru.logger.error("Tool {!r} {}, giving up", tool_name, reason)
    _notifyChange(tool_meta)

    try:
        process, ready = _spawnToolProcess(tool_meta, unavailable=True)
    except ToolStoppingError:
        return
    except (OSError, LookupError) as error:
        loguru.logger.error(
            "Tool {!r} cannot even report that it is unavailable: {}",
            tool_name,
            error,
        )
    else:
        if not waitUntilReady(process, ready):
            loguru.logger.error(
                "Tool {!r} cannot even report that it is unavailable", tool_name
            )
            terminateProcesses([process])

    # The file stays, so the unavailable process keeps answering on its copy
    if tool_meta.listen_socket is not None:
        tool_meta.listen_socket.close()
        tool_meta.listen_socket = None


def _killLeftoverPrograms(tool_meta: ToolMeta) -> None:
    """
    Kill the programs a tool left running after its process ended. A tool without
    programs cannot start any.

    :param tool_meta: The tool, with no process running.
    :type tool_meta: ToolMeta
    """

    if not tool_meta.tool.programs:
        return
    try:
        killUserProcesses(tool_meta.user_name)
    except (OSError, LookupError, subprocess.SubprocessError) as error:
        # The tool is restarted anyway
        loguru.logger.error(
            "Cannot kill the programs tool {!r} left running: {}",
            tool_meta.tool.name,
            error,
        )


def _watchToolProcess(
    tool_meta: ToolMeta,
    process: subprocess.Popen[bytes],
    ready: threading.Event,
    unavailable: bool,
    is_restart: bool,
) -> None:
    """
    Log the output of a tool process until it ends, then start it again. Runs in
    its own thread for the whole life of the process.

    A failed first start and a process in unavailable mode are not restarted.

    :param tool_meta: The tool the process belongs to.
    :type tool_meta: ToolMeta

    :param process: The tool process, started with ``stdout=PIPE``.
    :type process: subprocess.Popen[bytes]

    :param ready: Event set when the tool is ready or has ended.
    :type ready: threading.Event

    :param unavailable: The process runs ``MCPy_tool.py --unavailable``.
    :type unavailable: bool

    :param is_restart: The process was started by a restart.
    :type is_restart: bool
    """

    tool_name: str = tool_meta.tool.name
    was_ready: bool = waitForExit(
        process,
        ready,
        f"Tool {tool_name!r}",
        tool_name,
        tool_meta.stopping,
        has_log_budget=True,
        # Set before the signal, so it is set once the process has ended
        is_kill_requested=lambda: tool_meta.kill_requested,
        # Before the next process of the tool starts, which it would kill as well
        kill_leftovers=lambda: _killLeftoverPrograms(tool_meta),
    )

    with tool_meta.start_lock:
        was_killed: bool = tool_meta.kill_requested
        if tool_meta.process is process:
            tool_meta.is_ready = False
    _notifyChange(tool_meta)

    if not (was_ready or is_restart) or unavailable or tool_meta.stopping.is_set():
        return

    new_process: subprocess.Popen[bytes] | None = restartProcess(
        f"Tool {tool_name!r}",
        tool_meta.restart_counter,
        lambda: _spawnToolProcess(tool_meta, is_restart=True),
        ToolStoppingError,
        lambda reason: _giveUpTool(tool_meta, reason),
        tool_meta.stopping,
        is_counted=not was_killed,
    )
    if new_process is not None:
        _markReady(tool_meta, new_process)


def _pickCpus(tool_meta: ToolMeta) -> list[int]:
    """
    Choose the CPU cores a tool may run on, in turn by tool id.

    :param tool_meta: The tool, with its ``cpus`` limit already capped to the
        cores the runner may use.
    :type tool_meta: ToolMeta

    :return: Numbers of the chosen cores.
    :rtype: list[int]
    """

    available_cpus: list[int] = sorted(os.sched_getaffinity(0))
    cpu_count: int = tool_meta.tool.limits["cpus"]
    first: int = tool_meta.tool.id * cpu_count % len(available_cpus)
    return [
        available_cpus[(first + offset) % len(available_cpus)]
        for offset in range(cpu_count)
    ]


def _spawnToolProcess(
    tool_meta: ToolMeta, unavailable: bool = False, is_restart: bool = False
) -> tuple[subprocess.Popen[bytes], threading.Event]:
    """
    Start ``MCPy_tool.py`` for a tool on its socket, without waiting for it.

    ``process`` and ``watch_thread`` of ``tool_meta`` are replaced.

    :param tool_meta: The tool, with its packages installed and
        ``listen_socket`` created.
    :type tool_meta: ToolMeta

    :param unavailable: Start in unavailable mode, which does not import the tool.
    :type unavailable: bool

    :param is_restart: The process replaces one that ended, so it is
        restarted even when it ends before it is ready.
    :type is_restart: bool

    :return: The process and its event, set when it is ready or has ended.
    :rtype: tuple[subprocess.Popen[bytes], threading.Event]

    :raises ValueError: When the tool has no ``listen_socket``.
    :raises OSError: When the data folder or the process cannot be created.
    :raises LookupError: When the tool user does not exist.
    :raises ToolStoppingError: When the tool is being stopped for good.
    """

    tool_name: str = tool_meta.tool.name
    listen_socket: socket.socket | None = tool_meta.listen_socket
    if listen_socket is None:
        raise ValueError(f"Tool {tool_name!r} has no socket")

    data_holder: pathlib.Path = pathlib.Path(TOOLS_DATA_DIR) / tool_meta.user_name
    data_dir: pathlib.Path = data_holder / TOOLS_DATA_SUBDIR
    # The interpreter of the server, which the tool user cannot change
    command: list[str] = buildWrapperCommand(
        sys.executable,
        _WRAPPER_PATH,
        [listen_socket.fileno()],
        tool_meta.tool.limits,
        _pickCpus(tool_meta),
    ) + ["--tool-dir", str(tool_meta.code_dir)]
    if unavailable:
        command.append("--unavailable")
    else:
        command += ["--packages-dir", str(tool_meta.packages_dir)]
        # Without it the process may bind no TCP port at all
        if tool_meta.tool.port is not None:
            command += ["--bind-port", str(tool_meta.tool.port)]
        program: str
        for program in tool_meta.tool.programs:
            command += ["--program", program]

    ready: threading.Event = threading.Event()
    # stopToolProcesses takes the lock too, so it either sees this process or
    # this function sees that the tool is being stopped
    with tool_meta.start_lock:
        if tool_meta.stopping.is_set():
            raise ToolStoppingError("the tool is being stopped")

        # The outer one first, so the tool cannot swap the inner one meanwhile
        createDataDir(data_holder, tool_meta.user_name, TOOLS_DATA_HOLDER_MODE)
        createDataDir(data_dir, tool_meta.user_name, TOOLS_DATA_DIR_MODE)
        process: subprocess.Popen[bytes] = spawnWrapperProcess(
            command,
            tool_meta.user_name,
            tool_meta.user_name,
            str(data_dir),
            [listen_socket.fileno()],
        )
        tool_meta.process = process
        tool_meta.generation += 1
        tool_meta.is_ready = False
        tool_meta.kill_requested = False
        watch_thread: threading.Thread = threading.Thread(
            target=_watchToolProcess,
            args=(tool_meta, process, ready, unavailable, is_restart),
            name=f"watch-{tool_name}",
            daemon=True,
        )
        watch_thread.start()
        # Only once it runs, a thread that never started cannot be joined
        tool_meta.watch_thread = watch_thread

    return process, ready


def startToolProcess(tool_meta: ToolMeta) -> None:
    """
    Start a tool for the first time and wait until it is ready.

    A failed first start is not retried.

    :param tool_meta: The tool, with its packages installed and
        ``listen_socket`` created.
    :type tool_meta: ToolMeta

    :raises ValueError: When the tool has no ``listen_socket``.
    :raises OSError: When the data folder or the process cannot be created.
    :raises LookupError: When the tool user does not exist.
    :raises ToolStoppingError: When the tool is being stopped for good.
    :raises RuntimeError: When the process ends or is not ready within
        ``WRAPPER_READY_TIMEOUT``, in which case it is stopped.
    """

    process, ready = _spawnToolProcess(tool_meta)
    watch_thread: threading.Thread | None = tool_meta.watch_thread
    if waitUntilReady(process, ready):
        _markReady(tool_meta, process)
        return
    # The process may still report ready or end now, which must not restart it
    with tool_meta.start_lock:
        tool_meta.stopping.set()
    abortStart(process, watch_thread)


def terminateProcesses(processes: list[subprocess.Popen[bytes]]) -> None:
    """
    End processes together with everything they started.

    Those still running ``WRAPPER_STOP_TIMEOUT`` after SIGTERM are killed.

    :param processes: The processes to end.
    :type processes: list[subprocess.Popen[bytes]]
    """

    process: subprocess.Popen[bytes]
    for process in processes:
        # The PID of an ended process may belong to another one by now
        if process.poll() is None:
            signalProcessGroup(process, signal.SIGTERM)

    deadline: float = time.monotonic() + WRAPPER_STOP_TIMEOUT
    for process in processes:
        try:
            process.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            loguru.logger.warning(
                "Process {} did not stop within {} s, killing it",
                process.pid,
                WRAPPER_STOP_TIMEOUT,
            )
            signalProcessGroup(process, signal.SIGKILL)
            process.wait()


def checkContainerSeccomp() -> None:
    """
    Make sure the container runs under a ``seccomp`` filter of its own runtime.

    :raises OSError: When ``/proc/self/status`` cannot be read or the process
        runs without a ``seccomp`` filter.
    """

    with open("/proc/self/status", encoding="utf-8") as status_file:
        status: str = status_file.read()

    match: re.Match[str] | None = re.search(r"^Seccomp:\s*(\d+)$", status, re.MULTILINE)
    if match is None or match.group(1) == "0":
        raise OSError(
            "The container runs without a seccomp profile, e.g. with "
            "'seccomp=unconfined' or 'privileged: true'. Remove that option "
            "so the profile of the runtime applies"
        )


def checkServerCodeReadOnly() -> None:
    """
    Make sure no user other than root can change the code of the server.

    :raises PermissionError: When a folder or file of the code is writable
        for its group or for other users.
    :raises OSError: When the folder of the code cannot be read.
    """

    writable_paths: list[str] = []

    directory: str
    file_names: list[str]
    for directory, _, file_names in os.walk(_SERVER_CODE_DIR, onerror=_raiseError):
        name: str
        for name in [".", *file_names]:
            path: str = os.path.join(directory, name)
            path_stat: os.stat_result = os.lstat(path)
            if not stat.S_ISLNK(path_stat.st_mode) and path_stat.st_mode & 0o022:
                writable_paths.append(os.path.normpath(path))

    if writable_paths:
        listed: str = ", ".join(writable_paths[:_WRITABLE_PATHS_LISTED])
        hidden_count: int = len(writable_paths) - _WRITABLE_PATHS_LISTED
        if hidden_count > 0:
            listed += f" and {hidden_count} more"
        raise PermissionError(
            f"The code of the server can be changed by users other than root: "
            f"{listed}. Run 'chmod -R go-w' on it, e.g. rebuild the image"
        )


def _raiseError(error: OSError) -> None:
    """
    Pass on an error of ``os.walk``, which ignores errors by default.

    :param error: The error of ``os.walk``.
    :type error: OSError

    :raises OSError: Always, the given error.
    """

    raise error


def killToolProcess(tool_meta: ToolMeta, generation: int) -> bool:
    """
    Kill the process of a tool at the request of the proxy.

    Nothing happens when ``generation`` is not the current process, the process
    has ended already or the tool is not ready.

    :param tool_meta: The tool to kill.
    :type tool_meta: ToolMeta

    :param generation: Number of the process the proxy wants killed.
    :type generation: int

    :return: True when the process was killed.
    :rtype: bool
    """

    with tool_meta.start_lock:
        process: subprocess.Popen[bytes] | None = tool_meta.process
        if (
            process is None
            or tool_meta.stopping.is_set()
            or not tool_meta.is_available
            or not tool_meta.is_ready
            or tool_meta.generation != generation
            # Ended on its own, which has to count as a crash
            or process.poll() is not None
        ):
            return False
        tool_meta.kill_requested = True
        # SIGKILL, because a hung tool may not react to SIGTERM
        signalProcessGroup(process, signal.SIGKILL)

    loguru.logger.warning(
        "Killed tool {!r} at the request of the proxy", tool_meta.tool.name
    )
    return True


def stopToolProcesses(tools_meta: list[ToolMeta]) -> None:
    """
    Stop the processes of tools for good and wait until their output is logged.

    :param tools_meta: The tools to stop.
    :type tools_meta: list[ToolMeta]
    """

    tool_meta: ToolMeta
    for tool_meta in tools_meta:
        # A new process is now either in tool_meta.process or never starts
        with tool_meta.start_lock:
            tool_meta.stopping.set()

    terminateProcesses(
        [tool_meta.process for tool_meta in tools_meta if tool_meta.process is not None]
    )

    # A watch thread cannot join itself
    for tool_meta in tools_meta:
        watch_thread: threading.Thread | None = tool_meta.watch_thread
        if watch_thread is not None and watch_thread is not threading.current_thread():
            watch_thread.join(WRAPPER_STOP_TIMEOUT)
