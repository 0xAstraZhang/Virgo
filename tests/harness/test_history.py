import json

import pytest

from virgo.ai.types import AssistantMessage, TextContent, ToolCall, UserMessage

from tests.support.harness import run_tool


@pytest.mark.parametrize("filler", ["📚", "\u2028"])
def test_history_search_pages_contain_complete_json_and_all_ids(make_session, filler):
    session = make_session()
    ids = [session.store.append_message(UserMessage(f"ledger {i} " + filler * 320)) for i in range(50)]
    args = {"query": "ledger", "limit": 50}
    seen = []
    while len(seen) < len(ids):
        page = json.loads(run_tool(session, "retrieve entries", "history_search", args).text())
        assert page
        seen.extend(hit["id"] for hit in page["matches"])
        if "next_before_id" not in page:
            break
        args["before_id"] = page["next_before_id"]
    assert seen == ids[::-1]


def test_history_casefold_excerpt_and_read_offset_locate_the_original_text(make_session):
    session = make_session()
    raw = "ß" * 9000 + "Straße" + "." * 800
    entry = session.store.append_message(UserMessage(raw))
    hit, = json.loads(run_tool(session, "find marker", "history_search",
                               {"query": "STRASSE", "ignore_case": True}).text())["matches"]
    assert hit["id"] == entry and "Straße" in hit["excerpt"]
    page = json.loads(run_tool(session, "inspect", "history_read", {"id": entry, "offset": hit["read_offset"]}).text())
    assert page["text"].startswith(hit["excerpt"])


@pytest.mark.parametrize("filters, excluded", [({}, "history_read"), ({"tool_name": "read"}, "glob")])
def test_filtered_call_hits_locate_the_original_call(make_session, filters, excluded):
    session = make_session()
    target = "Straße"
    entry = session.store.append_message(AssistantMessage([
        ToolCall("preceding", excluded, {"id": target + "界" * 8400}),
        ToolCall("first", "read", {"path": target}),
        ToolCall("intervening", excluded, {"id": target}),
        ToolCall("second", "read", {"path": target}),
    ]))
    args = {"query": "STRASSE", "ignore_case": True, "scope": "tool_calls", "limit": 1, **filters}
    for call_id in ("first", "second"):
        found = json.loads(run_tool(session, "Search recorded calls", "history_search", args).text())
        hit, = found["matches"]
        assert hit["id"] == entry and call_id in hit["excerpt"] and excluded not in hit["excerpt"]
        read = {"id": entry, "scope": hit["scope"]}
        page = json.loads(run_tool(session, "Read the match", "history_read",
                                   {**read, "offset": hit["match_offset"]}).text())
        assert page["text"].startswith(target)
        excerpt = json.loads(run_tool(session, "Read the excerpt", "history_read",
                                      {**read, "offset": hit["read_offset"]}).text())
        assert excerpt["text"].startswith(hit["excerpt"])
        if call_id == "first":
            args.update(before_id=found["next_before_id"], match_index=found["next_match_index"])
    assert "next_before_id" not in found


def test_history_pages_transmit_escaped_unicode_from_recorded_json(make_session):
    session = make_session()
    raw = json.loads(r'"legacy marker \ud800"')
    entry = session.store.append_message(UserMessage(raw))
    for name, args, field in (("history_search", {"query": "legacy marker"}, "excerpt"),
                              ("history_read", {"id": entry}, "text")):
        result = run_tool(session, "inspect", name, args)
        assert not result.is_error
        page = json.loads(result.text().encode("utf-8"))
        assert (page["matches"][0] if "matches" in page else page)[field] == raw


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
    assert json.loads(result.text())["matches"] == [{"id": entry_id, "role": "user", "match_offset": constraint.index("wire format"), "excerpt": constraint}]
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
    assert json.loads(result.text())["matches"][0]["id"] == entry_id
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
        return json.loads(result.text())["matches"]

    assert search(query="check failed") == []
    assert search(query="check failed", scope="tool_results", tool_name="edit") == []
    hits = search(query="check failed", scope="tool_results", tool_name="bash")
    assert hits == [{"id": entry, "role": "toolResult", "tool_name": "bash", "tool_call_id": "call-a",
                     "is_error": False, "output_id": str(record), "match_offset": 0, "excerpt": "check failed at step 7"}]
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
    hit, = json.loads(result.text())["matches"]
    assert (hit["tool_call_id"], hit["output_id"]) == (original.tool_call_id, original.details["output_id"])
    log = run_tool(resumed, "read the full output", "read_output", {"output_id": hit["output_id"], "byte_limit": 50})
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
    assert miss["matches"] == []

    all_hits = json.loads(
        run_tool(session, "all", "history_search", {"query": "milestone token", "ignore_case": True, "limit": 10}).text()
    )
    # Reverse chronological order (most recent first), excluding the prompt messages themselves if not matched.
    matched_ids = [h["id"] for h in all_hits["matches"] if h["id"] in ids]
    assert matched_ids == list(reversed(ids))

    page = json.loads(
        run_tool(
            session,
            "page",
            "history_search",
            {"query": "milestone token", "ignore_case": True, "offset": 1, "limit": 2},
        ).text()
    )
    assert [h["id"] for h in page["matches"]] == [ids[3], ids[2]]


def test_historical_receipts_preserve_outcome_on_search_and_read(make_session):
    from virgo.agent import AgentTool, ToolResult

    session = make_session()
    outcomes = iter([False, True])
    session.register_tool(AgentTool("probe", "Return a receipt", {"type": "object"},
                                   lambda *_: ToolResult.text("identical", is_error=next(outcomes))))
    for _ in range(2):
        run_tool(session, "execute", "probe", {})
    hits = json.loads(run_tool(session, "search", "history_search", {"tool_name": "probe", "query": "identical"}).text())
    assert [hit["is_error"] for hit in hits["matches"]] == [True, False]
    for hit in hits["matches"]:
        item = json.loads(run_tool(session, "read", "history_read", {"id": hit["id"]}).text())
        assert item["is_error"] is hit["is_error"] and item["text"] == "identical"


def test_history_pages_are_stable_as_new_matching_receipts_arrive(make_session):
    session = make_session()
    for n in range(3):
        run_tool(session, "write", "write", {"path": f"historic-{n}", "content": "a"})
    args = {"query": "historic-", "scope": "tool_results", "limit": 1}
    for n in (2, 1, 0):
        hits = json.loads(run_tool(session, "search", "history_search", args).text())
        assert len(hits["matches"]) == 1 and f"historic-{n}" in hits["matches"][0]["excerpt"]
        if n:
            run_tool(session, "write", "write", {"path": "historic-new", "content": "a"})
            args["before_id"] = hits["next_before_id"]
        else:
            assert "next_before_id" not in hits
    bad = run_tool(session, "search", "history_search", {**args, "before_id": "unknown"})
    assert bad.is_error

def test_receipt_history_offsets_do_not_count_lookup_echoes(make_session):
    session = make_session()
    for n in range(3):
        run_tool(session, "write", "write", {"path": f"needle-{n}", "content": "a"})
    for offset in range(3):
        args = {"query": "needle-", "scope": "tool_results", "limit": 1, "offset": offset}
        hit, = json.loads(run_tool(session, "search", "history_search", args).text())["matches"]
        assert f"needle-{2 - offset}" in hit["excerpt"]
    lookups = run_tool(session, "search", "history_search", {"query": "needle-", "tool_name": "history_search"})
    assert json.loads(lookups.text())["matches"][0]["tool_name"] == "history_search"


def test_historical_receipt_with_unrecorded_outcome(make_session):
    session = make_session()
    entry = session.store.append("message", message={
        "role": "toolResult", "content": [{"type": "text", "text": "legacy receipt"}],
        "tool_name": "operation", "tool_call_id": "legacy",
    })
    result = run_tool(session, "read", "history_read", {"id": entry["id"]})
    assert json.loads(result.text())["is_error"] is None


def test_history_search_continues_inside_same_message(make_session):
    session = make_session()
    raw = ("marker" + "x" * 400) * 5
    entry = session.store.append_message(UserMessage(raw))
    args = {"query": "marker", "limit": 2}
    offsets = []
    while True:
        page = json.loads(run_tool(session, "inspect", "history_search", args).text())
        offsets.extend(hit["match_offset"] for hit in page["matches"] if hit["id"] == entry)
        if "next_before_id" not in page:
            break
        args.update(before_id=page["next_before_id"], match_index=page["next_match_index"])
    assert offsets == [i * 406 for i in range(5)]
    assert run_tool(session, "outside", "history_read", {"id": entry, "offset": len(raw) + 1}).is_error
