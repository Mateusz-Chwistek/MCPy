import collections.abc
import pathlib
import sys
import threading

import loguru

from .constants import (
    LOG_DIAGNOSE,
    LOG_DIR,
    LOG_DIR_MODE,
    LOG_KEEP_LAST_LOGS,
    LOG_LEVEL,
    LOG_ROTATION_SIZE,
    LOG_VERBOSE_LEVELS,
)


def setupLogger(verbose_level: str) -> None:
    """
    Set up loguru with a console sink and a rotating file sink in ``LOG_DIR``.

    :param verbose_level: Value of ``MCP_VERBOSE_LEVEL``, a key of
        ``LOG_VERBOSE_LEVELS`` in any letter case. ``NONE`` leaves the console without logs.
    :type verbose_level: str
    """

    log_directory: pathlib.Path = pathlib.Path(LOG_DIR)
    log_directory.mkdir(parents=True, exist_ok=True)
    log_directory.chmod(LOG_DIR_MODE)

    # Drops the default sink of loguru
    loguru.logger.remove()
    console_level: str | None = LOG_VERBOSE_LEVELS[verbose_level.upper()]
    if console_level is not None:
        loguru.logger.add(sys.stderr, level=console_level, diagnose=LOG_DIAGNOSE)
    loguru.logger.add(
        str(log_directory / "log-{time:YYYY-MM-DD}.log"),
        level=LOG_LEVEL,
        rotation=LOG_ROTATION_SIZE,
        retention=LOG_KEEP_LAST_LOGS,
        diagnose=LOG_DIAGNOSE,
    )
    _removeOldLogs(log_directory)


def _removeOldLogs(log_directory: pathlib.Path) -> None:
    """
    Keep only the newest ``LOG_KEEP_LAST_LOGS`` log files, the one just opened
    included.

    loguru removes old files only when a file reaches ``LOG_ROTATION_SIZE``, so
    without this every start on a new day would add a file that is never removed.

    :param log_directory: Folder of the log files.
    :type log_directory: pathlib.Path

    :raises OSError: When a file cannot be removed.
    """

    # Newest first, by the time of the last write, the same order loguru uses
    log_files: list[pathlib.Path] = sorted(
        log_directory.glob("log-*.log"),
        key=lambda log_file: log_file.stat().st_mtime,
        reverse=True,
    )
    log_file: pathlib.Path
    for log_file in log_files[LOG_KEEP_LAST_LOGS:]:
        log_file.unlink()
        loguru.logger.info("Removed old log file {}", log_file.name)


def setThreadErrorHandler(on_error: collections.abc.Callable[[], None]) -> None:
    """
    Log every exception nobody caught in a thread, then call ``on_error``.

    :param on_error: Called in the thread that failed, after the log record.
    :type on_error: Callable[[], None]
    """

    def handleThreadError(arguments: threading.ExceptHookArgs) -> None:
        """
        Log the exception with its thread and traceback.

        :param arguments: Exception details passed by the threading module.
        :type arguments: threading.ExceptHookArgs
        """

        thread_name: str = arguments.thread.name if arguments.thread else "unknown"
        loguru.logger.opt(exception=arguments.exc_value).critical(
            "Thread {!r} failed, shutting down: {!r}",
            thread_name,
            arguments.exc_value,
        )
        on_error()

    threading.excepthook = handleThreadError
