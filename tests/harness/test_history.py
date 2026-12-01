import json

from virgo.ai.types import UserMessage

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
