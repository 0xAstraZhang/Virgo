"""Reusable children and their owning lead can recall the same retained conversation."""

import json
import uuid

from virgo.ai.providers import faux
from virgo.ai.types import ToolResultMessage

from tests.support.harness import run_tool, run_turn, tool_results


def test_child_recalls_exact_text_and_long_output_after_compaction_and_reopen(make_session, python_command):
    from tests.support.shell import selected

    first = make_session(persist=True, settings={"compaction": {"keepRecentTokens": 1}})
    early_text = "The exact value is " + uuid.uuid4().hex
    output_text = uuid.uuid4().hex
    shell = selected(first)
    cmd = python_command(f"print('{output_text}'); print('x' * 6000); print('log receipt')", shell=shell)
    run_turn(first, "delegate", ("agent", {"description": "capture", "prompt": early_text}),
             (shell.tool_name, {"command": cmd, "preview_kib": 1}), "recorded", "done")
    run_turn(first, "summarize", ("agent", {"agent_id": "subagent-1", "description": "compact", "prompt": "Summarize."}),
             ("compact_context", {}), "Earlier work completed.", "ready", "done")
    handle = first.subagent_store_for().get("subagent-1")
    assert handle.store.last_compaction()["reason"] == "model_requested"
    path = first.store.path
    first.shutdown()

    resumed = make_session(session=path)
    owner_hit = run_tool(resumed, "look up retained child", "history_search",
                         {"agent_id": handle.id, "query": "exact value"})
    assert not owner_hit.is_error, owner_hit.text()
    entry, = json.loads(owner_hit.text())["matches"]
    assert entry["excerpt"] == early_text
    owner_read = run_tool(resumed, "read child page", "history_read", {"agent_id": handle.id, "id": entry["id"]})
    assert json.loads(owner_read.text())["text"] == early_text

    # Feed only the provider-visible results into subsequent requests.
    seen = []

    def recall(ctx):
        if "You are a Virgo sub-agent" not in ctx.system:
            return faux.reply("done")
        last = ctx.messages[-1]
        if not isinstance(last, ToolResultMessage):
            assert early_text not in [message.text() for message in ctx.messages]
            return faux.reply(tools=[("history_search", {"query": "exact value"})])
        assert not last.is_error, last.text()
        seen.append(last.tool_name)
        if last.tool_name == "history_search":
            match, = json.loads(last.text())["matches"]
            if match["role"] == "toolResult":
                return faux.reply(tools=[("read_output", {"output_id": match["output_id"], "byte_limit": 100})])
            return faux.reply(tools=[("history_read", {"id": match["id"]})])
        if last.tool_name == "history_read":
            assert json.loads(last.text())["text"] == early_text
            return faux.reply(tools=[("history_search", {"query": "log receipt", "tool_name": shell.tool_name})])
        assert output_text in last.text()
        return faux.reply("recovered")

    faux.push("test", faux.reply(tools=[("agent", {"agent_id": handle.id, "description": "recall", "prompt": "Recall."})]))
    faux.handler("test", recall)
    resumed.prompt("continue")
    result = tool_results(resumed)[-1]
    assert not result.is_error and "recovered" in result.text(), result.text()
    assert seen == ["history_search", "history_read", "history_search", "read_output"]


def test_read_only_child_can_search_itself_but_cannot_select_parent_or_sibling(make_session):
    session = make_session()
    run_turn(session, "parent private marker", ("agent", {"description": "sibling", "prompt": "sibling private marker"}),
             "sibling complete", "done")
    run_turn(session, "delegate", ("agent", {"description": "own", "prompt": "own marker", "read_only": True}),
             ("history_search", {"query": "marker"}),
             ("history_search", {"query": "marker", "agent_id": "main"}),
             ("history_read", {"id": "anything", "agent_id": "subagent-1"}), "complete", "done")
    history, _ = session.subagent_store_for().get("subagent-2").store.build_context()
    own, parent, sibling = [m for m in history if isinstance(m, ToolResultMessage)]
    assert not own.is_error, own.text()
    assert [hit["excerpt"] for hit in json.loads(own.text())["matches"]] == ["own marker"]
    assert parent.is_error and sibling.is_error
    assert "private marker" not in parent.text() + sibling.text()

    session.new_session()
    assert run_tool(session, "find previous owner", "history_search",
                    {"agent_id": "subagent-2", "query": "marker"}).is_error


def test_parent_can_recover_original_child_tool_arguments_after_compaction(make_session):
    from virgo.ai.types import AssistantMessage, ThinkingContent, ToolCall

    session = make_session(persist=True)
    run_turn(session, "delegate", ("agent", {"description": "inspect", "prompt": "Inspect."}), "done", "done")
    child = session.subagent_store_for().get("subagent-1")
    arguments = {"path": "fántasy/example", "limit": 93}
    entry = child.store.append_message(AssistantMessage([
        ThinkingContent("unpublished internal note"),
        ToolCall("call17", "read", arguments), ToolCall("call18", "glob", {"pattern": "*"}),
    ]))
    child.store.append("compaction", summary="read files", kept_ids=[])
    hit = run_tool(session, "find a historical tool call", "history_search",
                   {"agent_id": child.id, "query": "fántasy", "scope": "tool_calls", "tool_name": "read"})
    assert not hit.is_error, hit.text()
    item, = json.loads(hit.text())["matches"]
    assert item["id"] == entry
    result = run_tool(session, "read historical tool calls", "history_read",
                      {"agent_id": child.id, "scope": "tool_calls", "id": item["id"]})
    assert not result.is_error, result.text()
    body = json.loads(result.text())["text"]
    assert "unpublished internal note" not in body
    assert [json.loads(line) for line in body.splitlines()] == [
        {"id": "call17", "name": "read", "arguments": arguments},
        {"id": "call18", "name": "glob", "arguments": {"pattern": "*"}},
    ]


def test_history_for_extension_child_without_a_journal_cannot_borrow_lead_history(make_session):
    from threading import Event

    from virgo.agent.types import ToolContext

    session = make_session("secret parent text", first_prompt="private")
    child = session.create_runtime("extension-worker", "subagent", parent=session.main)
    try:
        ctx = ToolContext("lookup", session.cwd, Event(), agent=child.name, origin=child.origin)
        result = session.tool("history_search", role="subagent").execute({"query": "private"}, ctx)
        assert result.is_error and "no retained" in result.as_text()
    finally:
        session.release_runtime(child)


def test_archived_assistant_entry_without_content_does_not_break_child_lookup(make_session):
    session = make_session(persist=True)
    run_turn(session, "delegate", ("agent", {"description": "retained", "prompt": "target marker"}), "done", "done")
    child = session.subagent_store_for().get("subagent-1")
    child.store.append("message", message={"role": "assistant"})
    path = session.store.path
    session.shutdown()
    restored = make_session(session=path)
    for scope, expected_count in (("conversation", 1), ("tool_calls", 0)):
        result = run_tool(restored, "find old message", "history_search",
                          {"agent_id": child.id, "query": "target marker", "scope": scope})
        assert not result.is_error, result.text()
        assert len(json.loads(result.text())["matches"]) == expected_count
