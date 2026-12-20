import logging
import os
import pathlib

# dotenv comes with the server, it does not belong in requirements.txt
import dotenv

#################### Logging ####################

# Log with the standard logging module or print, both reach the server log with the
# tool name added
logger: logging.Logger = logging.getLogger(__name__)

#################### Settings ####################

# Settings and secrets of a tool belong in a .env file next to its tool.py. Other
# tools cannot read it, and no variable of compose.yaml or config/.env reaches a tool.
# Copy .env.example to .env to try it, a change works after a restart of the server.
# A missing file is fine, the fallbacks below are used then
dotenv.load_dotenv(pathlib.Path(__file__).parent.parent / ".env")

# Text of a tool that has saved nothing yet
DEFAULT_TEXT: str = os.environ.get("GREETING_DEFAULT_TEXT", "hello")

#################### Storage ####################

# Save files with relative paths. A tool runs in its own data folder, which survives
# restarts and which other tools cannot read. Its code folder is read-only
TEXT_FILE: pathlib.Path = pathlib.Path("greeting.txt")


def loadText() -> str:
    """
    Read the saved greeting text from the file.

    :return: The saved text, or ``DEFAULT_TEXT`` when none was saved yet.
    :rtype: str
    """

    if not TEXT_FILE.is_file():
        logger.info("No saved greeting text, using the default")
        return DEFAULT_TEXT
    logger.info("Loaded the saved greeting text")
    return TEXT_FILE.read_text(encoding="utf-8")


#################### State ####################

# The panel changes this variable and runTool sees the new value at once, because both
# run in one process. A restart clears memory, so the value is also kept in a file
greeting_text: str = loadText()


def saveText(text: str) -> None:
    """
    Change the greeting text right away and keep it for the next start.

    :param text: The new text.
    :type text: str
    """

    global greeting_text
    greeting_text = text

    temporary_file: pathlib.Path = TEXT_FILE.with_suffix(".tmp")
    temporary_file.write_text(text, encoding="utf-8")
    temporary_file.replace(TEXT_FILE)
