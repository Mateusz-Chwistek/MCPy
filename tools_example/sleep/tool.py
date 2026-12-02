import time
from datetime import datetime
from typing import Annotated

# pydantic comes with the server, no requirements.txt is needed for it
from pydantic import Field

# This is the smallest possible tool: a folder with manifest.json and tool.py.
# The folder name is the tool name. The model sees only the description and the
# parameters of manifest.json, not the docstrings of this file


# Every tool needs a runTool function. Its arguments are the parameters of
# manifest.json, and what it returns is the answer the model gets. A raised
# exception reaches the model as an error without its message, see the greeting
# example for ToolError. This manifest has no "timeout", so the server never cuts a
# call off. Limits such as "maximum" in manifest.json only tell the model, the ones
# in the signature are enforced
def runTool(seconds: Annotated[float, Field(ge=0, le=60)]) -> str:
    """
    Wait, then report the current date and time.

    :param seconds: Seconds to wait before answering.
    :type seconds: float

    :return: How long the tool waited and the date and time after waiting.
    :rtype: str
    """

    time.sleep(seconds)
    now: str = datetime.now().astimezone().isoformat(timespec="seconds")
    return f"Slept {seconds} s, it is now {now}"
