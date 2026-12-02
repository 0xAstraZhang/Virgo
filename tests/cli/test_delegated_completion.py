"""A print run can outlive the generic idle timeout while joining a child."""

import io
import json
import sys
import threading
from types import SimpleNamespace

import pytest

from virgo.ai.providers import faux
from virgo.cli import main as cli
from virgo.harness import session as session_module

from tests.support.harness import tool_reply
from tests.support.shell import selected


@pytest.mark.parametrize(
    ("required", "background_service", "timeout"),
    [(True, False, None), (True, True, None), (False, False, None), (True, False, 600.0)],
    ids=["joined-child", "joined-child-with-service", "optional-child", "caller-deadline"],
)
def test_print_idle_deadline_only_bounds_optional_work(make_session, monkeypatch, python_command,
                                                       required, background_service, timeout):
    session = make_session("integrated child result")
    release = threading.Event()
    jobs = session.services["jobs"]
    if background_service:
        service = python_command("import time; time.sleep(60)", shell=selected(session))
        jobs.start_command(service, session.cwd)

    def bind(job):
        job.child_agent_id = "subagent-1"
        job.required_for_completion = required

    job = jobs.start_callable("child work", lambda signal: release.wait(3) and "child answer", on_created=bind)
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
        child_finished = required and timeout is None
        assert session.wait_idle(timeout) is (child_finished and not background_service)
        assert len(faux.CALLS["test"]) == int(child_finished)
        if child_finished:
            assert session.main.agent.last_text == "integrated child result"
    finally:
        release.set()
        assert job.done.wait(2)


def test_print_reports_required_question_left_unanswered(project, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    faux.script(
        "test",
        tool_reply("agent", {"description": "choose format", "prompt": "Ask for the output format"}),
        tool_reply("agent_send", {"agent_id": "parent", "kind": "question", "message": "Which format?"}),
        faux.reply("No further action."),
    )
    code = cli.main(["-p", "--format", "json", "-C", str(project), "-m", "faux/test",
                     "--permission", "no-limit", "delegate"])
    output = capsys.readouterr()
    assert code == 1
    assert "unanswered child questions" in output.err
    assert json.loads(output.out.splitlines()[-1])["complete"] is False
