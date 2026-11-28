import logging

# A bigger tool: manifest.json with "timeout", "port" and "limits", requirements.txt
# with its own packages, a web panel and code split into a helpers folder.
# Import your own modules with relative imports (the leading dot)
from .helpers import panel, storage

#################### Logging ####################

# Log with the standard logging module or print, both reach the server log with the
# tool name added
logger: logging.Logger = logging.getLogger(__name__)


# Called on every tool call. It must finish within the "timeout" of manifest.json,
# otherwise the whole tool process is restarted, its panel included
def runTool() -> str:
    """
    Return the greeting text, as last set in the panel.

    :return: The greeting text.
    :rtype: str
    """

    logger.info("Returning the greeting text")
    return storage.greeting_text


# Optional. Started once in a thread next to runTool, so both share variables, files
# and memory. It must never return: when the service ends, the whole tool process
# is ended and restarted
def runService() -> None:
    """
    Start the web panel and block until it stops.
    """

    panel.run()
