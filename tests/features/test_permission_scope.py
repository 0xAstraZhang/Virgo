"""Session grants bind to (conversation, mode, path prefix) without brittle arg/inode hashes."""

from __future__ import annotations

import threading

import pytest

from virgo.agent.types import ToolContext

from tests.support.execution import request_permission
from tests.support.harness import RecordingUI, run_tool


@pytest.mark.parametrize("change", ["arguments", "environment", "run", "inode_replace", "cwd"])
def test_session_grant_survives_benign_changes_e2e(broker_session, tmp_path, monkeypatch, change):
    session = broker_session(ui=RecordingUI(["y"]))
    target = tmp_path / "external.txt"
    target.write_text("original")
    args = {"path": str(target), "content": "ok"}
    assert not request_permission(session, "write", args).is_error

    write_args = dict(args)
    if change == "arguments":
        write_args["content"] = "updated-content"
    elif change == "environment":
        monkeypatch.setenv("GRANT_ENV_CHANGED", "1")
    elif change == "inode_replace":
        replacement = tmp_path / "replacement.txt"
        replacement.write_text("atomic-save")
        replacement.replace(target)
    elif change == "cwd":
        session.bus.on("tool_call", lambda ev, _s: setattr(ev, "cwd", tmp_path), priority=200)

    assert not run_tool(session, "write once", "write", write_args).is_error
    assert not run_tool(session, "write twice", "write", write_args).is_error
    assert target.read_text() == write_args["content"]
    assert len(session.ui.questions) == 1


@pytest.mark.parametrize("boundary", ["origin", "mode", "revoke", "sibling"])
def test_session_grant_isolation_e2e(broker_session, tmp_path, boundary):
    session = broker_session(ui=RecordingUI(["y"]))
    granted = tmp_path / "granted.txt"
    args = {"path": str(granted), "content": "ok"}
    assert not request_permission(session, "write", args).is_error

    provider = session.services["execution"]
    check_path = tmp_path / "unapproved-sibling.txt" if boundary == "sibling" else granted
    if boundary == "origin":
        session.new_session()
    elif boundary == "mode":
        provider.select_mode("read-only")
    elif boundary == "revoke":
        provider.revoke()

    result = run_tool(session, "blocked write", "write", {"path": str(check_path), "content": "blocked"})
    assert result.is_error
    assert not check_path.exists()
    # The previous grant did not carry over, so the broker had to prompt again (and RecordingUI denied with 'n').
    assert len(session.ui.questions) == 2


def test_overlapping_dispatches_share_grants_e2e(broker_session, tmp_path):
    session = broker_session(ui=RecordingUI(["y", "y"]))
    paths = []
    for filename in ("one.txt", "two.txt"):
        path = (tmp_path / filename).resolve()
        path.write_text(filename)
        paths.append(str(path))
        args = {"path": str(path)}
        assert not request_permission(session, "read", args, permissions={"read_paths": [str(path)]}).is_error
        result = run_tool(session, f"read {filename}", "read", args)
        assert not result.is_error and filename in result.text()
    context = ToolContext("label", session.cwd, threading.Event(), origin=session.main.origin)
    policy = session.services["execution"].for_context(context)
    assert set(paths).issubset(set(policy.resources.read_paths))
