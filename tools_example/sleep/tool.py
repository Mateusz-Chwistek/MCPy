import time
from datetime import datetime

# This is the smallest possible tool: a folder with manifest.json and tool.py.
# The folder name is the tool name. The model sees only the description and the
# parameters of manifest.json, not the docstrings of this file


# Every tool needs a runTool function. Its arguments are the parameters of
# manifest.json, and what it returns is the answer the model gets. A raised
# exception reaches the model as an error. This manifest has no "timeout", so the
# server never cuts a call off
def runTool(seconds: float) -> str:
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
