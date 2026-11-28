import pathlib
import sys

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
        ``LOG_VERBOSE_LEVELS``. ``NONE`` leaves the console without logs.
    :type verbose_level: str
    """

    log_directory: pathlib.Path = pathlib.Path(LOG_DIR)
    log_directory.mkdir(parents=True, exist_ok=True)
    log_directory.chmod(LOG_DIR_MODE)

    # Drops the default sink of loguru
    loguru.logger.remove()
    console_level: str | None = LOG_VERBOSE_LEVELS[verbose_level]
    if console_level is not None:
        loguru.logger.add(sys.stderr, level=console_level, diagnose=LOG_DIAGNOSE)
    loguru.logger.add(
        str(log_directory / "log-{time:YYYY-MM-DD}.log"),
        level=LOG_LEVEL,
        rotation=LOG_ROTATION_SIZE,
        retention=LOG_KEEP_LAST_LOGS,
        diagnose=LOG_DIAGNOSE,
    )
