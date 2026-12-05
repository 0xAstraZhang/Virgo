"""Extensions retain their recovery semantics and leave enough evidence to debug failures."""

from __future__ import annotations

import json

import pytest

from virgo.harness.extensions import EventBus

from tests.support.diagnostics import chained_error
from tests.support.persistence import diagnostic_records


def test_handler_failure_retains_cause_and_dispatch_context_without_interrupting_handlers():
    seen, records = [], []
    marker = object()
    bus = EventBus(on_diagnostic=lambda details, args: records.append((details, args)))

    def broken(value):
        raise chained_error("cannot prepare context", ValueError("missing extension configuration"))

    bus.on("context", broken)
    bus.on("context", lambda value: seen.append(value))
    assert bus.emit("context", marker) == []
    assert seen == [marker] and len(records) == 1
    details, args = records[0]
    assert args == (marker,)
    assert details["phase"] == "extension.handler"
    assert details["context"]["event"] == "context"
    assert details["context"]["handler"].endswith("broken")
    assert details["exception_type"] == "RuntimeError"
    assert [node["exception_type"] for node in details["cause_chain"]] == ["RuntimeError", "ValueError"]
    assert "broken" in details["traceback"]


@pytest.mark.parametrize("diagnostic_callback", [False, True])
def test_broken_reporter_does_not_stop_dispatch(diagnostic_callback, capsys):
    seen = []

    def fail_reporting(*args):
        raise OSError("reporting sink unavailable")

    bus = EventBus(on_diagnostic=fail_reporting) if diagnostic_callback else EventBus(on_error=fail_reporting)

    def broken():
        raise RuntimeError("original extension failure")

    bus.on("input", broken)
    bus.on("input", lambda: seen.append("still called"))
    bus.emit("input")
    assert seen == ["still called"]
    stderr = capsys.readouterr().err
    assert "original extension failure" in stderr and "reporting sink unavailable" in stderr
    assert "traceback" in stderr and "broken" in stderr


def test_standalone_event_bus_reports_traceback_without_debug_flag(monkeypatch, capsys):
    monkeypatch.delenv("VIRGO_DEBUG", raising=False)
    messages = []
    bus = EventBus(on_error=messages.append)

    def broken():
        raise RuntimeError("bad extension")

    bus.on("event", broken)
    bus.emit("event")
    assert "bad extension" in messages[0]
    assert '"traceback"' in capsys.readouterr().err


def test_extension_import_failure_is_saved_and_startup_continues(make_session, project):
    path = project / ".virgo" / "extensions" / "broken.py"
    path.parent.mkdir(parents=True)
    path.write_text('raise RuntimeError("extension import unavailable")\n')
    session = make_session()
    records = diagnostic_records(session.diagnostics.path)
    record = next(row for row in records if row["phase"] == "extension.load")
    assert record["context"]["extension"] == str(path)
    assert record["exception_type"] == "RuntimeError" and "<module>" in record["traceback"]
    assert record["error_id"] in session.ui.text
    assert str(session.paths.user / "logs") in session.ui.text


@pytest.mark.parametrize("exit_code", [0, 2, 3])
def test_real_command_hook_exit_status_records_context_without_private_payload(
    make_session, python_command, project, exit_code,
):
    from tests.support.harness import run_tool

    cmd = python_command(
        f"import sys; sys.stdout.write('private-output'); "
        f"sys.stderr.write('missing executable'); sys.exit({exit_code})"
    )
    session = make_session(
        persist=True, refresh_models=False,
        settings={"hooks": {"PreToolUse": [{"matcher": "write", "command": f"{cmd} # command-secret"}]}},
    )
    result = run_tool(session, "write note", "write", {"path": "note.txt", "content": "private-input"})
    records = [row for row in diagnostic_records(session.diagnostics.path) if row["phase"] == "extension.command_hook"]
    if exit_code == 2:
        assert result.is_error and "missing executable" in result.text()
        assert not (project / "note.txt").exists()
        assert not records
        return
    assert not result.is_error and (project / "note.txt").read_text() == "private-input"
    if exit_code == 0:
        assert not records
        return
    details = records[0]
    assert details["code"] == "HOOK_EXIT_FAILED"
    assert details["context"]["hook_index"] == 1
    assert details["context"]["tool_call_id"] == result.tool_call_id
    assert details["context"]["exit_code"] == exit_code
    raw = json.dumps(details)
    assert all(value not in raw for value in ("command-secret", "private-input", "private-output"))


def test_real_hook_timeout_keeps_stack_without_embedding_command(make_session, python_command):
    from tests.support.harness import run_tool

    cmd = python_command("import sys, time; print('private stdout'); print('private stderr', file=sys.stderr); time.sleep(5)")
    session = make_session(
        persist=True, refresh_models=False,
        settings={"hooks": {"PreToolUse": [{
            "matcher": "write",
            "command": f"{cmd} # command-with-private-credentials",
            "timeout": 0.05,
        }]}},
    )
    result = run_tool(session, "write note", "write", {"path": "note.txt", "content": "ok"})
    assert not result.is_error
    details = next(
        row for row in diagnostic_records(session.diagnostics.path) if row["phase"] == "extension.command_hook"
    )
    assert details["code"] == "HOOK_TIMEOUT" and details["context"]["timeout_seconds"] == 0.05
    assert "_run_hook" in details["traceback"] and "timeout" in details["traceback"]
    assert all(value not in json.dumps(details) for value in (
        "command-with-private-credentials", "private stdout", "private stderr",
    ))


def test_real_hook_with_broken_diagnostic_storage_preserves_failure_on_stderr(
    make_session, python_command, capsys,
):
    from tests.support.harness import RecordingUI, run_tool

    class BrokenUI(RecordingUI):
        def print(self, text, style=None):
            raise RuntimeError("reporter unavailable")

    cmd = python_command("import sys; sys.exit(3)")
    session = make_session(
        ui=BrokenUI(), persist=True, refresh_models=False,
        settings={"hooks": {"PreToolUse": [{"matcher": "write", "command": f"{cmd} # private-command"}]}},
    )
    session.diagnostics.close()
    session.diagnostics.path.mkdir(parents=True)
    result = run_tool(session, "write note", "write", {"path": "note.txt", "content": "ok"})
    assert not result.is_error
    stderr = capsys.readouterr().err
    assert "Command hook exited with status 3" in stderr
    assert "private-command" not in stderr
