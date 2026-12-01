"""Model-requested checkpoints through a persisted AgentSession and its next model request."""

from __future__ import annotations

import pytest

from virgo.ai.types import AssistantMessage, ToolCall, ToolResultMessage, Usage, UserMessage
from virgo.harness.store import SessionStore

from tests.support.harness import calls, install_responses, run_tool, run_turn


@pytest.mark.parametrize("focus,auto_due", [(None, False), ("catalog identifiers", True)])
def test_requested_checkpoint_retains_unread_batch_steering_and_state(make_session, project, monkeypatch, focus, auto_due):
    pending = "Validate the exact catalog identifiers"
    steering = "Use both receipts for the catalog check."
    settings = {"execution": {"mode": "read-only"}, "compaction": {"keepRecentTokens": 1}}
    session = make_session(
        ("todo_write", {"todos": [{"content": pending, "status": "pending"}]}),
        "Earlier catalog work. " * 200,
        first_prompt="Plan the catalog review", persist=True, approval="never", settings=settings,
    )
    (project / "catalog.txt").write_text("CATALOG=000017\n", encoding="utf-8")
    tool_calls = [
        ToolCall("checkpoint", "compact_context", {"focus": focus} if focus else {}),
        ToolCall("catalog", "read", {"path": "catalog.txt"}),
    ]

    # Queue user input at the same point a UI can steer an active tool batch.
    def steer_at_batch_end(event, _runtime):
        if any(result.tool_call_id == "catalog" for result in event.tool_results):
            session.steer(steering)
            if auto_due:
                session.settings.set("compaction.triggerTokens", 1)

    session.bus.on("turn_end", steer_at_batch_end)
    on_disk = []
    session.bus.on("before_compact", lambda _rt: on_disk.append(SessionStore.load(session.store.path).build_context()))
    # Even over the window, a model-requested summary must retain the whole unread batch.
    usage = Usage(input=session.model.context_window + 1) if auto_due else Usage()
    with monkeypatch.context() as patch:
        seen = install_responses(
            patch, AssistantMessage(tool_calls, stop_reason="tool_use", usage=usage),
            "Earlier catalog work is complete.", "Catalog 000017 checked.",
        )
        session.prompt("Read the catalog and request a checkpoint.")

    entry = session.store.last_compaction()
    assert entry is not None and entry["reason"] == "model_requested"
    assert len(seen) == 3
    assert "compact_context" in [tool.name for tool in seen[0][1].tools]
    summary, resumed_turn = seen[1][1], seen[2][1]
    assert summary.messages[-1].kind == "compaction_prompt"
    if focus:
        assert focus in summary.messages[-1].text()
    assert not any(isinstance(m, ToolResultMessage) and m.tool_call_id == "catalog" for m in summary.messages)
    assert all(m.text() != steering for m in summary.messages)

    (before_messages, before_ids), = on_disk
    batch_start = next(i for i, m in enumerate(before_messages)
                       if isinstance(m, AssistantMessage) and m.tool_calls() == tool_calls)
    batch = before_messages[batch_start:]
    assert [m.tool_call_id for m in batch[1:3]] == ["checkpoint", "catalog"]
    assert all(not m.is_error for m in batch[1:3])
    assert "registered" in batch[1].text().lower() and "completed" not in batch[1].text().lower()
    assert "CATALOG=000017" in batch[2].text()
    assert batch[3].text() == steering
    assert before_ids[batch_start:] == entry["kept_ids"][-len(batch):]

    retained_start = next(i for i, m in enumerate(resumed_turn.messages)
                          if isinstance(m, AssistantMessage) and m.tool_calls() == tool_calls)
    assert [m.text() for m in resumed_turn.messages[retained_start:retained_start + len(batch)]] == [m.text() for m in batch]
    assert any(isinstance(m, UserMessage) and m.kind == "notification" and "completed" in m.text().lower()
               for m in resumed_turn.messages[retained_start + len(batch):])
    assert pending in resumed_turn.system
    assert session.main.permission_snapshot.mode.id == "read-only"

    restored = make_session(session=session.store.path, settings=settings, approval="never")
    assert restored.main.ids == session.main.ids
    assert [m.text() for m in restored.main.messages] == [m.text() for m in session.main.messages]
    assert pending in restored.main.request_context(restored.main.messages).system
    denied = run_tool(restored, "Verify this write is blocked", "write", {"path": "forbidden", "content": "blocked"})
    assert denied.is_error and not (project / "forbidden").exists()


@pytest.mark.parametrize("boundary", ["turn_end", "runtime_request"])
def test_abort_after_registration_reports_cancelled_without_replaying_on_resume(make_session, boundary):
    session = make_session("Earlier answer.", first_prompt="Earlier work.", persist=True)

    def cancel_after_batch(event, _runtime):
        if any(result.tool_name == "compact_context" for result in event.tool_results):
            session.abort()

    def cancel_before_dispatch(runtime):
        if any(isinstance(m, ToolResultMessage) and m.tool_name == "compact_context" for m in runtime.messages):
            session.abort()

    if boundary == "turn_end":
        session.bus.on(boundary, cancel_after_batch)
    else:
        session.bus.on(boundary, cancel_before_dispatch)
    run_turn(session, "Stop before the summary.", ("compact_context", {}), reset=True)
    assert len(calls()) == 1
    assert session.store.last_compaction() is None
    before, ids = session.store.build_context()
    receipt, = [m for m in before if isinstance(m, ToolResultMessage)]
    assert receipt.tool_name == "compact_context" and not receipt.is_error
    notice, = [m for m in before if isinstance(m, UserMessage) and m.kind == "notification"]
    assert "cancelled" in notice.text().lower()
    resumed = make_session(session=session.store.path)
    assert resumed.main.ids == ids
    run_turn(resumed, "Continue normally.", "Continuing.", reset=True)
    assert len(calls()) == 1 and resumed.store.last_compaction() is None
    assert any(m["content"] == notice.content for m in calls()[0]["messages"])


def test_resume_after_committing_checkpoint_before_outcome_does_not_repeat_summary(make_session):
    settings = {"compaction": {"keepRecentTokens": 1}}
    session = make_session("Earlier answer.", first_prompt="Earlier work.", persist=True, settings=settings)
    # Snapshot the real journal at the boundary where a process could stop after the
    # checkpoint record reaches disk and before the notification is appended.
    snapshots = []
    session.bus.on("compact", lambda runtime, _summary: snapshots.append(runtime.store.path.read_bytes()))
    run_turn(session, "Checkpoint.", ("compact_context", {}), "Summary.", "Continuing.")
    checkpoint = session.store.last_compaction()
    assert checkpoint and checkpoint["reason"] == "model_requested"
    journal = session.store.path
    session.shutdown()
    snapshot, = snapshots
    journal.write_bytes(snapshot)
    resumed = make_session(session=journal, settings=settings)
    assert not any(isinstance(m, UserMessage) and m.kind == "notification" and 'source="compaction"' in m.text()
                   for m in resumed.main.messages)
    run_turn(resumed, "Continue after reopening.", "Next task.", reset=True)
    assert len(calls()) == 1 and resumed.store.last_compaction()["id"] == checkpoint["id"]
    assert any(m.get("kind") == "notification" and "completed" in str(m["content"]).lower()
               for m in calls()[0]["messages"])


def test_child_turn_limit_reports_a_registered_request_without_summarizing(make_session):
    session = make_session(persist=True, settings={"subagents": {"maxTurns": 1}})
    run_turn(session, "Delegate", ("agent", {"prompt": "Prepare a checkpoint.", "description": "review"}),
             ("compact_context", {}), "Done")
    child = session.subagent_store_for().get("subagent-1")
    history, _ = child.store.build_context()
    assert child.store.last_compaction() is None
    assert any(isinstance(m, UserMessage) and m.kind == "notification" and "turn limit" in m.text() for m in history)
    assert any(isinstance(m, ToolResultMessage) and m.details.get("status") == "turn_limit" for m in session.main.messages)
