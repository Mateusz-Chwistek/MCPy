# Only the standard library and uvicorn may be imported here, tool processes load
# this file
import argparse
import ctypes
import errno
import importlib.machinery
import importlib.util
import io
import logging
import os
import pathlib
import resource
import sys
import threading
import types
import typing

import uvicorn


def _loadConstants() -> types.ModuleType:
    """
    Load ``helpers/constants.py`` by its path.

    :return: The constants module.
    :rtype: types.ModuleType

    :raises ImportError: When the file cannot be loaded.
    """

    constants_path: pathlib.Path = (
        pathlib.Path(__file__).resolve().parent / "helpers" / "constants.py"
    )
    spec: importlib.machinery.ModuleSpec | None = (
        importlib.util.spec_from_file_location("mcpy_constants", constants_path)
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {constants_path}")

    constants_module: types.ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(constants_module)
    return constants_module


#################### Shared values ####################

# Values shared with the runner, loaded from helpers/constants.py
constants: types.ModuleType = _loadConstants()

#################### Output ####################

# Pipe to the runner. sys.stdout itself is redirected into logging
_output: typing.BinaryIO = sys.stdout.buffer

# One message at a time, so the lines of different threads never mix
_output_lock: threading.Lock = threading.Lock()

# Logs the exceptions nobody caught
_logger: logging.Logger = logging.getLogger("uncaught")

#################### Seccomp ####################

# x86_64 numbers of the system calls denied with EPERM
_DENIED_SYSCALLS: dict[str, int] = {
    "execve": 59,
    "execveat": 322,
    "fork": 57,
    "vfork": 58,
    "sched_setaffinity": 203,
    "shmget": 29,
    "semget": 64,
    "msgget": 68,
    "memfd_create": 319,
    "memfd_secret": 447,
    # Allowed by the default profile of Docker on kernels from 4.8, so only this
    # filter denies them
    "ptrace": 101,
    "process_vm_readv": 310,
    "process_vm_writev": 311,
    # The calls below are denied by the default profile of Docker as well, and
    # stay here in case the profile changes
    "unshare": 272,
    "setns": 308,
    "io_uring_setup": 425,
    "io_uring_enter": 426,
    "io_uring_register": 427,
    "bpf": 321,
    "keyctl": 250,
    "add_key": 248,
    "request_key": 249,
    "userfaultfd": 323,
    "perf_event_open": 298,
}

# Calls of _DENIED_SYSCALLS allowed for a tool with programs. Landlock then decides
# which programs it may start
_PROGRAM_SYSCALLS: frozenset[str] = frozenset({"execve", "fork", "vfork"})

# x86_64 number of clone(), allowed for threads only unless the tool has programs
_SYSCALL_CLONE: int = 56

# x86_64 number of clone3(), reported as missing
_SYSCALL_CLONE3: int = 435

# x86_64 number of seccomp(), which installs the filter
_SYSCALL_SECCOMP: int = 317

# clone() with this flag starts a thread, without it a process
_CLONE_THREAD: int = 0x00010000

# clone() flags that create a namespace: mount, cgroup, uts, ipc, user, pid and net
_CLONE_NAMESPACES: int = 0x7E020000

# Classic BPF opcode: load a 32-bit word of seccomp_data
_BPF_LOAD_WORD: int = 0x20

# Classic BPF opcode: jump when the loaded word equals the value
_BPF_JUMP_EQUAL: int = 0x15

# Classic BPF opcode: jump when the loaded word is greater than or equal to the value
_BPF_JUMP_GREATER_EQUAL: int = 0x35

# Classic BPF opcode: jump when the loaded word has any bit of the value set
_BPF_JUMP_BITS_SET: int = 0x45

# Classic BPF opcode: end the program and return the value
_BPF_RETURN: int = 0x06

# Offset of the system call number in seccomp_data
_SECCOMP_DATA_NUMBER: int = 0

# Offset of the architecture in seccomp_data
_SECCOMP_DATA_ARCH: int = 4

# Offset of the lower half of the first argument in seccomp_data
_SECCOMP_DATA_FIRST_ARGUMENT: int = 16

# Filter result that kills the whole process
_SECCOMP_RET_KILL_PROCESS: int = 0x80000000

# Filter result that fails the call, with the errno in its lower 16 bits
_SECCOMP_RET_ERRNO: int = 0x00050000

# Filter result that lets the call through
_SECCOMP_RET_ALLOW: int = 0x7FFF0000

# Value of the architecture field in seccomp_data on x86_64
_AUDIT_ARCH_X86_64: int = 0xC000003E

# Set in the numbers of the x32 ABI, which reaches the same calls
_X32_SYSCALL_BIT: int = 0x40000000

# prctl() option required to install a filter without root
_PR_SET_NO_NEW_PRIVS: int = 38

# seccomp() operation that installs a filter
_SECCOMP_SET_MODE_FILTER: int = 1

# Applies the filter to every thread of the process, not only the calling one
_SECCOMP_FILTER_FLAG_TSYNC: int = 1

#################### Landlock ####################

# x86_64 number of landlock_add_rule()
_SYSCALL_LANDLOCK_ADD_RULE: int = 445

# x86_64 number of landlock_restrict_self()
_SYSCALL_LANDLOCK_RESTRICT_SELF: int = 446

# First ABI version that can restrict TCP ports, shipped with Linux 6.7
_LANDLOCK_MIN_ABI: int = 4

# Access right to bind a TCP socket to a port
_LANDLOCK_ACCESS_NET_BIND_TCP: int = 1

# Rule type that allows access rights on one TCP port
_LANDLOCK_RULE_NET_PORT: int = 2

# Access right to start a file as a program
_LANDLOCK_ACCESS_FS_EXECUTE: int = 1

# Rule type that allows access rights on a file or a folder
_LANDLOCK_RULE_PATH_BENEATH: int = 1

# Loader the kernel starts for every dynamically linked program
_PROGRAM_LOADER: str = "/lib64/ld-linux-x86-64.so.2"

# Scope that stops connecting to abstract unix sockets of other domains
_LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET: int = 1


class _LandlockRulesetAttr(ctypes.Structure):
    """
    Mirror of ``struct landlock_ruleset_attr``.
    """

    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
        ("scoped", ctypes.c_uint64),
    ]


class _LandlockNetPortAttr(ctypes.Structure):
    """
    Mirror of ``struct landlock_net_port_attr``.
    """

    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("port", ctypes.c_uint64),
    ]


class _LandlockPathBeneathAttr(ctypes.Structure):
    """
    Mirror of ``struct landlock_path_beneath_attr``, which has no padding.
    """

    _layout_ = "ms"
    _pack_ = 1
    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    ]


class _SockFilter(ctypes.Structure):
    """
    Mirror of ``struct sock_filter``, one instruction of a classic BPF program.
    """

    _fields_ = [
        ("code", ctypes.c_ushort),
        ("jt", ctypes.c_ubyte),
        ("jf", ctypes.c_ubyte),
        ("k", ctypes.c_uint),
    ]


class _SockFprog(ctypes.Structure):
    """
    Mirror of ``struct sock_fprog``, a classic BPF program.
    """

    _fields_ = [
        ("len", ctypes.c_ushort),
        ("filter", ctypes.POINTER(_SockFilter)),
    ]


def writeMessage(text: str) -> None:
    """
    Send one message to the runner as one line, with backslashes and newlines
    escaped.

    :param text: The message, may contain newlines.
    :type text: str
    """

    message: str = text.replace("\\", "\\\\").replace("\n", "\\n") + "\n"
    data: memoryview = memoryview(message.encode("utf-8", errors="backslashreplace"))
    with _output_lock:
        # The pipe is unbuffered, a signal during a long write leaves the rest
        # unwritten, and the line would run into the next one
        while data:
            data = data[_output.write(data) :]
        _output.flush()


class MessageHandler(logging.Handler):
    """
    Logging handler that sends every record to the runner as one message.
    """

    def emit(self, record: logging.LogRecord) -> None:
        """
        Format a record and send it to the runner.

        :param record: Record created by the logging module.
        :type record: logging.LogRecord
        """

        try:
            writeMessage(self.format(record))
        except Exception:  # noqa: BLE001
            self.handleError(record)


class StreamToLogger(io.TextIOBase):
    """
    Text stream that turns every written line into a log record. It replaces
    ``sys.stdout`` and ``sys.stderr``, so ``print`` reaches the runner as a
    log line.
    """

    def __init__(self, target_logger: logging.Logger, level: int) -> None:
        """
        Create a stream that logs to ``target_logger``.

        :param target_logger: Logger the lines are sent to.
        :type target_logger: logging.Logger

        :param level: Level of the created records.
        :type level: int
        """

        super().__init__()
        self._target_logger: logging.Logger = target_logger
        self._level: int = level
        self._buffer: str = ""
        self._lock: threading.Lock = threading.Lock()

    def writable(self) -> bool:
        """
        Mark the stream as writable.

        :return: Always True.
        :rtype: bool
        """

        return True

    @property
    def encoding(self) -> str:
        """
        Encoding of the text, which some libraries read before they write.

        :return: Always utf-8, the encoding of the messages to the runner.
        :rtype: str
        """

        return "utf-8"

    @property
    def errors(self) -> str:
        """
        Error handler of the encoding.

        :return: Always backslashreplace, the handler of the messages to the runner.
        :rtype: str
        """

        return "backslashreplace"

    def write(self, text: str) -> int:
        """
        Log every complete line, keep the rest until the next write.

        :param text: Text written to the stream.
        :type text: str

        :return: Number of characters written.
        :rtype: int
        """

        with self._lock:
            self._buffer += text
            lines: list[str] = self._buffer.split("\n")
            self._buffer = lines.pop()
            if len(self._buffer) >= constants.WRAPPER_MAX_LINE_LENGTH:
                lines.append(self._buffer)
                self._buffer = ""

        line: str
        for line in lines:
            if line:
                # stacklevel 2 reports the code that called print, not this method
                self._target_logger.log(self._level, line, stacklevel=2)
        return len(text)

    def flush(self) -> None:
        """
        Log the text that is still waiting for its newline.
        """

        with self._lock:
            rest: str = self._buffer
            self._buffer = ""
        if rest:
            self._target_logger.log(self._level, rest)


def _logUncaughtException(
    exception_type: type[BaseException],
    exception: BaseException,
    traceback: types.TracebackType | None,
) -> None:
    """
    Log an exception nobody caught in the main thread.

    :param exception_type: Class of the exception.
    :type exception_type: type[BaseException]

    :param exception: The exception.
    :type exception: BaseException

    :param traceback: Its traceback.
    :type traceback: types.TracebackType | None
    """

    _logger.critical(
        "Unhandled exception", exc_info=(exception_type, exception, traceback)
    )


def _logThreadException(arguments: threading.ExceptHookArgs) -> None:
    """
    Log an exception nobody caught in a thread started by the tool.

    :param arguments: Exception details passed by the threading module.
    :type arguments: threading.ExceptHookArgs
    """

    thread_name: str = arguments.thread.name if arguments.thread else "unknown"
    _logger.error(
        "Unhandled exception in thread %r",
        thread_name,
        exc_info=(arguments.exc_type, arguments.exc_value, arguments.exc_traceback),
    )


def setupLogging() -> None:
    """
    Route all logs, warnings and console output of the process to the runner.
    """

    handler: MessageHandler = MessageHandler()
    handler.setFormatter(
        logging.Formatter(
            constants.WRAPPER_LOG_SEPARATOR.join(
                ["%(levelname)s", "%(name)s:%(funcName)s:%(lineno)d", "%(message)s"]
            )
        )
    )
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # A broken pipe must not make logging print its own errors to sys.stderr,
    # which is redirected back into logging
    logging.raiseExceptions = False
    logging.captureWarnings(True)

    # fastmcp installs its own rich handlers on import and stops propagation
    fastmcp_logger: logging.Logger = logging.getLogger("fastmcp")
    fastmcp_logger.handlers.clear()
    fastmcp_logger.propagate = True

    sys.stdout = StreamToLogger(logging.getLogger("stdout"), logging.INFO)
    sys.stderr = StreamToLogger(logging.getLogger("stderr"), logging.WARNING)
    sys.excepthook = _logUncaughtException
    threading.excepthook = _logThreadException


def _buildSeccompFilter(allow_programs: bool) -> list[tuple[int, int, int, int]]:
    """
    Build the BPF program that blocks new processes and programs, while threads
    stay allowed.

    :param allow_programs: Allow new processes and programs, but no namespaces.
    :type allow_programs: bool

    :return: Instructions as ``(code, jump if true, jump if false, value)``.
    :rtype: list[tuple[int, int, int, int]]
    """

    deny: int = _SECCOMP_RET_ERRNO | errno.EPERM
    program: list[tuple[int, int, int, int]] = [
        # Step 1: kill the process on a system call of another ABI (e.g. 32-bit),
        # whose numbers mean other calls
        (_BPF_LOAD_WORD, 0, 0, _SECCOMP_DATA_ARCH),
        (_BPF_JUMP_EQUAL, 1, 0, _AUDIT_ARCH_X86_64),
        (_BPF_RETURN, 0, 0, _SECCOMP_RET_KILL_PROCESS),
        # Step 2: deny every call of the x32 ABI
        (_BPF_LOAD_WORD, 0, 0, _SECCOMP_DATA_NUMBER),
        (_BPF_JUMP_GREATER_EQUAL, 0, 1, _X32_SYSCALL_BIT),
        (_BPF_RETURN, 0, 0, deny),
    ]

    # Step 3: deny every call of _DENIED_SYSCALLS, a filter cannot see the name of
    # the program
    name: str
    number: int
    for name, number in _DENIED_SYSCALLS.items():
        if allow_programs and name in _PROGRAM_SYSCALLS:
            continue
        program += [(_BPF_JUMP_EQUAL, 0, 1, number), (_BPF_RETURN, 0, 0, deny)]

    program += [
        # Step 4: report clone3() as missing, so glibc falls back to clone()
        (_BPF_JUMP_EQUAL, 0, 1, _SYSCALL_CLONE3),
        (_BPF_RETURN, 0, 0, _SECCOMP_RET_ERRNO | errno.ENOSYS),
        # Step 5: allow clone() only with CLONE_THREAD, or without a namespace flag
        # when programs are allowed. Any other call jumps straight to step 6
        (_BPF_JUMP_EQUAL, 0, 3, _SYSCALL_CLONE),
        (_BPF_LOAD_WORD, 0, 0, _SECCOMP_DATA_FIRST_ARGUMENT),
        (_BPF_JUMP_BITS_SET, 0, 1, _CLONE_NAMESPACES)
        if allow_programs
        else (_BPF_JUMP_BITS_SET, 1, 0, _CLONE_THREAD),
        (_BPF_RETURN, 0, 0, deny),
        # Step 6: allow everything else
        (_BPF_RETURN, 0, 0, _SECCOMP_RET_ALLOW),
    ]
    return program


def installSeccompFilter(allow_programs: bool) -> None:
    """
    Install a ``seccomp`` filter that blocks new processes and programs,
    changes of CPU cores, System V IPC objects and memory files. The filter
    covers every thread and cannot be removed.

    :param allow_programs: Allow new processes and programs, which
        ``restrictWithLandlock`` then limits to the declared ones.
    :type allow_programs: bool

    :raises OSError: When the machine is not x86_64 or the kernel refuses
        the filter.
    """

    if os.uname().machine != "x86_64":
        raise OSError(
            f"the seccomp filter is written for x86_64, not {os.uname().machine}"
        )

    libc: ctypes.CDLL = ctypes.CDLL(None, use_errno=True)

    # Required to install a filter without root, also stops setuid programs
    # from gaining rights
    if (
        libc.prctl(
            ctypes.c_int(_PR_SET_NO_NEW_PRIVS),
            ctypes.c_ulong(1),
            ctypes.c_ulong(0),
            ctypes.c_ulong(0),
            ctypes.c_ulong(0),
        )
        != 0
    ):
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS) failed")

    instructions: list[tuple[int, int, int, int]] = _buildSeccompFilter(allow_programs)
    filters: ctypes.Array[_SockFilter] = (_SockFilter * len(instructions))(
        *(_SockFilter(*instruction) for instruction in instructions)
    )
    program: _SockFprog = _SockFprog(len(instructions), filters)
    if (
        libc.syscall(
            ctypes.c_long(_SYSCALL_SECCOMP),
            ctypes.c_long(_SECCOMP_SET_MODE_FILTER),
            ctypes.c_long(_SECCOMP_FILTER_FLAG_TSYNC),
            ctypes.byref(program),
        )
        != 0
    ):
        raise OSError(ctypes.get_errno(), "seccomp(SECCOMP_SET_MODE_FILTER) failed")


def _addLandlockRule(
    libc: ctypes.CDLL, ruleset_fd: int, rule_type: int, rule: ctypes.Structure
) -> None:
    """
    Add one rule to a Landlock ruleset.

    :param libc: The C library, loaded with ``use_errno``.
    :type libc: ctypes.CDLL

    :param ruleset_fd: File descriptor of the ruleset.
    :type ruleset_fd: int

    :param rule_type: Type of the rule, which matches the structure.
    :type rule_type: int

    :param rule: What the rule allows.
    :type rule: ctypes.Structure

    :raises OSError: When the kernel refuses the rule.
    """

    if (
        libc.syscall(
            ctypes.c_long(_SYSCALL_LANDLOCK_ADD_RULE),
            ctypes.c_int(ruleset_fd),
            ctypes.c_int(rule_type),
            ctypes.byref(rule),
            ctypes.c_uint32(0),
        )
        != 0
    ):
        raise OSError(ctypes.get_errno(), "landlock_add_rule() failed")


def restrictWithLandlock(port: int | None, programs: list[str]) -> None:
    """
    Allow the process to bind TCP sockets only to ``port`` and to start only
    ``programs``, for the rest of its life, with a Landlock ruleset. From ABI 6
    on, also stop it from connecting to abstract unix sockets of processes
    outside its domain.

    The process must have exactly one thread.

    :param port: The only port the process may bind, or ``None`` for no
        port at all.
    :type port: int | None

    :param programs: Real paths of the programs. When empty nothing is set for
        programs, because the ``seccomp`` filter blocks all of them.
    :type programs: list[str]

    :raises OSError: When Landlock is missing or older than ABI
        ``_LANDLOCK_MIN_ABI``, the process has more than one thread, a program
        is missing, or the kernel refuses the ruleset.
    """

    # landlock_restrict_self() restricts only the calling thread, and the flag
    # for all threads needs a newer kernel than ABI 4
    if len(os.listdir("/proc/self/task")) != 1:
        raise OSError("Landlock needs a process with one thread, other threads exist")

    libc: ctypes.CDLL = ctypes.CDLL(None, use_errno=True)

    abi: int = libc.syscall(
        ctypes.c_long(constants.LANDLOCK_SYSCALL_CREATE_RULESET),
        None,
        ctypes.c_size_t(0),
        ctypes.c_uint32(constants.LANDLOCK_CREATE_RULESET_VERSION),
    )
    if abi < 0:
        raise OSError(
            ctypes.get_errno(),
            "Landlock is not available, Linux 6.7 or newer is needed",
        )
    if abi < _LANDLOCK_MIN_ABI:
        raise OSError(
            f"Landlock ABI {abi} cannot restrict TCP ports, ABI "
            f"{_LANDLOCK_MIN_ABI} (Linux 6.7) or newer is needed"
        )

    # An older kernel has no way to scope abstract unix sockets, the runner
    # warns about it once at the start
    can_scope: bool = abi >= constants.LANDLOCK_SCOPE_MIN_ABI
    ruleset: _LandlockRulesetAttr = _LandlockRulesetAttr(
        _LANDLOCK_ACCESS_FS_EXECUTE if programs else 0,
        _LANDLOCK_ACCESS_NET_BIND_TCP,
        _LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET if can_scope else 0,
    )
    # The scoped field is unknown to a kernel below ABI 6, so it is not passed
    ruleset_size: int = (
        ctypes.sizeof(ruleset) if can_scope else _LandlockRulesetAttr.scoped.offset
    )
    ruleset_fd: int = libc.syscall(
        ctypes.c_long(constants.LANDLOCK_SYSCALL_CREATE_RULESET),
        ctypes.byref(ruleset),
        ctypes.c_size_t(ruleset_size),
        ctypes.c_uint32(0),
    )
    if ruleset_fd < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset() failed")

    try:
        if port is not None:
            _addLandlockRule(
                libc,
                ruleset_fd,
                _LANDLOCK_RULE_NET_PORT,
                _LandlockNetPortAttr(_LANDLOCK_ACCESS_NET_BIND_TCP, port),
            )

        path: str
        for path in [*programs, _PROGRAM_LOADER] if programs else []:
            program_fd: int = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                _addLandlockRule(
                    libc,
                    ruleset_fd,
                    _LANDLOCK_RULE_PATH_BENEATH,
                    _LandlockPathBeneathAttr(_LANDLOCK_ACCESS_FS_EXECUTE, program_fd),
                )
            finally:
                os.close(program_fd)

        # Needs no_new_privs, which installSeccompFilter has set
        if (
            libc.syscall(
                ctypes.c_long(_SYSCALL_LANDLOCK_RESTRICT_SELF),
                ctypes.c_int(ruleset_fd),
                ctypes.c_uint32(0),
            )
            != 0
        ):
            raise OSError(ctypes.get_errno(), "landlock_restrict_self() failed")
    finally:
        os.close(ruleset_fd)


def addLimitArguments(parser: argparse.ArgumentParser) -> None:
    """
    Add the limit arguments the runner passes to every tool and proxy
    process, read back by ``restrictProcess``.

    :param parser: Parser of the process arguments.
    :type parser: argparse.ArgumentParser
    """

    parser.add_argument(
        "--memory-bytes", required=True, type=int, help="Address space limit."
    )
    parser.add_argument(
        "--max-file-bytes", required=True, type=int, help="Largest file to write."
    )
    parser.add_argument(
        "--max-threads",
        required=True,
        type=int,
        help="Threads and processes of the process user.",
    )
    parser.add_argument(
        "--max-open-files", required=True, type=int, help="Open file descriptors."
    )
    parser.add_argument(
        "--cpus", required=True, help="Comma separated numbers of CPU cores."
    )
    parser.add_argument(
        "--bind-port",
        type=int,
        help="Only TCP port the process may bind, none when left out.",
    )
    parser.add_argument(
        "--program",
        dest="programs",
        action="append",
        default=[],
        help="Real path of a program the process may start, one option each.",
    )


def restrictProcess(arguments: argparse.Namespace) -> None:
    """
    Apply the limits of ``addLimitArguments`` to this process, then block new
    processes, except for the declared programs, and binding other TCP ports.

    :param arguments: Parsed arguments of the process.
    :type arguments: argparse.Namespace

    :raises OSError: When a limit, the cores, the filter or the Landlock
        ruleset cannot be set.
    :raises ValueError: When a limit is above the hard limit inherited or
        ``--cpus`` is not a list of numbers.
    """

    limits: dict[int, int] = {
        resource.RLIMIT_DATA: arguments.memory_bytes,
        resource.RLIMIT_FSIZE: arguments.max_file_bytes,
        resource.RLIMIT_NPROC: arguments.max_threads,
        resource.RLIMIT_NOFILE: arguments.max_open_files,
    }
    # Programs such as deno reserve far more address space than they use, and a
    # program cannot raise a limit it inherits
    if not arguments.programs:
        limits[resource.RLIMIT_AS] = arguments.memory_bytes
    limit: int
    value: int
    for limit, value in limits.items():
        resource.setrlimit(limit, (value, value))

    cpus: set[int] = {int(cpu) for cpu in arguments.cpus.split(",")}
    # The cores are set per thread, so every thread that already exists needs
    # them. Threads started later inherit them
    thread_id: str
    for thread_id in os.listdir("/proc/self/task"):
        os.sched_setaffinity(int(thread_id), cpus)

    installSeccompFilter(bool(arguments.programs))
    restrictWithLandlock(arguments.bind_port, arguments.programs)


class ReadyServer(uvicorn.Server):
    """
    Uvicorn server that tells the runner when it accepts connections.
    """

    async def startup(self, sockets: list[typing.Any] | None = None) -> None:
        """
        Start the server and send ``WRAPPER_READY_MARKER`` once it is up, unless it
        is being stopped already.

        :param sockets: Sockets passed on by uvicorn.
        :type sockets: list[Any] | None
        """

        await super().startup(sockets=sockets)
        # The service of a tool may have failed while the server was starting
        if self.started and not self.should_exit:
            writeMessage(constants.WRAPPER_READY_MARKER)
