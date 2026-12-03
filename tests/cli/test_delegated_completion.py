"""A print run can outlive the generic idle timeout while joining a child."""

import io
import itertools
import json
import sys
import threading
from types import SimpleNamespace

import pytest

from virgo.ai.providers import faux
from virgo.cli import main as cli
from virgo.harness import session as session_module

from tests.support.harness import run_turn, tool_reply, tool_results
from tests.support.shell import selected


@pytest.mark.parametrize(
    ("wait_args", "background_service", "idle_timeout", "expect_delivery"),
    [({}, False, None, True), ({"mode": "all"}, True, None, True), ({"mode": "any"}, False, None, False),
     ({"timeout": 600}, False, None, False), ({}, False, 600.0, False)],
    ids=["default-all", "all-with-service", "any", "explicit-tool-timeout", "caller-idle-deadline"],
)
def test_print_idle_deadline_only_bounds_optional_work(make_session, monkeypatch, python_command,
                                                       wait_args, background_service, idle_timeout, expect_delivery):
    session = make_session()
    release = threading.Event()
    jobs = session.services["jobs"]
    if background_service:
        service = python_command("import time; time.sleep(60)", shell=selected(session))
        jobs.start_command(service, session.cwd)

    def steer(event, runtime):
        if event.type == "tool_execution_start" and event.tool_name == "agent_wait":
            assert session.steer("Report current progress.")

    session.bus.on("agent_event", steer)
    job = jobs.start_callable("child work", lambda signal: release.wait(5) and "child answer",
                              on_created=lambda j: setattr(j, "child_agent_id", "subagent-1"))
    run_turn(session, "Wait for the child.", ("agent_wait", {"job_ids": [job.id], **wait_args}), "Still running.")
    assert tool_results(session)[-1].details["wait_ended"] == "user_input"
    faux.push("test", faux.reply("integrated child result"))
    calls_before_idle = len(faux.CALLS["test"])
    elapsed = 0.0
    monkeypatch.setattr(session_module, "time", SimpleNamespace(monotonic=lambda: elapsed))

    def advance(_seconds):
        nonlocal elapsed
        if elapsed == 0:
            elapsed = 601.0
            return
        release.set()
        assert job.done.wait(2)

    monkeypatch.setattr(session._wakeup, "wait", advance)
    try:
        assert session.wait_idle(idle_timeout) is (expect_delivery and not background_service)
        assert len(faux.CALLS["test"]) - calls_before_idle == int(expect_delivery)
        if expect_delivery:
            assert session.main.agent.last_text == "integrated child result"
            notes = [m.text() for m in session.main.messages if getattr(m, "kind", None) == "notification"]
            assert len(notes) == 1 and "child answer" in notes[0]
    finally:
        release.set()
        assert job.done.wait(2)


@pytest.mark.parametrize("background", [False, True], ids=["foreground", "background-default-join"])
def test_print_reports_required_question_left_unanswered(project, monkeypatch, capsys, background):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    # Cross the idle deadline without spending ten minutes on a missing join.
    ticks = itertools.count(step=601)
    monkeypatch.setattr(session_module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    questions = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            return tool_reply("agent_send", {"agent_id": "parent", "kind": "question", "message": "Which format?"})
        for receipt in reversed(ctx.messages):
            if getattr(receipt, "tool_name", None) in {"agent", "agent_wait"}:
                body = json.loads(receipt.text())
                if body.get("questions"):
                    questions.extend(body["questions"])
                    return faux.reply("No further action.")
                return tool_reply("agent_wait", {"job_ids": [body["job_id"]]})
        return tool_reply("agent", {"description": "choose format", "prompt": "Ask for the output format",
                                   "background": background})

    faux.handler("test", respond)
    code = cli.main(["-p", "--format", "json", "-C", str(project), "-m", "faux/test",
                     "--permission", "no-limit", "delegate"])
    output = capsys.readouterr()
    assert code == 1
    assert "unanswered child questions" in output.err
    assert questions[0]["message_id"] in output.err
    assert json.loads(output.out.splitlines()[-1])["complete"] is False
