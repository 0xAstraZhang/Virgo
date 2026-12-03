import json
import threading

from virgo.agent.types import ToolContext

from tests.support.harness import run_turn, tool_reply, tool_results


def lookup(session):
    run_turn(session, "把此对话轨迹的文件位置发我", tool_reply("session_info", {}), "Done")
    result, = tool_results(session)
    assert result.tool_name == "session_info" and not result.is_error, result.text()
    info = json.loads(result.text())
    session.commands.get("session").fn(session, "")
    assert info["session_id"] in session.ui.lines[-1]
    assert (info["transcript_path"] or session.t("harness.session.memory")) in session.ui.lines[-1]
    window = info.pop("context_window")
    remaining = info.pop("estimated_remaining_tokens")
    assert window == session.main.model.context_window
    assert 0 <= remaining < window
    return info


def test_session_info_matches_current_transcript_after_switch(make_session):
    session = make_session(persist=True)
    first = lookup(session)
    assert first == {"session_id": session.store.id, "transcript_path": str(session.store.path)}
    session.new_session()
    second = lookup(session)
    assert second == {"session_id": session.store.id, "transcript_path": str(session.store.path)}
    assert first != second
    child = session.create_runtime("worker", "subagent", parent=session.main)
    try:
        ctx = ToolContext("info", child.cwd, threading.Event(), agent=child.name, origin=child.origin)
        info = json.loads(session.tool("session_info", role="subagent").execute({}, ctx).as_text())
        assert set(info) == {"context_window", "estimated_remaining_tokens"}
        assert info["context_window"] == child.model.context_window
    finally:
        session.release_runtime(child)


def test_memory_only_session_has_no_transcript_path(make_session):
    session = make_session()
    assert lookup(session) == {"session_id": session.store.id, "transcript_path": None}


def test_unbound_query_cannot_borrow_the_selected_session(make_session):
    session = make_session(persist=True)
    ctx = ToolContext("unbound", session.cwd, threading.Event())
    result = session.tool("session_info").execute({}, ctx)
    assert result.is_error
    assert session.store.id not in result.as_text()

def test_context_budget_handles_unknown_and_exhausted_windows(make_session, monkeypatch):
    session = make_session()
    context = ToolContext("budget", session.cwd, threading.Event(), origin=session.main.origin)
    tool = session.tool("session_info")
    monkeypatch.setattr(session.main.model, "context_window", 0)
    unknown = json.loads(tool.execute({}, context).as_text())
    assert unknown["context_window"] is None and unknown["estimated_remaining_tokens"] is None
    monkeypatch.setattr(session.main.model, "context_window", 1)
    exhausted = json.loads(tool.execute({}, context).as_text())
    assert exhausted["context_window"] == 1 and exhausted["estimated_remaining_tokens"] == 0
