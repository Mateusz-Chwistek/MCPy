# MCPy tool checker

Checks an MCPy tool folder before you hand the tool to the user.

Before the first run, install the packages from requirements.txt into the Python
the user wants to use (Python 3.14, like the server). If you are not allowed to
install packages, ask the user to install them and tell you which Python to use.
Tools with a requirements.txt also need `uv` on PATH.

Run tool_checker.py with that Python and pass the path to the tool folder (the
folder, not tool.py). Fix everything under CRITICAL, then run it again. For every
WARNING either fix it or tell the user why it is intended.
