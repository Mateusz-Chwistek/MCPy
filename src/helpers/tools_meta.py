import collections.abc
import dataclasses
import pathlib
import socket
import subprocess
import threading

from .restart_helpers import RestartCounter
from .tools_helpers import Tool


@dataclasses.dataclass
class ToolMeta:
    """
    Runtime state of a prepared tool, kept by the runner.
    """

    user_name: str
    # May be missing when the tool has no requirements, or hold packages of
    # its earlier ones
    packages_dir: pathlib.Path
    # Copy of the tool folder that the tool process runs from
    code_dir: pathlib.Path
    tool: Tool
    # Running tool process, None until the tool is started
    process: subprocess.Popen[bytes] | None = None
    # None once the unavailable process holds the only copy
    listen_socket: socket.socket | None = None
    # False once the tool is given up
    is_available: bool = True
    restart_counter: RestartCounter = dataclasses.field(default_factory=RestartCounter)
    # Thread that waits for the process to end and restarts it
    watch_thread: threading.Thread | None = None
    # Set once the tool is being stopped for good
    stopping: threading.Event = dataclasses.field(default_factory=threading.Event)
    # Held while a process is started or its state changes
    start_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    # Number of the current process, raised on every start
    generation: int = 0
    # True while the current process accepts calls
    is_ready: bool = False
    # Set when the proxy killed the process, such a restart is not counted
    kill_requested: bool = False
    # Called after the tool became ready, ended or was given up
    on_change: collections.abc.Callable[[], None] | None = None
