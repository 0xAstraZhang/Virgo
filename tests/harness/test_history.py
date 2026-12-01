import json

from virgo.ai.types import AssistantMessage, TextContent, UserMessage

from tests.support.harness import run_tool


def test_history_after_compaction_and_reopen(make_session):
    session = make_session(persist=True)
    store = session.store
    constraint = "Keep the legacy wire format."
    entry_id = store.append_message(UserMessage(constraint))
    sibling = store.append_message(UserMessage("Private sibling wire format."))
    store.leaf = entry_id
    kept = store.append_message(UserMessage("Next task"))
    store.append("compaction", summary="Previous work completed", mode="summary", kept_ids=[kept])
    path = store.path
    session.new_session()
    session.open_session(path)
    result = run_tool(session, "Find earlier constraints", "history_search", {"query": "wire format"})
    assert json.loads(result.text()) == [{"id": entry_id, "role": "user", "excerpt": constraint}]
    assert run_tool(session, "Read other branch", "history_read", {"id": sibling}).is_error
    result = run_tool(session, "Read it", "history_read", {"id": entry_id})
    assert json.loads(result.text())["text"] == constraint
    session.new_session()
    assert run_tool(session, "Read it", "history_read", {"id": entry_id}).is_error


def test_multipart_message_text_and_continuation(make_session):
    session = make_session()
    prefix = "a" * 8190
    entry_id = session.store.append_message(AssistantMessage([TextContent(prefix + "nee"), TextContent("dle")]))
    result = run_tool(session, "find the old message", "history_search", {"query": "needle"})
    assert json.loads(result.text())[0]["id"] == entry_id
    first = json.loads(run_tool(session, "read", "history_read", {"id": entry_id}).text())
    rest = json.loads(run_tool(session, "continue", "history_read", {"id": entry_id, "offset": first["next_offset"]}).text())
    assert first["text"] + rest["text"] == prefix + "needle"
    assert rest["next_offset"] is None


def test_tool_receipt_search_after_compaction_and_reopen(make_session):
    from virgo.ai.types import ToolResultMessage
    from virgo.tools.output import save_output

    session = make_session(persist=True)
    record = save_output("full retained log", session.cwd, "test", execution_context=session.main.execution_context)
    store = session.store
    entry = store.append_message(ToolResultMessage("call-a", "bash", [TextContent("check failed at step 7")],
                                                   details={"output_id": str(record), "private": "raw field"}))
    sibling = store.append_message(ToolResultMessage("call-b", "bash", [TextContent("check failed on sibling")]))
    store.leaf = entry
    kept = store.append_message(UserMessage("continue"))
    store.append("compaction", summary="Prior work", mode="summary", kept_ids=[kept])
    path = store.path
    session.new_session()
    session.open_session(path)
    def search(**args):
        result = run_tool(session, "look up a receipt", "history_search", args)
        assert not result.is_error, result.text()
        return json.loads(result.text())

    assert search(query="check failed") == []
    assert search(query="check failed", scope="tool_results", tool_name="edit") == []
    hits = search(query="check failed", scope="tool_results", tool_name="bash")
    assert hits == [{"id": entry, "role": "toolResult", "tool_name": "bash", "tool_call_id": "call-a",
                     "output_id": str(record), "excerpt": "check failed at step 7"}]
    assert search(query="raw field", scope="tool_results") == []
    assert run_tool(session, "other branch", "history_read", {"id": sibling}).is_error
    receipt = run_tool(session, "read receipt", "history_read", {"id": entry, "offset": 6})
    assert json.loads(receipt.text())["text"] == "failed at step 7"
    assert "full retained log" in run_tool(session, "read log", "read_output", {"output_id": hits[0]["output_id"]}).text()


def test_search_actual_shell_receipt_and_follow_output_handle(make_session, python_command):
    from tests.support.shell import selected

    session = make_session(persist=True)
    shell = selected(session)
    cmd = python_command("print('original marker'); print('x' * 6000); print('receipt marker')", shell=shell)
    original = run_tool(session, "run", shell.tool_name, {"command": cmd, "preview_kib": 1})
    assert not original.is_error and original.details["truncated"]
    path = session.store.path
    session.shutdown()
    resumed = make_session(session=path)
    result = run_tool(resumed, "find previous output", "history_search",
                      {"tool_name": shell.tool_name, "query": "receipt marker"})
    hit, = json.loads(result.text())
    assert (hit["tool_call_id"], hit["output_id"]) == (original.tool_call_id, original.details["output_id"])
    log = run_tool(resumed, "read the full output", "read_output", {"output_id": hit["output_id"], "limit": 50})
    assert "original marker" in log.text()


def test_history_search_supports_ignore_case_offset_and_limit(make_session):
    session = make_session()
    store = session.store
    ids = [
        store.append_message(UserMessage(f"Milestone Token #{i}"))
        for i in range(1, 6)
    ]

    # Case-sensitive default misses lowercase query; ignore_case=True finds all.
    miss = json.loads(run_tool(session, "miss", "history_search", {"query": "milestone token"}).text())
    assert miss == []

    all_hits = json.loads(
        run_tool(session, "all", "history_search", {"query": "milestone token", "ignore_case": True, "limit": 10}).text()
    )
    # Reverse chronological order (most recent first), excluding the prompt messages themselves if not matched.
    matched_ids = [h["id"] for h in all_hits if h["id"] in ids]
    assert matched_ids == list(reversed(ids))

    page = json.loads(
        run_tool(
            session,
            "page",
            "history_search",
            {"query": "milestone token", "ignore_case": True, "offset": 1, "limit": 2},
        ).text()
    )
    assert [h["id"] for h in page] == [ids[3], ids[2]]
