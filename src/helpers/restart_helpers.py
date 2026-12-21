import threading
import time

from .constants import WRAPPER_MAX_RESTARTS, WRAPPER_STABLE_TIME


class RestartCounter:
    """
    Counter of the restarts in a row of a tool or proxy process.
    """

    def __init__(self) -> None:
        """
        Create a counter with no restarts.
        """

        # Restarts since the last process that worked long enough
        self.count: int = 0
        # time.monotonic() when the current process was ready, None before that
        self._ready_since: float | None = None
        # markReady and countRestart run in different threads
        self._lock: threading.Lock = threading.Lock()

    def markReady(self) -> None:
        """
        Note that the current process is ready, which starts its working time.
        """

        with self._lock:
            self._ready_since = time.monotonic()

    def countRestart(self, is_counted: bool = True) -> bool:
        """
        Count the restart after the current process ended, unless the restarts in a
        row are used up.

        :param is_counted: False after a kill at the request of the proxy, which
            does not count.
        :type is_counted: bool

        :return: True when the process may be restarted, False when it has
            to be given up.
        :rtype: bool
        """

        with self._lock:
            if (
                self._ready_since is not None
                and time.monotonic() - self._ready_since >= WRAPPER_STABLE_TIME
            ):
                self.count = 0
            self._ready_since = None

            if not is_counted:
                return True
            if self.count >= WRAPPER_MAX_RESTARTS:
                return False
            self.count += 1
            return True
