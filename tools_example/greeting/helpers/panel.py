import logging
import pathlib

import flask

from . import storage

#################### Logging ####################

# Log with the standard logging module or print, both reach the server log with the
# tool name added
logger: logging.Logger = logging.getLogger(__name__)

#################### Panel ####################

# A panel must listen on 0.0.0.0 and its port has to be published in
# compose.override.yaml, otherwise it cannot be opened from outside the container.
# The panel has no authentication of its own, MCP_AUTH_TOKEN does not protect it
SERVICE_HOST: str = "0.0.0.0"

# Must be the "port" of manifest.json, a tool cannot listen on any other port
SERVICE_PORT: int = 8001

# Files shipped with the tool need a path built from __file__, because the working
# directory is the data folder, not the tool folder
TEMPLATES_DIR: pathlib.Path = pathlib.Path(__file__).parent / "templates"

# Web app of the panel, flask comes from requirements.txt of the tool
app: flask.Flask = flask.Flask(__name__, template_folder=TEMPLATES_DIR)


@app.get("/")
def showText() -> str:
    """
    Show the current greeting text in a form.

    :return: HTML of the panel.
    :rtype: str
    """

    return flask.render_template("index.html", text=storage.greeting_text)


@app.post("/")
def saveText() -> flask.Response:
    """
    Set the text sent by the form and show the panel again.

    :return: Redirect back to the panel.
    :rtype: flask.Response
    """

    storage.saveText(flask.request.form["text"])
    logger.info("Greeting text changed")
    return flask.redirect("/")


def run() -> None:
    """
    Start the panel with the development server of Flask, enough for an
    example, and block until it stops.
    """

    logger.info("Greeting panel listening on %s:%d", SERVICE_HOST, SERVICE_PORT)
    app.run(host=SERVICE_HOST, port=SERVICE_PORT)
