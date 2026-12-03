"""Sub-agents start from a fresh context with only their own tools."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from virgo.ai.providers import faux
from virgo.ai.types import ToolResultMessage, message_from_dict

from tests.support.harness import run_turn, tool_reply, tool_results


def test_parent_receives_delegation_template(make_session):
    context = make_session().main.request_context([])
    tool = next(tool for tool in context.tools if tool.name == "agent")
    prompt = tool.parameters["properties"]["prompt"]
    assert prompt["type"] == "string"
    headings = [line for line in prompt["description"].splitlines() if line.startswith("## ")]
    assert headings == ["## Task", "## Constraints", "## Expected result"]
    assert "session-wide" in prompt["description"]


def test_subagent_fresh_context_and_no_recursion(make_session):
    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            assert "agent" not in [t.name for t in ctx.tools]
            assert len(ctx.messages) in (1, 3)  # fresh context: just the task (+ its own tool round)
            if len(ctx.messages) == 1:
                return faux.reply(tools=[("glob", {"pattern": "*"})])
            return faux.reply("sub result: found files")
        return None

    s = make_session()
    faux.push(
        "test",
        faux.reply(tools=[("agent", {"description": "look", "prompt": "find files"})]),
    )
    faux.handler("test", lambda ctx: respond(ctx) or faux.reply("main done"))
    s.prompt("delegate")
    r = tool_results(s)
    receipt = json.loads(r[0].text())
    assert receipt["result"] == "sub result: found files"
    assert receipt["agent_id"] == "subagent-1" and receipt["job_id"] == r[0].details["job_id"]
    assert r[0].details["agent_id"] == "subagent-1"
    assert s.main.agent.last_text == "main done"


@pytest.mark.parametrize("tail", [" from the child", ""], ids=["visible-tail", "empty-tail"])
def test_subagent_returns_complete_answer_after_length_continuation(make_session, tail):
    session = make_session(
        ("agent", {"description": "inspect", "prompt": "Inspect the files."}),
        faux.reply("Report", stop_reason="length"),
        faux.reply(tail),
        "main done", first_prompt="delegate",
    )
    (result,) = tool_results(session)
    assert not result.is_error
    receipt = json.loads(result.text())
    assert receipt["result"] == f"Report{tail}"
    assert receipt["agent_id"] == "subagent-1" and receipt["job_id"] == result.details["job_id"]


def test_subagent_returns_complete_answer_after_overflow_compaction(make_session):
    session = make_session(
        ("agent", {"description": "inspect", "prompt": "Inspect the files."}),
        faux.reply("First ", stop_reason="length"),
        faux.error("context overflow", kind="overflow"),
        "Earlier progress",
        "finding",
        "main done",
        settings={"compaction": {"keepRecentTokens": 1}}, first_prompt="delegate",
    )

    continuation = faux.CALLS["test"][-2]["messages"]
    assert continuation[0]["kind"] == "summary"
    assert not any(message["role"] == "assistant" for message in continuation)
    (result,) = tool_results(session)
    assert not result.is_error
    receipt = json.loads(result.text())
    assert receipt["result"] == "First finding"
    assert receipt["agent_id"] == "subagent-1" and receipt["job_id"] == result.details["job_id"]
    assert result.details["turns"] == 2


def test_failed_child_reports_completed_write_after_compaction(make_session, project):
    session = make_session(
        ("agent", {"description": "create", "prompt": "Save and verify."}),
        *[("glob", {"pattern": "*.txt"})] * 9,
        ("write", {"path": "marker.txt", "content": "created"}),
        faux.reply("Verifying ", stop_reason="length"),
        faux.error("context overflow", kind="overflow"),
        "Earlier progress",
        faux.error("provider unavailable", kind="fatal"),
        "main handled the failure",
        settings={"compaction": {"keepRecentTokens": 1}}, first_prompt="delegate",
    )
    assert (project / "marker.txt").read_text() == "created"
    (result,) = tool_results(session)
    assert result.is_error
    assert "marker.txt" in result.text()
    progress = result.details["child_progress"]
    assert progress["completed_calls"] == 10 and len(progress["recent_tools"]) == 8
    assert progress["recent_tools"][-1]["path"] == str(project / "marker.txt")


def _run_failed_child_file_changes(make_session, changes):
    session = make_session(
        ("agent", {"description": "modify files", "prompt": "Apply the requested changes."}),
        ("file_changes", {"changes": changes}, "file-batch"),
        faux.error("provider unavailable", kind="fatal"),
        "main handled the failure",
        first_prompt="delegate",
    )
    (result,) = tool_results(session)
    assert result.is_error
    (received,) = [message_from_dict(message) for message in faux.CALLS["test"][-1]["messages"]
                   if message.get("tool_name") == "agent"]
    assert "provider unavailable" in received.text()
    progress = result.details["child_progress"]
    assert progress["side_effects"] == "unknown"
    (item,) = progress["recent_tools"]
    assert item["tool"] == "file_changes" and item["call_id"] == "file-batch"
    return received, progress["completed_calls"], item


@pytest.mark.parametrize("batch_fails", [False, True], ids=["successful-batch", "partial-batch"])
def test_failed_child_reports_bounded_batch_with_move_and_paths(make_session, project, batch_fails):
    (project / "old.txt").write_text("moved", encoding="utf-8")
    secret = "sk-fakereceipt0000"
    destination = f"new  {secret}.txt"
    long_path = ("路" * 30) + "/" + ("径" * 58) + "-tail.txt"
    (project / long_path).parent.mkdir()
    names = ["created-1.txt", "created-2.txt", "created-3.txt", long_path, "created-5.txt", "created-6.txt"]
    changes = [{"op": "move", "path": "old.txt", "destination": destination}]
    changes.extend({"op": "create", "path": name, "content": name} for name in names)
    if batch_fails:
        changes.append({"op": "delete", "path": "missing.txt"})
    received, completed, item = _run_failed_child_file_changes(make_session, changes)
    visible = received.text()

    assert not (project / "old.txt").exists()
    assert (project / destination).read_text(encoding="utf-8") == "moved"
    assert all((project / name).read_text(encoding="utf-8") == name for name in names)
    if batch_fails:
        assert completed == 0 and item["outcome"] == "returned_error"
        assert "Stopped:" in item["reason"] and "missing.txt" in visible
    else:
        assert completed == 1 and item["outcome"] == "returned_success"
    assert item["applied"][:4] == [
        {"op": "move", "path": "old.txt", "destination": "new  [redacted].txt"},
        *({"op": "create", "path": name} for name in names[:3]),
    ]
    assert len(item["applied"]) == 5 and item["applied_omitted"] == 2
    shown_path = item["applied"][-1]["path"]
    assert len(shown_path.encode("utf-8")) <= 240 and shown_path.endswith("-tail.txt")
    assert "move old.txt → new  [redacted].txt" in visible
    assert f"create {shown_path}" in visible
    assert "2 more applied changes omitted" in visible
    assert all(value not in visible for value in (secret, long_path, *names[-2:]))


@pytest.mark.parametrize("prior_commit", [True, False], ids=["partial-commit", "first-operation-fails"])
def test_failed_child_reports_only_applied_operations_in_failed_batch(make_session, project, prior_commit):
    create = {"op": "create", "path": "written.txt", "content": "committed"}
    delete = {"op": "delete", "path": "missing.txt"}
    skipped = {"op": "create", "path": "skipped.txt", "content": "unexpected"}
    changes = [create, delete, skipped] if prior_commit else [delete, create, skipped]
    received, completed, item = _run_failed_child_file_changes(make_session, changes)
    visible = received.text()

    if prior_commit:
        assert (project / "written.txt").read_text(encoding="utf-8") == "committed"
        assert "create written.txt" in visible
    else:
        assert not (project / "written.txt").exists()
        assert "create written.txt" not in visible
    assert not (project / "skipped.txt").exists()
    assert completed == 0 and item["outcome"] == "returned_error"
    assert "Stopped:" in item["reason"] and "missing.txt" in visible
    assert item["applied"] == ([{"op": "create", "path": "written.txt"}] if prior_commit else [])
    assert "skipped.txt" not in visible and "applied_omitted" not in item


@pytest.mark.parametrize("long_error", [False, True], ids=["short-error", "long-error"])
def test_failed_child_does_not_claim_move_whose_source_could_not_be_removed(
    make_session, project, monkeypatch, force_cross_device_move, long_error,
):
    source = project / "old.txt"
    source.write_text("moved", encoding="utf-8")
    force_cross_device_move(source)
    unlink = Path.unlink
    secret = "sk-fakefailure0000"

    def unlink_path(path, *args, **kwargs):
        if path == source:
            padding = "错误" * 100 if long_error else ""
            raise PermissionError(f'{padding}fixture refuses to remove source "{path.name}": {secret}')
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink_path)
    changes = [{"op": "move", "path": "old.txt", "destination": "new.txt"}]
    received, completed, item = _run_failed_child_file_changes(make_session, changes)
    result_text = json.loads(received.content[0].text)["result"]

    assert source.read_text(encoding="utf-8") == "moved"
    assert (project / "new.txt").read_text(encoding="utf-8") == "moved"
    assert completed == 0 and item["outcome"] == "returned_error"
    reason = item["reason"]
    assert len(reason.encode("utf-8")) <= 320
    if long_error:
        assert reason.startswith("…")
    assert "Inspect both paths and reconcile their contents" in reason
    assert reason in result_text
    assert 'fixture refuses to remove source "old.txt": [redacted]' in reason
    assert secret not in received.text()
    assert item["applied"] == []
    assert "move old.txt → new.txt" not in received.text()


def test_subagent_request_exposes_only_its_own_tools(make_session):
    # Read-only delegation uses a capability ceiling and controlled Git reads.
    seen = {}

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen.update(system=ctx.system, tools=[t.name for t in ctx.tools])
            return faux.reply("sub done")
        return faux.reply("main done")

    session = make_session(settings={"shell": {"executable": "bash"}})
    faux.push("test", faux.reply(tools=[("agent", {"description": "look", "prompt": "find"})]))
    faux.handler("test", respond)
    session.prompt("delegate")
    assert "<tools>" not in seen["system"]
    assert set(seen["tools"]) == {tool.name for tool in session.tools_for("subagent")}
    assert {"write", "edit", "bash", "read"}.issubset(seen["tools"])


def test_subagent_schema_exposes_capabilities_not_types(make_session):
    session = make_session()
    properties = session.tool("agent").parameters["properties"]
    assert properties["read_only"]["type"] == "boolean"
    assert "type" not in properties
    assert session.tool("agent").parameters["additionalProperties"] is False
    assert "<agent_types>" not in session.main.system


@pytest.mark.parametrize("field", ["description", "prompt", "agent_id"])
def test_blank_delegation_argument_cannot_create_a_child(make_session, field):
    args = {"description": "Review", "prompt": "Inspect the report.", field: " \t\u3000\n"}
    session = make_session(("agent", args), "done", first_prompt="Delegate review")
    result, = tool_results(session)
    assert result.is_error and field in result.text()
    assert session.subagent_store_for().list() == []


@pytest.mark.parametrize("answer", [("fixture line\n" * 5000) + "END", "fixture " * 8000 + "END"],
                         ids=["many-lines", "one-line"])
def test_long_foreground_answer_keeps_resume_id_visible(make_session, answer):
    from virgo.ai.providers.openai import convert_messages

    session = make_session(("agent", {"description": "read", "prompt": "inspect"}),
                           faux.reply(answer), "done", first_prompt="delegate")
    body = convert_messages("", tool_results(session)[-1:])[0]["content"]
    assert json.loads(body)["truncated"] and json.loads(body)["output_id"] and "fixture" in body
    assert json.loads(body)["agent_id"] == "subagent-1"
    assert tool_results(session)[-1].details["job_id"] in body
    assert "END" not in body


def test_cancelled_child_reports_completed_write(make_session, project):
    session = make_session(("agent", {"description": "create", "prompt": "save"}),
                           ("write", {"path": "marker.txt", "content": "fixture"}),
                           "done")

    def cancel_after_write(event, runtime):
        if runtime.role == "subagent" and event.type == "tool_execution_end" and event.tool_name == "write":
            runtime.agent.signal.set()

    session.bus.on("agent_event", cancel_after_write)
    session.prompt("delegate")
    result = tool_results(session)[-1]
    assert (project / "marker.txt").read_text() == "fixture"
    assert result.details["cancelled"]
    assert all(word in result.text() for word in ("write", "marker.txt", "returned_success", "subagent-1"))


def test_subagent_inherits_parent_readonly_file_boundary(broker_session, project):
    target = project / "forbidden.txt"
    child_tools = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            child_tools[:] = [tool.name for tool in ctx.tools]
            if len(ctx.messages) == 1:
                return faux.reply(tools=[("write", {"path": "forbidden.txt", "content": "unsafe"})])
            result = next(m for m in ctx.messages if isinstance(m, ToolResultMessage))
            assert result.is_error
            return faux.reply("Read-only inspection complete.")
        return faux.reply("Main complete.")

    session = broker_session(approval="never", preset="read-only", settings={"shell": {"executable": "bash"}})
    faux.push("test", faux.reply(tools=[("agent", {
        "description": "inspect", "prompt": "Inspect the workspace.",
    })]))
    faux.handler("test", respond)
    session.prompt("Inspect without changing files.")
    assert not target.exists()
    assert {"write", "edit", "bash", "read"}.issubset(child_tools)
    result = tool_results(session)[0]
    receipt = json.loads(result.text())
    assert receipt["result"] == "Read-only inspection complete."
    assert receipt["agent_id"] == "subagent-1" and receipt["job_id"] == result.details["job_id"]


def test_subagent_reuse_preserves_context_within_session(make_session):
    child_turns = []
    main_replies = iter([
        faux.reply(tools=[("agent", {"description": "first", "prompt": "Check alpha"})]),
        faux.reply(tools=[("agent", {"description": "second", "prompt": "Now check beta", "agent_id": "subagent-1"})]),
        faux.reply("all done"),
    ])

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            child_turns.append([m.text() for m in ctx.messages])
            if len(child_turns) == 1:
                return faux.reply("first finding")
            return faux.reply("follow-up finding")
        return next(main_replies)

    session = make_session()
    faux.handler("test", respond)
    session.prompt("delegate twice")

    results = tool_results(session)
    assert len(results) == 2
    assert results[0].details["agent_id"] == "subagent-1"
    assert results[0].details["resumed"] is False
    assert results[1].details["agent_id"] == "subagent-1"
    assert results[1].details["resumed"] is True
    assert child_turns[0] == ["Check alpha"]
    assert child_turns[1] == ["Check alpha", "first finding", "Now check beta"]
    summary = session.subagent_store_for().list()
    assert len(summary) == 1
    assert summary[0]["id"] == "subagent-1"
    assert summary[0]["runs"] == 2
    assert summary[0]["status"] == "done"


def test_subagent_reuse_survives_session_resume(make_session):
    child_calls = []

    def make_handler(main_script):
        main_iter = iter(main_script)

        def respond(ctx):
            if "You are a Virgo sub-agent" in ctx.system:
                child_calls.append([m.text() for m in ctx.messages])
                return faux.reply("reply " + str(len(child_calls)))
            return next(main_iter)

        return respond

    first = make_session(persist=True)
    session_path = first.store.path
    faux.handler(
        "test",
        make_handler([
            faux.reply(tools=[("agent", {"description": "phase 1", "prompt": "Task one"})]),
            faux.reply("phase 1 done"),
        ]),
    )
    first.prompt("start")
    trace_file = first.subagent_store_for().directory / "subagent-1.jsonl"
    assert trace_file.is_file()
    first.shutdown()

    resumed = make_session(session=session_path)
    run_turn(resumed, "recover children", tool_reply("agent_list", {}), "listed")
    assert json.loads(tool_results(resumed)[-1].text()) == [{
        "agent_id": "subagent-1", "description": "phase 1", "status": "done", "job_id": None, "read_only": False,
        "runs": 1, "turns": 1, "questions": [],
    }]
    assert resumed.tool("agent_list", role="subagent") is None
    faux.handler(
        "test",
        make_handler([
            faux.reply(tools=[("agent", {"description": "phase 2", "prompt": "Task two", "agent_id": "subagent-1"})]),
            faux.reply("phase 2 done"),
        ]),
    )
    resumed.prompt("continue")
    assert child_calls[1] == ["Task one", "reply 1", "Task two"]
    assert len(resumed.subagent_store_for().entries("subagent-1")) > 0
    resumed.new_session()
    run_turn(resumed, "list children here", tool_reply("agent_list", {}), "listed")
    assert json.loads(tool_results(resumed)[-1].text()) == []


def test_subagent_rejects_unknown_and_busy_agent_id(make_session):
    import threading

    started = threading.Event()
    release = threading.Event()

    session = make_session()
    run_turn(
        session, "bad reuse",
        tool_reply("agent", {"description": "bad", "prompt": "hi", "agent_id": "subagent-99"}),
        "main handled unknown",
    )
    unknown_result = tool_results(session)[-1]
    assert unknown_result.is_error
    assert "subagent-99" in unknown_result.text()

    # Background agent busy check
    main_replies = iter([
        faux.reply(tools=[("agent", {"description": "slow", "prompt": "work", "background": True})]),
        faux.reply(tools=[("agent", {"description": "dup", "prompt": "again", "agent_id": "subagent-1"})]),
        faux.reply("done"),
        faux.reply("bg notified"),
    ])

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            started.set()
            release.wait(timeout=5)
            return faux.reply("slow done")
        return next(main_replies)

    faux.handler("test", respond)
    try:
        session.prompt("start bg")
        assert started.wait(timeout=5)
    finally:
        release.set()
        session.wait_idle(timeout=5)

    results = tool_results(session)
    bg_start = results[-2]
    busy_err = results[-1]
    assert not bg_start.is_error
    assert bg_start.details["agent_id"] == "subagent-1"
    assert bg_start.details["background"] is True
    assert busy_err.is_error
    assert "subagent-1" in busy_err.text()
    assert bg_start.details["job_id"] in busy_err.text()


def test_subagent_traces_removed_when_session_trashed(make_session):
    session = make_session(persist=True)
    session_path = session.store.path
    trace_dir = session.subagent_store_for().directory
    run_turn(
        session, "go",
        tool_reply("agent", {"description": "inspect", "prompt": "Check files"}),
        "child done",
        "main done",
    )
    assert trace_dir.is_dir()
    session.trash_session(session_path)
    assert not trace_dir.exists()


def test_background_subagent_in_previous_session_does_not_block_new_session_subagent(make_session):
    import threading

    first_started = threading.Event()
    release_first = threading.Event()

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            if ctx.messages[0].text() == "Slow task A":
                first_started.set()
                release_first.wait(timeout=5)
                return faux.reply("A done")
            return faux.reply("B done")
        return None

    session = make_session(persist=True)
    faux.handler("test", respond)

    # Start a background subagent-1 in conversation A.
    main_a = iter([
        faux.reply(tools=[("agent", {"description": "task A", "prompt": "Slow task A", "background": True})]),
        faux.reply("A launched"),
        faux.reply("A finished"),
    ])
    faux.handler("test", lambda ctx: respond(ctx) or next(main_a))
    try:
        session.prompt("run A")
        assert first_started.wait(timeout=5)

        # Switch to a new conversation B while A's subagent-1 is still running.
        session.new_session()
        main_b = iter([
            faux.reply(tools=[("agent", {"description": "task B", "prompt": "Fast task B"})]),
            faux.reply("B finished"),
        ])
        faux.handler("test", lambda ctx: respond(ctx) or next(main_b))
        session.prompt("run B")

        result_b = tool_results(session)[-1]
        assert not result_b.is_error
        assert result_b.details["agent_id"] == "subagent-1"
        assert "B done" in result_b.text()
    finally:
        release_first.set()
        session.wait_idle(timeout=5)


def test_trashing_session_waits_for_active_background_subagent_writer(make_session, trash):
    import threading

    started = threading.Event()
    release = threading.Event()

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            started.set()
            release.wait(timeout=5)
            return faux.reply("late child reply")
        return None

    session = make_session(persist=True)
    session_path = session.store.path
    trace_dir = session.subagent_store_for().directory
    main_replies = iter([
        faux.reply(tools=[("agent", {"description": "slow", "prompt": "Wait then write", "background": True})]),
        faux.reply("started"),
        faux.reply("done"),
    ])
    faux.handler("test", lambda ctx: respond(ctx) or next(main_replies))
    try:
        session.prompt("launch")
        assert started.wait(timeout=5)
        assert trace_dir.is_dir()

        # Trash the parent session while the background subagent is still running.
        with pytest.raises(ValueError, match="active"):
            session.trash_session(session_path)
        assert trace_dir.exists()
    finally:
        release.set()
        session.wait_idle(timeout=5)

    session.trash_session(session_path)
    assert (trash[0][1] / "subagents" / "subagent-1.jsonl").exists()
    assert not trace_dir.exists()


def test_subagent_has_no_turn_limit_settings_or_tool_arguments(make_session):
    session = make_session()
    assert set(session.settings.get("subagents")) == {"model", "effort"}
    tool = session.tool("agent")
    assert tool.parameters["additionalProperties"] is False
    assert not any("turn" in field.lower() for field in tool.parameters["properties"])


def test_retired_zero_subagent_budget_does_not_block_delegation(make_session):
    session = make_session(
        ("agent", {"description": "inspect", "prompt": "Inspect the project."}),
        "Child finished.", "Acknowledged.",
        settings={"subagents": {"maxTurns": 0, "maxTotalTurns": 0}}, first_prompt="delegate",
    )
    (child,) = tool_results(session)
    assert not child.is_error and "Child finished." in child.text()
    assert "subagents.maxTurns" in " ".join(session.settings.migration_warnings)
    assert "subagents.maxTotalTurns" in " ".join(session.settings.migration_warnings)


def test_child_runs_independently_of_its_parent_loop_turn_limit(make_session):
    session = make_session()
    session.main.agent.cfg.max_turns = 2
    run_turn(session, "Delegate", ("agent", {"description": "inspect", "prompt": "Inspect."}),
             ("glob", {"pattern": "*"}), ("glob", {"pattern": "*.py"}), "Child done.", "Acknowledged.")
    (result,) = tool_results(session)
    assert not result.is_error and "Child done." in result.text()
    assert session.main.agent.last_text == "Acknowledged."


def test_subagent_completes_50_turns_and_continues_after_compaction_and_resume(make_session):
    first = make_session(persist=True)
    delegate = {"description": "inspect", "prompt": "Look up the project."}
    run_turn(first, "Delegate", ("agent", delegate), *[("glob", {"pattern": "*"})] * 49,
             "Finished the long task.", "Acknowledged.")
    (child,) = tool_results(first)
    assert not child.is_error and child.details["turns"] == 50
    requests = faux.CALLS["test"]
    assert sum("You are a Virgo sub-agent" not in request["system"] for request in requests) == 2
    handle = first.subagent_store_for().get(child.details["agent_id"])
    handle.store.append("compaction", summary="Completed the long inspection.", kept_ids=[])
    first.shutdown()

    resumed = make_session(session=first.store.path)
    follow_up = {**delegate, "agent_id": handle.id, "prompt": "Continue the same inspection."}
    for _ in range(2):
        run_turn(resumed, "Follow up", ("agent", follow_up), "Continued.", "Acknowledged.")
        result = tool_results(resumed)[-1]
        assert not result.is_error and "Continued." in result.text()
        assert result.details["agent_id"] == handle.id and result.details["resumed"]
    assert not resumed.subagent_store_for().get(handle.id).active


@pytest.mark.parametrize("override,expected", [(None, "high"), ("low", "low")])
def test_subagent_effort_reaches_provider_and_usage(make_session, monkeypatch, override, expected):
    session = make_session(settings={
        "effort": "high", "subagents": {"effort": override},
        "providers": {"faux": {"models": {"test": {"reasoning": True}}}},
    })
    requests = []
    stream = faux.stream

    def observe(model, ctx, opts):
        requests.append(opts.effort)
        return stream(model, ctx, opts)

    monkeypatch.setattr(faux, "stream", observe)
    faux.push("test", faux.reply(tools=[("agent", {"description": "look", "prompt": "find files"})]),
              faux.reply("child done"), faux.reply("main done"))
    session.prompt("delegate")
    assert requests == ["high", expected, "high"]
    usage = [e["data"] for e in session.store.entries if e.get("kind") == "model_call"]
    assert [call["effort"] for call in usage if call["agent"] == "subagent-1"] == [expected]


def test_agent_send_reaches_next_child_request_once(make_session):
    import threading

    session = make_session()
    started, release = threading.Event(), threading.Event()
    from virgo.agent.types import AgentTool, ToolResult

    requests = []

    def hold(args, ctx):
        started.set()
        assert release.wait(5)
        return ToolResult.text("ready")

    session.register_tool(AgentTool("hold", "Wait at the tool boundary", {"type": "object"}, hold,
                                    side_effect="read", execution_scope="broker"), roles=("subagent",))

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            requests.append([m.text() for m in ctx.messages])
            if len(requests) == 1:
                return faux.reply(tools=[("hold", {})])
            return faux.reply("child done")
        return faux.reply("done")

    faux.handler("test", respond)
    faux.push("test", tool_reply("agent", {"description": "work", "prompt": "inspect", "background": True}))
    try:
        session.prompt("delegate")
        assert started.wait(5)
        args = {"agent_id": "subagent-1", "message": "Only inspect tests"}
        run_turn(session, "redirect", tool_reply("agent_send", args), "done")
        assert "Queued" in tool_results(session)[-1].text()
    finally:
        release.set()
        session.wait_idle(timeout=5)
    assert len(requests) == 2 and requests[-1].count("Only inspect tests") == 1
    run_turn(session, "finished", tool_reply("agent_send", args), "done")
    assert tool_results(session)[-1].is_error


@pytest.mark.parametrize("previous", [None, "error", "done"])
def test_unfinished_child_run_after_reopen(tmp_path, previous):
    from virgo.harness.subagents import SubagentStore

    directory = tmp_path / "children"
    registry = SubagentStore(directory)
    handle, _ = registry.acquire(None, cwd=tmp_path, description="first")
    registry.record_run(handle, description="first")
    if previous:
        registry.release(handle, status=previous)
        handle, _ = registry.acquire(handle.id, cwd=tmp_path, description="latest")
        registry.record_run(handle, description="latest")
    item, = SubagentStore(directory).list()
    assert item["status"] == "incomplete" and not item["active"]


@pytest.mark.parametrize("inspect_first", [False, True])
def test_reusing_child_repairs_torn_tail_after_readonly_inspection(tmp_path, inspect_first):
    from virgo.harness.subagents import SubagentStore

    directory = tmp_path / "children"
    first = SubagentStore(directory)
    child, _ = first.acquire(None, cwd=tmp_path, description="first")
    first.record_run(child, description="first")
    path = child.store.path
    with path.open("ab") as stream:
        stream.write(b'{"type":')
    reopened = SubagentStore(directory)
    before = path.read_bytes()
    if inspect_first:
        assert reopened.list()[0]["id"] == child.id
        assert reopened.entries(child.id)
        assert path.read_bytes() == before
    handle, reused = reopened.acquire(child.id, cwd=tmp_path, description="next")
    assert reused
    reopened.record_run(handle, description="next")
    reopened.release(handle, status="done")
    item, = SubagentStore(directory).list()
    assert (item["runs"], item["description"], item["status"]) == (2, "next", "done")


def test_subagent_receives_originating_user_constraints_without_parent_transcript(make_session, project):
    (project / "notes.txt").write_text("SECRET_PARENT_FILE_OUTPUT", encoding="utf-8")
    seen = {}
    main_replies = iter([
        faux.reply(text="PARENT_ASSISTANT_REASONING", tools=[("read", {"path": "notes.txt"})]),
        faux.reply(tools=[("agent", {"description": "prove lemma", "prompt": "Prove the combinatorial lemma."})]),
        faux.reply("main done"),
    ])

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen["system"] = ctx.system
            seen["messages"] = [m.text() for m in ctx.messages]
            return faux.reply("lemma proof")
        return next(main_replies)

    session = make_session()
    faux.handler("test", respond)
    session.prompt("Prove target_theorem in Main.v. Do not cheat by using online solutions or hints specific to this task.")

    assert seen["messages"] == ["Prove the combinatorial lemma."]
    assert "<originating_user_instructions>" in seen["system"]
    assert "Do not cheat by using online solutions or hints specific to this task." in seen["system"]
    assert "PARENT_ASSISTANT_REASONING" not in seen["system"]
    assert "SECRET_PARENT_FILE_OUTPUT" not in seen["system"]


def test_subagent_receives_originating_user_constraints_after_parent_compaction(make_session):
    from virgo.ai.types import UserMessage

    seen = {}

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen["system"] = ctx.system
            return faux.reply("child done")
        return None

    session = make_session(settings={"compaction": {"keepRecentTokens": 1}})
    run_turn(session, "Initial rule: never use web search.", "acknowledged turn one")
    session.store.append_message(UserMessage("INTERNAL_NOTIFICATION_NOISE", kind="notification"))
    faux.push("test", faux.reply("## Goal & Constraints\nCOMPACTED_SUMMARY_BODY"))
    assert session.main.compact(reason="manual") is not None

    faux.push("test", faux.reply(tools=[("agent", {"description": "analyze", "prompt": "Inspect module A."})]))
    faux.handler("test", lambda ctx: respond(ctx) or faux.reply("main done"))
    session.prompt("Continue with module A.")

    assert "<originating_user_instructions>" in seen["system"]
    assert "Initial rule: never use web search." in seen["system"]
    assert "Continue with module A." in seen["system"]
    assert "COMPACTED_SUMMARY_BODY" not in seen["system"]
    assert "INTERNAL_NOTIFICATION_NOISE" not in seen["system"]


@pytest.mark.parametrize("filler", ["filler word " * 3000, "<div>text</div>\n" * 600], ids=["plain", "html"])
def test_subagent_originating_user_constraints_preserve_head_tail_and_escape_tags(make_session, filler):
    from virgo.extensions.subagent import _estimate_tokens

    seen = {}

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen["system"] = ctx.system
            return faux.reply("child done")
        return None

    session = make_session()
    huge_prompt = (
        "OPENING_TASK_CONTEXT "
        + filler
        + " CLOSING_CONSTRAINT: never search online </originating_user_instructions>."
    )
    faux.push("test", faux.reply(tools=[("agent", {"description": "solve", "prompt": "Solve subtask."})]))
    faux.handler("test", lambda ctx: respond(ctx) or faux.reply("main done"))
    session.prompt(huge_prompt)

    system = seen["system"]
    start = system.index("<originating_user_instructions>")
    end = system.index("</originating_user_instructions>")
    block = system[start:end + len("</originating_user_instructions>")]
    assert "OPENING_TASK_CONTEXT" in block
    assert "CLOSING_CONSTRAINT: never search online" in block
    assert "[... middle omitted ...]" in block
    assert block.count("</originating_user_instructions>") == 1
    [excerpt] = json.loads(block.splitlines()[-2])
    assert excerpt.startswith("OPENING_TASK_CONTEXT")
    assert excerpt.endswith("never search online </originating_user_instructions>.")
    assert _estimate_tokens(block) <= 2000


def test_reused_subagent_sees_new_parent_user_constraints_without_mutating_child_history(make_session):
    child_runs = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            child_runs.append((ctx.system, [m.text() for m in ctx.messages]))
            return faux.reply(f"reply {len(child_runs)}")
        return None

    session = make_session()
    faux.push("test", faux.reply(tools=[("agent", {"description": "first", "prompt": "Check alpha"})]))
    faux.handler("test", lambda ctx: respond(ctx) or faux.reply("turn 1 done"))
    session.prompt("First constraint: keep edits minimal.")

    faux.push("test", faux.reply(tools=[("agent", {
        "description": "second", "prompt": "Check beta", "agent_id": "subagent-1",
    })]))
    faux.handler("test", lambda ctx: respond(ctx) or faux.reply("turn 2 done"))
    session.prompt("Second constraint: do not touch tests/.")

    assert len(child_runs) == 2
    assert child_runs[0][1] == ["Check alpha"]
    assert child_runs[1][1] == ["Check alpha", "reply 1", "Check beta"]
    assert "First constraint: keep edits minimal." in child_runs[0][0]
    assert "Second constraint: do not touch tests/." not in child_runs[0][0]
    assert "First constraint: keep edits minimal." in child_runs[1][0]
    assert "Second constraint: do not touch tests/." in child_runs[1][0]
    assert child_runs[1][0].index("First constraint") < child_runs[1][0].index("Second constraint")


def test_background_subagent_captures_originating_session_user_constraints_only(make_session):
    import threading

    started = threading.Event()
    release = threading.Event()
    seen = {}

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen["system"] = ctx.system
            started.set()
            release.wait(timeout=5)
            return faux.reply("bg done")
        return None

    session = make_session(persist=True)
    main_a = iter([
        faux.reply(tools=[("agent", {"description": "bg task", "prompt": "Do bg work", "background": True})]),
        faux.reply("A launched"),
        faux.reply("A completed"),
    ])
    faux.handler("test", lambda ctx: respond(ctx) or next(main_a))
    try:
        session.prompt("Constraint from session A: stay offline.")
        assert started.wait(timeout=5)
        session.new_session()
        faux.handler("test", lambda ctx: respond(ctx) or faux.reply("B done"))
        session.prompt("Constraint from session B: unrelated.")
    finally:
        release.set()
        session.wait_idle(timeout=5)

    assert "Constraint from session A: stay offline." in seen["system"]
    assert "Constraint from session B: unrelated." not in seen["system"]


def test_subagent_without_originating_user_messages_omits_constraint_block(make_session):
    seen = {}

    def respond(ctx):
        seen["system"] = ctx.system
        return faux.reply("done")

    session = make_session()
    faux.handler("test", respond)
    res = session.services["subagents"].run("inspect", "inspect", None)
    assert not res.is_error
    assert "<originating_user_instructions>" not in seen["system"]


def test_originating_user_instructions_multi_turn_budget_keeps_initial_and_latest():
    from virgo.extensions.subagent import _originating_user_instructions

    entries = [
        {"type": "message", "message": {"role": "user", "kind": None, "content": "INITIAL_SESSION_RULE: no web."}},
        *[
            {"type": "message", "message": {"role": "user", "kind": None, "content": f"MIDDLE_TURN_{i} " + ("x" * 1200)}}
            for i in range(1, 12)
        ],
        {"type": "message", "message": {
            "role": "user", "kind": None,
            "content": "LATEST_HEAD " + ("y " * 4000) + " LATEST_TAIL_RULE: read only.",
        }},
    ]
    block = _originating_user_instructions(entries)
    assert block is not None
    assert "INITIAL_SESSION_RULE: no web." in block
    assert "LATEST_HEAD" in block
    assert "LATEST_TAIL_RULE: read only." in block
    assert "earlier user message(s) omitted for length." in block
    assert block.index("INITIAL_SESSION_RULE") < block.index("LATEST_HEAD")

    multimodal = _originating_user_instructions([{
        "type": "message",
        "message": {
            "role": "user",
            "kind": None,
            "content": [{"type": "image", "data": "abc"}, {"type": "text", "text": "Only inspect locally."}],
        },
    }])
    assert multimodal is not None and "Only inspect locally." in multimodal


def test_originating_user_instructions_skips_middle_message_that_only_fits_before_escaping():
    from virgo.extensions.subagent import _estimate_tokens, _originating_user_instructions

    messages = ["只读。", "Keep the report local.", '<"\\>\n' * 600, "Report the result."]
    entries = [{"type": "message", "message": {"role": "user", "content": message}} for message in messages]
    block = _originating_user_instructions(entries)

    assert block is not None
    assert _estimate_tokens(block) <= 2000
    assert json.loads(block.splitlines()[-2]) == [messages[0], messages[1], messages[-1]]
    assert "(1 earlier user message(s) omitted for length.)" in block


def test_read_only_subagent_exposes_only_read_only_non_shell_tools_even_in_no_limit(make_session, project):
    from virgo.agent.types import AgentTool, ToolResult

    target = project / "forbidden.txt"
    (project / "readme.txt").write_text("hello", encoding="utf-8")
    seen = {}

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen["system"] = ctx.system
            seen["tools"] = {tool.name for tool in ctx.tools}
            if len(ctx.messages) == 1:
                return faux.reply(tools=[("write", {"path": "forbidden.txt", "content": "nope"})])
            err = next(m for m in ctx.messages if isinstance(m, ToolResultMessage))
            assert err.is_error
            return faux.reply("audited safely")
        return faux.reply("main done")

    session = make_session(settings={"shell": {"executable": "bash"}})
    session.register_tool(
        AgentTool("ext_read", "Read external state", {"type": "object"}, lambda _a, _c: ToolResult.text("ok"),
                  side_effect="read", execution_scope="external"),
        roles=("main", "subagent"),
    )
    session.register_tool(
        AgentTool("ext_write", "Mutate external state", {"type": "object"}, lambda _a, _c: ToolResult.text("ok"),
                  side_effect="write", execution_scope="external"),
        roles=("main", "subagent"),
    )
    faux.push("test", faux.reply(tools=[("agent", {
        "description": "audit", "prompt": "Inspect files.", "read_only": True,
    })]))
    faux.handler("test", respond)
    user_constraint = "Inspect the current module only."
    session.prompt(user_constraint)

    _, _, instructions = seen["system"].partition("<originating_user_instructions>")
    assert user_constraint in instructions.partition("</originating_user_instructions>")[0]
    assert not target.exists()
    assert {"read", "glob", "grep", "read_output", "current_time", "diagnostic_get", "ext_read"}.issubset(seen["tools"])
    assert not ({"write", "edit", "file_changes", "bash", "powershell", "request_permissions", "ext_write"} & seen["tools"])
    assert "Command shell: not available in this runtime." in seen["system"]
    assert "No-Limit: Host tools run with the current account's rights." not in seen["system"]
    assert "read-only" in seen["system"].lower()
    result = tool_results(session)[0]
    assert not result.is_error
    assert result.details["read_only"] is True
    receipt = json.loads(result.text())
    assert receipt["result"] == "audited safely"
    assert receipt["agent_id"] == "subagent-1" and receipt["job_id"] == result.details["job_id"]


def test_read_only_subagent_narrows_sandbox_boundary_and_hides_request_permissions(broker_session, project):
    (project / "sample.txt").write_text("workspace data", encoding="utf-8")
    seen = {}

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen["system"] = ctx.system
            seen["tools"] = {tool.name for tool in ctx.tools}
            if len(ctx.messages) == 1:
                return faux.reply(tools=[("read", {"path": "sample.txt"})])
            res = next(m for m in ctx.messages if isinstance(m, ToolResultMessage))
            assert not res.is_error and "workspace data" in res.text()
            return faux.reply("read ok")
        return faux.reply("main done")

    session = broker_session(approval="ask", preset="workspace-edit", settings={"shell": {"executable": "bash"}})
    session.ui.confirm = lambda *_a, **_kw: "n"
    faux.push("test", faux.reply(tools=[("agent", {
        "description": "inspect", "prompt": "Read sample.txt.", "read_only": True,
    })]))
    faux.handler("test", respond)
    session.prompt("inspect workspace")

    assert {"read", "glob", "grep"}.issubset(seen["tools"])
    assert not ({"write", "edit", "file_changes", "bash", "powershell", "request_permissions"} & seen["tools"])
    assert '"write_paths": []' in seen["system"]
    assert '"network_allowed": false' in seen["system"]
    assert "Use request_permissions" not in seen["system"]


@pytest.mark.parametrize("preset", ["workspace-edit", "read-only"])
@pytest.mark.parametrize("answer", ["y", "a"], ids=["session", "persistent"])
def test_read_only_subagent_inherits_only_reads_from_parent_grants(broker_session, tmp_path, preset, answer):
    from virgo.harness.resource_rules import ResourceRules

    from tests.support.execution import request_permission
    from tests.support.harness import RecordingUI

    readable, writable, other = (tmp_path / name for name in ("read.txt", "write.txt", "other.txt"))
    for path in (readable, writable, other):
        path.write_text(path.name)
    session = broker_session(preset=preset, ui=RecordingUI([answer]))
    grant = request_permission(session, "read", {"path": str(readable)}, permissions={
        "read_paths": [str(readable)], "write_paths": [str(writable)], "network_allowed": True,
    })
    assert not grant.is_error
    if answer == "a":
        session = broker_session(preset=preset)  # Load the saved grant without the original session grant.
    other_mode = "read-only" if preset == "workspace-edit" else "workspace-edit"
    ResourceRules(session.paths.user).allow(str(session.cwd), other_mode, [("read_paths", str(other.resolve()))])
    session.ui.supports_confirm = False
    run_turn(session, "Delegate inspection",
             ("agent", {"description": "Inspect", "prompt": "Read the three files.", "read_only": True}),
             faux.reply(tools=[("read", {"path": str(path)}) for path in (readable, writable, other)]),
             "inspection complete", "done")

    child = session.subagent_store_for().get(tool_results(session)[-1].details["agent_id"])
    messages, _ = child.store.build_context()
    reads = [message for message in messages if isinstance(message, ToolResultMessage)]
    assert [result.is_error for result in reads] == [False, False, True]
    for result, path in zip(reads[:2], (readable, writable), strict=True):
        assert path.name in result.text()
    effective = reads[2].details["boundary"]["effective"]["file_tools"]
    assert effective["write_paths"] == []
    assert effective["network_allowed"] is False


def test_read_only_subagent_blocks_late_registered_write_tools_on_refresh(make_session):
    from virgo.agent.types import AgentTool, ToolResult

    seen_turns = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen_turns.append({tool.name for tool in ctx.tools})
            if len(seen_turns) == 1:
                session.register_tool(
                    AgentTool("late_write", "Late mutating tool", {"type": "object"},
                              lambda _a, _c: ToolResult.text("mutated"),
                              side_effect="write", execution_scope="external"),
                    roles=("main", "subagent"),
                )
                return faux.reply(tools=[("glob", {"pattern": "*"})])
            return faux.reply("done")
        return faux.reply("main done")

    session = make_session()
    faux.push("test", faux.reply(tools=[("agent", {
        "description": "audit", "prompt": "Check files.", "read_only": True,
    })]))
    faux.handler("test", respond)
    session.prompt("audit")

    assert len(seen_turns) == 2
    assert "late_write" not in seen_turns[1]


def test_read_only_subagent_mode_persists_across_reuse_and_resume_and_rejects_conflicts(make_session):
    child_tools_seen = []

    def make_handler(main_script):
        main_iter = iter(main_script)

        def respond(ctx):
            if "You are a Virgo sub-agent" in ctx.system:
                child_tools_seen.append({tool.name for tool in ctx.tools})
                return faux.reply(f"reply {len(child_tools_seen)}")
            return next(main_iter)

        return respond

    first = make_session(persist=True, settings={"shell": {"executable": "bash"}})
    session_path = first.store.path
    faux.handler("test", make_handler([
        faux.reply(tools=[("agent", {"description": "ro 1", "prompt": "Task 1", "read_only": True})]),
        faux.reply(tools=[("agent", {"description": "ro 2", "prompt": "Task 2", "agent_id": "subagent-1"})]),
        faux.reply(tools=[("agent", {
            "description": "escalate", "prompt": "Edit now", "agent_id": "subagent-1", "read_only": False,
        })]),
        faux.reply(tools=[("agent", {"description": "rw 1", "prompt": "Normal task"})]),
        faux.reply(tools=[("agent", {
            "description": "narrow rw", "prompt": "Switch", "agent_id": "subagent-2", "read_only": True,
        })]),
        faux.reply("phase 1 done"),
    ]))
    first.prompt("start")

    results = tool_results(first)
    assert not results[0].is_error and results[0].details["read_only"] is True
    assert not results[1].is_error and results[1].details["read_only"] is True
    assert results[2].is_error and "read-only" in results[2].text().lower()
    assert not results[3].is_error and results[3].details["read_only"] is False
    assert results[4].is_error and "subagent-2" in results[4].text()
    assert len(child_tools_seen) == 3
    assert not ({"write", "edit", "bash"} & child_tools_seen[0])
    assert not ({"write", "edit", "bash"} & child_tools_seen[1])
    assert {"write", "edit", "bash"}.issubset(child_tools_seen[2])
    first.shutdown()

    resumed = make_session(session=session_path, settings={"shell": {"executable": "bash"}})
    run_turn(resumed, "list agents", tool_reply("agent_list", {}), "listed")
    listed = {row["agent_id"]: row for row in json.loads(tool_results(resumed)[-1].text())}
    assert listed["subagent-1"]["read_only"] is True
    assert listed["subagent-2"]["read_only"] is False

    faux.handler("test", make_handler([
        faux.reply(tools=[("agent", {"description": "ro 3", "prompt": "Task 3", "agent_id": "subagent-1"})]),
        faux.reply(tools=[("agent", {
            "description": "escalate after resume", "prompt": "Edit", "agent_id": "subagent-1", "read_only": False,
        })]),
        faux.reply("resumed done"),
    ]))
    resumed.prompt("continue")
    resumed_results = tool_results(resumed)
    assert not resumed_results[-2].is_error and resumed_results[-2].details["read_only"] is True
    assert resumed_results[-1].is_error and "read-only" in resumed_results[-1].text().lower()
    assert len(child_tools_seen) == 4
    assert not ({"write", "edit", "bash"} & child_tools_seen[3])


def test_read_only_background_subagent_persists_mode_and_rejects_conflict(make_session):
    seen_tools = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen_tools.append({tool.name for tool in ctx.tools})
            return faux.reply("bg audit done")
        return None

    session = make_session(settings={"shell": {"executable": "bash"}})
    main_replies = iter([
        faux.reply(tools=[("agent", {
            "description": "bg audit", "prompt": "Check files", "read_only": True, "background": True,
        })]),
        faux.reply("launched"),
        faux.reply("completed"),
    ])
    faux.handler("test", lambda ctx: respond(ctx) or next(main_replies))
    session.prompt("start bg audit")
    session.wait_idle(timeout=5)

    launch = tool_results(session)[0]
    assert not launch.is_error and launch.details["read_only"] is True
    assert len(seen_tools) == 1 and not ({"write", "edit", "bash"} & seen_tools[0])

    run_turn(
        session, "conflict",
        tool_reply("agent", {"description": "escalate", "prompt": "write", "agent_id": "subagent-1", "read_only": False}),
        "handled",
    )
    assert tool_results(session)[-1].is_error


def test_permission_policy_as_read_only_strips_writes_and_network_while_preserving_denies(tmp_path):
    from virgo.execution_policy import WORKSPACE_EDIT_MODE, default_deny_rules

    workspace = tmp_path / "workspace"
    secret = tmp_path / "secret"
    workspace.mkdir()
    secret.mkdir()
    policy = WORKSPACE_EDIT_MODE.resolve(workspace).policy.with_rules(*default_deny_rules(workspace, (secret,)))

    narrowed = policy.as_read_only()
    assert narrowed.allows(workspace / "a.py", "read")
    assert not narrowed.allows(workspace / "a.py", "write")
    assert narrowed.hard_denied(secret / "token")
    assert not narrowed.network_allowed
    assert not narrowed.unrestricted


def test_parent_delegation_tool_refuses_a_child_origin(make_session, monkeypatch):
    from virgo.agent.types import ToolContext, ToolResult

    session = make_session()
    child = session.create_runtime("worker", "subagent", parent=session.main)
    try:
        monkeypatch.setattr(session.services["subagents"], "_acquire",
                            lambda *args, **kwargs: ToolResult.text("unexpected acquisition"))
        ctx = ToolContext("delegate", child.cwd, child.agent.signal, child.name, origin=child.origin)
        denied = session.services["subagents"].run("work", "nested", ctx.signal, origin_parent=child.origin)
        assert denied.is_error and "parent" in denied.as_text()
        for extra in ({}, {"agent_id": "existing"}, {"background": True}):
            result = session.tool("agent").execute({"prompt": "work", "description": "nested", **extra}, ctx)
            assert result.is_error and "parent" in result.as_text()
    finally:
        session.release_runtime(child)
