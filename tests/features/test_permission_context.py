"""Origin binding survives UI switches, background work and history branches."""
from __future__ import annotations

import threading
from types import SimpleNamespace

from virgo.agent.types import AgentTool, Block, ToolCallEvent, ToolContext, ToolResult
from virgo.ai.providers import faux
from virgo.ai.types import UserMessage
from virgo.harness.extensions import ExtensionAPI
from virgo.harness.origin_context import origin_key, source_for
from virgo.harness.session import Runtime
from virgo.harness.store import SessionStore

from tests.support.execution import child_runtime
from tests.support.harness import tool_call_event


def add(runtime, message):
    runtime.messages.append(message)
    identity = runtime.store.append_message(message) if runtime.store else None
    runtime.ids.append(identity)
    return identity


def event(session, runtime=None):
    runtime = runtime or session.main
    return ToolCallEvent("current", "read", {"path": "README.md"}, session.tool("read"), runtime.name,
                         runtime.cwd, origin=runtime.origin)


def test_direct_main_and_unbound_origin_isolation(make_session):
    session = make_session()
    add(session.main, UserMessage("Original task."))
    ev = tool_call_event(session, "write", {"path": "README.md", "content": "Original task."})
    api = ExtensionAPI(session, "direct-integration")
    # The direct entry point must bind before the mandatory sandbox checks it.
    assert api.authorize_tool(ev) is None
    original = source_for(session, ev)
    key = origin_key(session, ev)

    # Automatic review logs and user messages preserve the key; policy changes invalidate it.
    session.store.append("custom", kind="permission_decision", data={"source": "workspace", "decision": "allow"})
    add(session.main, UserMessage("Continue this task."))
    assert origin_key(session, ev) == key

    session.new_session()
    add(session.main, UserMessage("Unrelated new chat."))
    assert api.authorize_tool(ev) is None
    assert source_for(session, ev) is original
    assert source_for(session, ev).root is original.root
    assert origin_key(session, ev) == key
    assert source_for(session, tool_call_event(session, "read", {"path": "README.md"})) is not original

    session.approval_policy = "never"
    assert origin_key(session, ev) != key

    orphan = tool_call_event(session, "read", {"path": "README.md"}, agent="orphan")
    assert source_for(session, orphan) is None
    assert isinstance(session._before_tool(orphan), Block)
    assert not session.ui.questions


def test_subagent_keeps_parent_task_and_marks_delegation(make_session, monkeypatch):
    session = make_session("child done")
    old_main = session.main
    add(old_main, UserMessage("Original task."))
    source = old_main.origin
    jobs = session.services["jobs"]
    pending, parents = [], []
    monkeypatch.setattr(jobs, "start_callable", lambda _label, fn, **kwargs: (pending.append(fn) or SimpleNamespace(id="job", status="running")))
    session.bus.on("runtime_created", lambda rt: parents.append(rt.parent.origin) if rt.role == "subagent" else None)
    # Direct tool integrations without a pre-attached source (ctx.origin is None)
    # must capture the active runtime before new_session() or worker start.
    ctx = ToolContext("spawn", session.cwd, threading.Event())
    spawned = session.tool("agent").execute({"description": "Inspect", "prompt": "Read file", "background": True}, ctx)
    assert not spawned.is_error
    session.new_session()
    add(session.main, UserMessage("Unrelated task."))
    child_result = pending[0](threading.Event())
    assert not child_result.is_error and parents == [source]
    with child_runtime(session, "worker", parent=old_main) as child:
        ev = event(session, child)
        assert source_for(session, ev).root is source.root
        assert source_for(session, ev).workspace == old_main.cwd
        assert child.origin.identity == source.identity
        assert child.origin.identity != session.main.origin.identity
        assert child.execution_context is old_main.execution_context


def test_branch_source_isolates_entries_and_child_accounting_across_forks(make_session, monkeypatch):
    session = make_session(faux.error("temporary", kind="retryable"), "child complete", persist=True)
    base = add(session.main, UserMessage("Base task."))
    old_leaf = add(session.main, UserMessage("Read the original task's file."))
    source = session.main.origin
    first_key = origin_key(session, event(session))
    assert source.root.anchor is None

    child = Runtime(session, "worker", "subagent", origin_parent=source, tools=[])
    assert child.accounting_store is source.root
    assert source.root.anchor == old_leaf

    session.store.leaf = base
    new_leaf = session.store.append_message(UserMessage("Unrelated branch."))
    assert origin_key(session, event(session)) == first_key

    entry = source.root.append("custom", kind="permission_decision", data={"source": "human", "decision": "allow"})
    assert entry["parent_id"] == old_leaf
    assert session.store.leaf == new_leaf and not session.store.custom("permission_decision")

    monkeypatch.setattr(child.agent.signal, "wait", lambda _seconds: False)
    child.agent.prompt("Read the original task's file.")
    assert session.store.leaf == new_leaf
    assert session.store.custom("model_call") == []
    calls = [e["data"] for e in source.root.entries() if e.get("kind") == "model_call"]
    assert [call["purpose"] for call in calls] == ["retry", "agent"]
    assert all(call["agent"] == "worker" for call in calls)

    reopened = SessionStore.load(session.store.path)
    assert reopened.leaf == new_leaf
    assert not reopened.custom("permission_decision") and not reopened.custom("model_call")


def test_loop_binds_origin_before_tool_hooks_and_execution(make_session):
    session = make_session(("capture_source", {}), "done")
    hook_origins, exec_origins = [], []
    session.register_tool(
        AgentTool("capture_source", "Inspect context", {"type": "object", "properties": {}},
                  lambda _args, ctx: (exec_origins.append(ctx.origin) or ToolResult.text("ok")),
                  side_effect="read"),
        roles=("main", "subagent"),
    )
    session.bus.on("tool_call", lambda ev, _session: hook_origins.append(ev.origin))

    main_source = session.main.origin
    session.prompt("Inspect this task.")

    child = Runtime(session, "worker", "subagent", origin_parent=main_source, tools=[session.tool("capture_source")])
    faux.script("test", faux.reply(tools=[("capture_source", {})]), faux.reply("child done"))
    child.agent.prompt("Inspect as child.")

    assert hook_origins == [main_source, child.origin]
    assert exec_origins == [main_source, child.origin]
