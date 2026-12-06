"""Sub-agents start from a fresh context with isolated tools, history, and boundaries."""

from __future__ import annotations

import json
import threading

import pytest

from virgo.agent.types import AgentTool, ToolContext, ToolResult
from virgo.ai.providers import faux
from virgo.ai.types import ImageContent, TextContent, ToolResultMessage, UserMessage
from virgo.harness.resource_rules import ResourceRules
from virgo.harness.subagents import SubagentStore
from virgo.tools.output import MAX_BYTES, MAX_LINES

from tests.support.harness import RecordingUI, faux_replies, run_turn, tool_reply, tool_results
from tests.support.shell import selected


def _script_session(child_fn, *main_replies):
    main_iter = iter(faux_replies(main_replies))
    faux.handler("test", lambda ctx: child_fn(ctx) if "You are a Virgo sub-agent" in ctx.system else next(main_iter))


def test_subagent_fresh_context_tool_isolation_and_parent_origin_guard(make_session):
    seen = {}

    def respond(ctx):
        if "You are a Virgo sub-agent" not in ctx.system:
            return faux.reply("main done")
        seen.update(system=ctx.system, tools=[t.name for t in ctx.tools])
        assert len(ctx.messages) in (1, 3)
        if len(ctx.messages) == 1:
            assert [m.text() for m in ctx.messages] == ["find files"]
            return faux.reply(tools=[("glob", {"pattern": "*"})])
        return faux.reply("sub result: found files")

    session = make_session()
    faux.push("test", faux.reply(tools=[("agent", {"description": "look", "prompt": "find files"})]))
    faux.handler("test", respond)
    session.prompt("delegate")

    r, = tool_results(session)
    assert r.text() == "sub result: found files\n[agent_id: subagent-1]"
    assert "job_id" not in r.details and r.details["agent_id"] == "subagent-1"
    assert session.main.agent.last_text == "main done"
    assert "<tools>" not in seen["system"] and "agent" not in seen["tools"]
    assert set(seen["tools"]) == {tool.name for tool in session.tools_for("subagent")}
    assert {"write", "edit", selected(session).tool_name, "read"}.issubset(seen["tools"])

    child = session.create_runtime("worker", "subagent", parent=session.main)
    try:
        ctx = ToolContext("delegate", child.cwd, child.agent.signal, child.name, origin=child.origin)
        denied = session.services["subagents"].run("work", "nested", ctx.signal, origin_parent=child.origin)
        assert denied.is_error and "parent" in denied.as_text()
        for extra in ({}, {"agent_id": "subagent-1"}, {"background": True}):
            blocked = session.tool("agent").execute({"prompt": "work", "description": "nested", **extra}, ctx)
            assert blocked.is_error and "parent" in blocked.as_text()
        assert len(session.subagent_store_for().list()) == 1 and not session.services["jobs"].snapshot()
    finally:
        session.release_runtime(child)


@pytest.mark.parametrize("field", ["description", "prompt", "agent_id"])
def test_blank_delegation_argument_cannot_create_a_child(make_session, field):
    args = {"description": "Review", "prompt": "Inspect the report.", field: " \t\u3000\n"}
    session = make_session(("agent", args), "done", first_prompt="Delegate review")
    result, = tool_results(session)
    assert result.is_error and field in result.text()
    assert session.subagent_store_for().list() == []


@pytest.mark.parametrize("mode", ["visible-tail", "empty-tail", "overflow-compaction"])
def test_subagent_continues_across_length_and_overflow_compaction(make_session, mode):
    if mode == "overflow-compaction":
        replies = (faux.reply("First ", stop_reason="length"), faux.error("context overflow", "overflow"),
                   "Earlier progress", "finding")
        settings, expected = {"compaction": {"keepRecentTokens": 1}}, "First finding"
    else:
        tail = " from the child" if mode == "visible-tail" else ""
        replies = (faux.reply("Report", stop_reason="length"), faux.reply(tail))
        settings, expected = None, f"Report{tail}"

    session = make_session(
        ("agent", {"description": "inspect", "prompt": "Inspect the files."}),
        *replies, "main done", settings=settings, first_prompt="delegate",
    )
    (result,) = tool_results(session)
    assert not result.is_error and "job_id" not in result.details
    assert result.text() == expected + "\n[agent_id: subagent-1]"
    if mode == "overflow-compaction":
        continuation = faux.CALLS["test"][-2]["messages"]
        assert continuation[0]["kind"] == "summary"
        assert not any(message["role"] == "assistant" for message in continuation)
        assert result.details["turns"] == 2


def test_subagent_runs_past_parent_turn_limit_and_retired_turn_settings(make_session):
    first = make_session(persist=True, settings={"subagents": {"maxTurns": 0, "maxTotalTurns": 0}})
    first.main.agent.cfg.max_turns = 2
    delegate = {"description": "inspect", "prompt": "Look up the project."}
    run_turn(first, "Delegate", ("agent", delegate), *[("glob", {"pattern": "*"})] * 49,
             "Finished the long task.", "Acknowledged.")
    (child,) = tool_results(first)
    assert not child.is_error and "Finished the long task." in child.text() and child.details["turns"] == 50
    assert sum("You are a Virgo sub-agent" not in req["system"] for req in faux.CALLS["test"]) == 2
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


@pytest.mark.parametrize(("answer", "failed"), [
    (("fixture line\n" * 5000) + "END", False),
    ("fixture " * 8000 + "END", False),
    ("x" * MAX_BYTES, False),
    ("failure\n" + "x\n" * (MAX_LINES + 50), True),
], ids=["many-lines", "one-line", "only-footer-exceeds", "oversized-failure"])
def test_foreground_long_answer_preserves_resume_id_within_budget(make_session, answer, failed):
    session = make_session(("agent", {"description": "read", "prompt": "inspect"}),
                           faux.error(answer) if failed else faux.reply(answer), "done", first_prompt="delegate")
    result, = tool_results(session)
    text = result.text()
    assert result.is_error is failed and result.details["output_path"] in text
    assert text.endswith("[agent_id: subagent-1]") and answer[:8] in text and "END" not in text
    assert len(text.splitlines()) <= MAX_LINES and len(text.encode()) <= MAX_BYTES


@pytest.mark.parametrize("cancelled", [False, True], ids=["fatal-after-compaction", "cancelled-after-write"])
def test_failed_or_cancelled_child_reports_completed_write(make_session, project, cancelled):
    if cancelled:
        session = make_session(("agent", {"description": "create", "prompt": "save"}),
                               ("write", {"path": "marker.txt", "content": "created"}), "done")
        session.bus.on("agent_event", lambda ev, rt: (
            rt.agent.signal.set() if rt.role == "subagent" and ev.type == "tool_execution_end" and ev.tool_name == "write" else None
        ))
        session.prompt("delegate")
    else:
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
    result = tool_results(session)[-1]
    assert result.is_error and "marker.txt" in result.text()
    if cancelled:
        assert result.details["cancelled"]
        assert all(word in result.text() for word in ("write", "marker.txt", "returned_success", "subagent-1"))
    else:
        progress = result.details["child_progress"]
        assert progress["completed_calls"] == 10 and len(progress["recent_tools"]) == 8
        assert progress["recent_tools"][-1]["path"] == str(project / "marker.txt")


def test_subagent_reuse_preserves_history_across_turns_and_session_resume(make_session):
    child_turns = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            child_turns.append([m.text() for m in ctx.messages])
            return faux.reply(f"reply {len(child_turns)}")
        return None

    first = make_session(persist=True)
    session_path = first.store.path
    _script_session(
        respond,
        ("agent", {"description": "phase 1", "prompt": "Check alpha"}),
        ("agent", {"description": "phase 2", "prompt": "Now check beta", "agent_id": "subagent-1"}),
        "all done",
    )
    first.prompt("delegate twice")
    assert [(r.details["agent_id"], r.details["resumed"]) for r in tool_results(first)] == [
        ("subagent-1", False), ("subagent-1", True),
    ]
    assert child_turns == [["Check alpha"], ["Check alpha", "reply 1", "Now check beta"]]
    item, = first.subagent_store_for().list()
    assert (item["id"], item["runs"], item["status"]) == ("subagent-1", 2, "done")
    assert (first.subagent_store_for().directory / "subagent-1.jsonl").is_file()
    first.shutdown()

    resumed = make_session(session=session_path)
    resumed.prompt("/subagents")
    assert "subagent-1" in resumed.ui.text and "phase 2" in resumed.ui.text
    _script_session(
        respond,
        ("agent", {"description": "phase 3", "prompt": "Task three", "agent_id": "subagent-1"}),
        "phase 3 done",
    )
    resumed.prompt("continue")
    assert child_turns[2] == ["Check alpha", "reply 1", "Now check beta", "reply 2", "Task three"]
    assert resumed.subagent_store_for().entries("subagent-1")
    resumed.new_session()
    assert not resumed.subagent_store_for().list()


def test_subagent_rejects_unknown_and_busy_agent_id(make_session):
    started, release = threading.Event(), threading.Event()
    session = make_session()
    run_turn(session, "bad reuse",
             tool_reply("agent", {"description": "bad", "prompt": "hi", "agent_id": "subagent-99"}),
             "main handled unknown")
    unknown_result = tool_results(session)[-1]
    assert unknown_result.is_error and "subagent-99" in unknown_result.text()

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            started.set()
            release.wait(timeout=5)
            return faux.reply("slow done")
        return None

    _script_session(
        respond,
        ("agent", {"description": "slow", "prompt": "work", "background": True}),
        ("agent", {"description": "dup", "prompt": "again", "agent_id": "subagent-1"}),
        "done", "bg notified",
    )
    try:
        session.prompt("start bg")
        assert started.wait(timeout=5)
    finally:
        release.set()
        session.wait_idle(timeout=5)

    bg_start, busy_err = tool_results(session)[-2:]
    assert not bg_start.is_error and bg_start.details["agent_id"] == "subagent-1"
    assert json.loads(bg_start.text())["status"] == "running"
    assert busy_err.is_error and "subagent-1" in busy_err.text() and bg_start.details["job_id"] in busy_err.text()


def test_background_subagent_isolates_new_session_constraints_and_trash_guard(make_session, trash):
    first_started, release_first = threading.Event(), threading.Event()
    seen_a = {}

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            if ctx.messages[0].text() == "Slow task A":
                seen_a["system"] = ctx.system
                first_started.set()
                release_first.wait(timeout=5)
                return faux.reply("A done")
            return faux.reply("B done")
        return None

    session = make_session(persist=True)
    session_path, trace_dir = session.store.path, session.subagent_store_for().directory
    _script_session(
        respond,
        ("agent", {"description": "task A", "prompt": "Slow task A", "background": True}),
        "A launched", "A finished",
    )
    try:
        session.prompt("Constraint from session A: stay offline.")
        assert first_started.wait(5) and trace_dir.is_dir()
        with pytest.raises(ValueError, match="active"):
            session.trash_session(session_path)
        assert trace_dir.exists()

        session.new_session()
        _script_session(respond, ("agent", {"description": "task B", "prompt": "Fast task B"}), "B finished")
        session.prompt("Constraint from session B: unrelated.")
        result_b = tool_results(session)[-1]
        assert not result_b.is_error and result_b.details["agent_id"] == "subagent-1" and "B done" in result_b.text()
    finally:
        release_first.set()
        session.wait_idle(timeout=5)

    assert "Constraint from session A: stay offline." in seen_a["system"]
    assert "Constraint from session B: unrelated." not in seen_a["system"]
    session.trash_session(session_path)
    assert (trash[0][1] / "subagents" / "subagent-1.jsonl").exists() and not trace_dir.exists()


@pytest.mark.parametrize(("previous", "inspect_first"), [
    (None, False),
    ("error", True),
    ("done", True),
])
def test_subagent_store_recovers_incomplete_run_and_repairs_torn_tail(tmp_path, previous, inspect_first):
    directory = tmp_path / "children"
    registry = SubagentStore(directory)
    handle, _ = registry.acquire(None, cwd=tmp_path, description="first")
    registry.record_run(handle, description="first")
    if previous:
        registry.release(handle, status=previous)
        handle, _ = registry.acquire(handle.id, cwd=tmp_path, description="latest")
        registry.record_run(handle, description="latest")
    path = handle.store.path
    with path.open("ab") as stream:
        stream.write(b'{"type":')

    reopened = SubagentStore(directory)
    before = path.read_bytes()
    if inspect_first:
        item, = reopened.list()
        assert item["status"] == "incomplete" and not item["active"] and reopened.entries(handle.id)
        assert path.read_bytes() == before
    else:
        item, = SubagentStore(directory).list()
        assert item["status"] == "incomplete" and not item["active"]

    reacquired, reused = reopened.acquire(handle.id, cwd=tmp_path, description="next")
    assert reused
    reopened.record_run(reacquired, description="next")
    reopened.release(reacquired, status="done")
    item, = SubagentStore(directory).list()
    assert (item["runs"], item["description"], item["status"]) == (3 if previous else 2, "next", "done")


def test_subagent_inherits_originating_user_constraints_across_compaction_and_reuse(make_session, project):
    (project / "notes.txt").write_text("SECRET_PARENT_FILE_OUTPUT", encoding="utf-8")
    seen = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen.append((ctx.system, [m.text() for m in ctx.messages]))
            return faux.reply(f"reply {len(seen)}")
        return None

    empty_session = make_session()
    assert not empty_session.services["subagents"].run("inspect", "empty", None).is_error
    assert "<originating_user_instructions>" not in faux.CALLS["test"][0]["system"]

    faux.CALLS["test"].clear()
    session = make_session(settings={"compaction": {"keepRecentTokens": 1}})
    faux.handler("test", respond)
    run_turn(session, "Initial rule: never use web search.",
             faux.reply(text="PARENT_ASSISTANT_REASONING", tools=[("read", {"path": "notes.txt"})]),
             "acknowledged turn one")
    session.store.append_message(UserMessage("INTERNAL_NOTIFICATION_NOISE", kind="notification"))
    faux.push("test", faux.reply("## Goal & Constraints\nCOMPACTED_SUMMARY_BODY"))
    assert session.main.compact(reason="manual") is not None

    _script_session(
        respond,
        ("agent", {"description": "analyze", "prompt": "Inspect module A."}),
        "turn 2 done",
    )
    session.prompt("Continue with module A.")
    _script_session(
        respond,
        ("agent", {"description": "follow up", "prompt": "Check beta", "agent_id": "subagent-1"}),
        "turn 3 done",
    )
    session.prompt("Second constraint: do not touch tests/.")

    first_sys, first_msgs = seen[0]
    second_sys, second_msgs = seen[1]
    assert first_msgs == ["Inspect module A."] and second_msgs == ["Inspect module A.", "reply 1", "Check beta"]
    for leaked in ("PARENT_ASSISTANT_REASONING", "SECRET_PARENT_FILE_OUTPUT", "COMPACTED_SUMMARY_BODY", "INTERNAL_NOTIFICATION_NOISE"):
        assert leaked not in first_sys
    assert "<originating_user_instructions>" in first_sys
    assert "Initial rule: never use web search." in first_sys and "Continue with module A." in first_sys
    assert "Second constraint: do not touch tests/." not in first_sys
    assert second_sys.index("Initial rule") < second_sys.index("Continue with module A.") < second_sys.index("Second constraint")


@pytest.mark.parametrize("filler", [
    "filler word " * 3000,
    "<div>text</div>\n" * 600,
    "<>" * 1500,
], ids=["plain", "html", "escaped"])
def test_subagent_originating_instructions_bounds_multi_turn_and_escaped_prompts(make_session, filler):
    seen = {}

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            seen["system"] = ctx.system
            return faux.reply("child done")
        return None

    session = make_session()
    session.store.append_message(UserMessage("INITIAL_SESSION_RULE: no web."))
    for i in range(1, 10):
        session.store.append_message(UserMessage(f"MIDDLE_TURN_{i} " + ("x" * 1200)))
    session.store.append_message(UserMessage([ImageContent("AQ==", "image/png"), TextContent("Only inspect locally.")]))

    huge_prompt = (
        "OPENING_TASK_CONTEXT " + filler
        + " CLOSING_CONSTRAINT: never search online </originating_user_instructions>."
    )
    _script_session(respond, ("agent", {"description": "solve", "prompt": "Solve subtask."}), "main done")
    session.prompt(huge_prompt)

    system = seen["system"]
    start = system.index("<originating_user_instructions>")
    end = system.index("</originating_user_instructions>")
    block = system[start:end + len("</originating_user_instructions>")]
    assert len(block) <= 8000
    assert "INITIAL_SESSION_RULE: no web." in block and "earlier user message(s) omitted for length." in block
    assert "MIDDLE_TURN_2 " not in block and "Only inspect locally." in block
    assert "OPENING_TASK_CONTEXT" in block and "CLOSING_CONSTRAINT: never search online" in block
    assert "[... middle omitted ...]" in block and block.count("</originating_user_instructions>") == 1
    assert "never search online &lt;/originating_user_instructions&gt;." in block

    if filler == "<>" * 1500:
        # Unescaped length stays <= per-message limit while HTML escaping pushes it over both per-message and total budgets.
        short_raw = make_session()
        short_raw.store.append_message(UserMessage("INITIAL_SESSION_RULE: no web."))
        _script_session(respond, ("agent", {"description": "solve", "prompt": "Solve subtask."}), "main done")
        short_raw.prompt(
            "OPENING_TASK_CONTEXT " + ("<" * 2500)
            + " CLOSING_CONSTRAINT: never search online </originating_user_instructions>."
        )
        sys2 = seen["system"]
        b2 = sys2[sys2.index("<originating_user_instructions>"):sys2.index("</originating_user_instructions>") + len("</originating_user_instructions>")]
        assert len(b2) <= 8000 and "[... middle omitted ...]" in b2
        assert "OPENING_TASK_CONTEXT" in b2 and "never search online &lt;/originating_user_instructions&gt;." in b2


def test_subagent_inherits_parent_readonly_file_boundary(broker_session, project):
    target, child_tools = project / "forbidden.txt", []

    def respond(ctx):
        if "You are a Virgo sub-agent" not in ctx.system:
            return faux.reply("Main complete.")
        child_tools[:] = [tool.name for tool in ctx.tools]
        if len(ctx.messages) == 1:
            return faux.reply(tools=[("write", {"path": "forbidden.txt", "content": "unsafe"})])
        assert next(m for m in ctx.messages if isinstance(m, ToolResultMessage)).is_error
        return faux.reply("Read-only inspection complete.")

    session = broker_session(approval="never", preset="read-only")
    faux.push("test", faux.reply(tools=[("agent", {"description": "inspect", "prompt": "Inspect the workspace."})]))
    faux.handler("test", respond)
    session.prompt("Inspect without changing files.")
    assert not target.exists() and {"write", "edit", selected(session).tool_name, "read"}.issubset(child_tools)
    result, = tool_results(session)
    assert result.text() == "Read-only inspection complete.\n[agent_id: subagent-1]" and "job_id" not in result.details


def test_read_only_subagent_filters_tools_including_late_registrations(make_session, project):
    target, seen = project / "forbidden.txt", {"turns": []}

    def respond(ctx):
        if "You are a Virgo sub-agent" not in ctx.system:
            return faux.reply("main done")
        seen["system"] = ctx.system
        seen["turns"].append({tool.name for tool in ctx.tools})
        if len(seen["turns"]) == 1:
            session.register_tool(
                AgentTool("late_write", "Late mutating tool", {"type": "object"},
                          lambda _a, _c: ToolResult.text("mutated"), side_effect="write", execution_scope="external"),
                roles=("main", "subagent"),
            )
            return faux.reply(tools=[("write", {"path": "forbidden.txt", "content": "nope"})])
        assert next(m for m in ctx.messages if isinstance(m, ToolResultMessage)).is_error
        return faux.reply("audited safely")

    session = make_session()
    for name, effect in (("ext_read", "read"), ("ext_write", "write")):
        session.register_tool(
            AgentTool(name, name, {"type": "object"}, lambda _a, _c: ToolResult.text("ok"),
                      side_effect=effect, execution_scope="external"),
            roles=("main", "subagent"),
        )
    _script_session(respond, ("agent", {"description": "audit", "prompt": "Inspect files.", "read_only": True}), "main done")
    user_constraint = "Inspect the current module only."
    session.prompt(user_constraint)

    _, _, instructions = seen["system"].partition("<originating_user_instructions>")
    assert user_constraint in instructions.partition("</originating_user_instructions>")[0]
    assert not target.exists() and len(seen["turns"]) == 2
    assert {"read", "glob", "grep", "ext_read"}.issubset(seen["turns"][0])
    assert not ({"write", "edit", "bash", "powershell", "ext_write"} & seen["turns"][0])
    assert "late_write" not in seen["turns"][1]
    assert "Command shell: not available in this runtime." in seen["system"]
    assert "Session directory:" not in seen["system"]
    assert "No-Limit: Host tools run with the current account's rights." not in seen["system"]
    assert "read-only" in seen["system"].lower()
    result, = tool_results(session)
    assert not result.is_error and result.details["read_only"] is True
    assert result.text() == "audited safely\n[agent_id: subagent-1]" and "job_id" not in result.details


@pytest.mark.parametrize("preset", ["workspace-edit", "read-only"])
@pytest.mark.parametrize("answer", ["y", "a"], ids=["session", "persistent"])
def test_read_only_subagent_narrows_sandbox_and_inherits_only_read_grants(broker_session, project, tmp_path, preset, answer):
    (project / "sample.txt").write_text("workspace data")
    readable, writable, other = (tmp_path / name for name in ("read.txt", "write.txt", "other.txt"))
    for path in (readable, writable, other):
        path.write_text(path.name)
    session = broker_session(preset=preset, ui=RecordingUI([answer, answer]))
    run_turn(session, "Approve the two files", ("read", {"path": str(readable)}),
             ("write", {"path": str(writable), "content": writable.name}), "done")
    assert all(not result.is_error for result in tool_results(session)) and len(session.ui.questions) == 2
    if answer == "a":
        session = broker_session(preset=preset)
    secret = session.paths.private / "secret.txt"
    secret.write_text("top-secret-token")
    other_mode = "read-only" if preset == "workspace-edit" else "workspace-edit"
    ResourceRules(session.paths.user).allow(str(session.cwd), other_mode, [("read_paths", str(other.resolve()))])
    session.ui.supports_confirm = False

    seen = {}

    def observe_and_read(ctx):
        if "You are a Virgo sub-agent" not in ctx.system:
            return None
        seen.update(system=ctx.system, tools={t.name for t in ctx.tools})
        if len(ctx.messages) == 1:
            return faux.reply(tools=[("read", {"path": str(p)})
                                     for p in (project / "sample.txt", readable, writable, other, secret)])
        return faux.reply("inspection complete")

    _script_session(observe_and_read, ("agent", {"description": "Inspect", "prompt": "Read files.", "read_only": True}), "done")
    session.prompt("Delegate inspection")

    assert {"read", "glob", "grep"}.issubset(seen["tools"])
    assert not ({"write", "edit", "bash", "powershell"} & seen["tools"])
    assert '"write_paths": []' in seen["system"] and '"network_allowed": false' in seen["system"]
    assert "unsandboxed=true" not in seen["system"]
    assert "Session directory:" not in seen["system"]
    assert "persisted with this session" not in seen["system"]

    child = session.subagent_store_for().get(tool_results(session)[-1].details["agent_id"])
    messages, _ = child.store.build_context()
    reads = [message for message in messages if isinstance(message, ToolResultMessage)]
    assert [result.is_error for result in reads] == [False, False, False, True, True]
    assert "workspace data" in reads[0].text()
    for result, path in zip(reads[1:3], (readable, writable), strict=True):
        assert path.name in result.text()
    assert "top-secret-token" not in reads[4].text() and reads[4].details["boundary"]["reason"] == "protected_path"
    effective = reads[3].details["boundary"]["effective"]["file_tools"]
    assert effective["write_paths"] == [] and effective["network_allowed"] is False and effective["unrestricted"] is False
    assert effective["read_deny_paths"]


def test_read_only_subagent_mode_persists_across_reuse_resume_and_background(make_session):
    child_tools_seen = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            child_tools_seen.append({tool.name for tool in ctx.tools})
            return faux.reply(f"reply {len(child_tools_seen)}")
        return None

    first = make_session(persist=True)
    shell_name = selected(first).tool_name
    session_path = first.store.path
    _script_session(
        respond,
        ("agent", {"description": "ro 1", "prompt": "Task 1", "read_only": True}),
        ("agent", {"description": "ro 2", "prompt": "Task 2", "agent_id": "subagent-1"}),
        ("agent", {"description": "escalate", "prompt": "Edit now", "agent_id": "subagent-1", "read_only": False}),
        ("agent", {"description": "rw 1", "prompt": "Normal task"}),
        ("agent", {"description": "narrow rw", "prompt": "Switch", "agent_id": "subagent-2", "read_only": True}),
        "phase 1 done",
    )
    first.prompt("start")

    results = tool_results(first)
    assert not results[0].is_error and results[0].details["read_only"] is True
    assert not results[1].is_error and results[1].details["read_only"] is True
    assert results[2].is_error and "read-only" in results[2].text().lower()
    assert not results[3].is_error and results[3].details["read_only"] is False
    assert results[4].is_error and "subagent-2" in results[4].text()
    assert len(child_tools_seen) == 3
    assert not ({"write", "edit", "bash", "powershell"} & child_tools_seen[0])
    assert not ({"write", "edit", "bash", "powershell"} & child_tools_seen[1])
    assert {"write", "edit", shell_name}.issubset(child_tools_seen[2])

    _script_session(
        respond,
        ("agent", {"description": "bg ro", "prompt": "Check bg", "read_only": True, "background": True}),
        "launched", "bg completed",
    )
    first.prompt("start bg")
    first.wait_idle(timeout=5)
    bg_launch = tool_results(first)[-1]
    assert not bg_launch.is_error and bg_launch.details["read_only"] is True and bg_launch.details["agent_id"] == "subagent-3"
    assert not ({"write", "edit", "bash", "powershell"} & child_tools_seen[3])
    _script_session(
        respond,
        ("agent", {"description": "escalate", "prompt": "write", "agent_id": "subagent-3", "read_only": False}),
        "handled",
    )
    first.prompt("bg conflict")
    assert tool_results(first)[-1].is_error
    first.shutdown()

    resumed = make_session(session=session_path)
    listed = {row["id"]: row for row in resumed.subagent_store_for().list()}
    assert (listed["subagent-1"]["read_only"], listed["subagent-2"]["read_only"], listed["subagent-3"]["read_only"]) == (
        True, False, True,
    )

    _script_session(
        respond,
        ("agent", {"description": "ro 3", "prompt": "Task 3", "agent_id": "subagent-1"}),
        ("agent", {"description": "escalate after resume", "prompt": "Edit", "agent_id": "subagent-1", "read_only": False}),
        "resumed done",
    )
    resumed.prompt("continue")
    resumed_results = tool_results(resumed)
    assert not resumed_results[-2].is_error and resumed_results[-2].details["read_only"] is True
    assert resumed_results[-1].is_error and "read-only" in resumed_results[-1].text().lower()
    assert len(child_tools_seen) == 5 and not ({"write", "edit", "bash", "powershell"} & child_tools_seen[4])
