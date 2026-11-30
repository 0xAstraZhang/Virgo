"""Drive selected shell tools through a real session and the faux model."""
from __future__ import annotations

import base64
import shlex
import sys

from virgo.ai.providers import faux
from virgo.ai.types import ToolResultMessage


def python_command(shell, code):
    payload = base64.b64encode(code.encode()).decode()
    command = f"import base64;exec(base64.b64decode('{payload}'))"
    if shell.tool_name == "powershell":
        return "& '" + sys.executable.replace("'", "''") + "' -c '" + command.replace("'", "''") + "'"
    return shlex.join([sys.executable, "-c", command])


def selected(session):
    return session.services["shell"].current


def result(session):
    return next(m for m in reversed(session.main.messages) if isinstance(m, ToolResultMessage))


def invoke(session, command, **kwargs):
    faux.push("test", faux.reply(tools=[(selected(session).tool_name, {"command": command, **kwargs})]), faux.reply("done"))
    session.prompt("Run the requested command")
    return result(session)
