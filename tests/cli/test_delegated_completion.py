"""Print mode finishes once the delegated answer reaches the parent."""

import io
import json
import sys

import pytest

from virgo.ai.providers import faux
from virgo.cli import main as cli

from tests.support.harness import tool_reply


@pytest.mark.parametrize("background", [False, True])
def test_print_delivers_foreground_answer_or_background_notification(project, monkeypatch, capsys, background):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    deliveries = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            return faux.reply("Child finding.")
        for message in ctx.messages:
            if "Child finding." in message.text():
                deliveries.append(message.role)
                return faux.reply("Integrated the finding.")
        if any(message.role == "toolResult" for message in ctx.messages):
            return faux.reply("Started the review.")
        return tool_reply("agent", {"description": "Review", "prompt": "Inspect the report.", "background": background})

    faux.handler("test", respond)
    code = cli.main(["-p", "--format", "json", "-C", str(project), "-m", "faux/test",
                     "--permission", "no-limit", "delegate"])
    output = capsys.readouterr()
    assert code == 0, output.err
    assert json.loads(output.out.splitlines()[-1])["complete"] is True
    assert deliveries == ["user" if background else "toolResult"]
