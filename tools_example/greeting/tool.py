import logging

# fastmcp comes with the server, it does not belong in requirements.txt
from fastmcp.exceptions import ToolError

# A bigger tool: manifest.json with "timeout", "resend", "port" and "limits",
# requirements.txt with its own packages, settings in a .env file, a web panel and
# code split into a helpers folder.
# Import your own modules with relative imports (the leading dot)
from .helpers import panel, storage

#################### Logging ####################

# Log with the standard logging module or print, both reach the server log with the
# tool name added
logger: logging.Logger = logging.getLogger(__name__)


# Called on every tool call. It must finish within the "timeout" of manifest.json,
# otherwise the whole tool process is restarted, its panel included.
# "resend": true (the default) lets the server run a call again when the process
# ended in the middle of it. Set it to false when running twice would do harm, e.g.
# for a tool that sends a message. Reading a text twice does none
def runTool() -> str:
    """
    Return the greeting text, as last set in the panel.

    :return: The greeting text.
    :rtype: str

    :raises ToolError: When the greeting text is empty.
    """

    # Of any other exception the model only learns that the call failed. The message
    # of a ToolError reaches it, so use it to say what went wrong and what to do
    if not storage.greeting_text.strip():
        raise ToolError(
            "The greeting text is empty, ask the user to set it in the web panel"
        )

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
