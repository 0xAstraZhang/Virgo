"""Conversation-owned messages through the assembled sub-agent tools."""

import json
import threading

import pytest

from virgo.agent.types import AgentTool, ToolResult
from virgo.ai.providers import faux

from tests.support.harness import tool_reply, tool_results


def test_read_only_child_progress_reaches_parent_once_without_starting_a_turn(make_session):
    session = make_session()
    progress_sent = threading.Event()
    release = threading.Event()
    child_receipts = []
    parent_requests = []

    def hold(_args, _ctx):
        progress_sent.set()
        release.wait(4)
        return ToolResult.text("released")

    session.register_tool(AgentTool("hold", "Hold the fixture at its tool boundary",
                                    {"type": "object"}, hold, side_effect="read",
                                    execution_scope="broker"), roles=("subagent",))

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            if len(ctx.messages) == 1:
                return tool_reply("agent_send", {"agent_id": "parent", "message": "progress-marker"})
            if ctx.messages[-1].tool_name == "agent_send":
                child_receipts.append(ctx.messages[-1])
                return tool_reply("hold", {})
            return faux.reply("child result")
        parent_requests.append(ctx.messages.copy())
        return faux.reply("parent done")

    faux.handler("test", respond)
    faux.push("test", tool_reply("agent", {"description": "inspect", "prompt": "inspect",
                                          "read_only": True, "background": True}))
    try:
        session.prompt("delegate")
        assert progress_sent.wait(3)
        assert not child_receipts[0].is_error
        assert "queued" in child_receipts[0].text().lower()
        assert not session.has_runnable_wakeups()
        session.prompt("status")
        messages = [m.text() for m in parent_requests[-1] if getattr(m, "kind", "") == "agent_message"]
        assert len(messages) == 1 and "progress-marker" in messages[0]
    finally:
        release.set()
        session.wait_idle(timeout=5)
    all_messages = [m for m in session.main.messages if getattr(m, "kind", "") == "agent_message"]
    assert len(all_messages) == 1


def test_reply_cannot_be_routed_to_an_expired_or_foreign_question(make_session):
    session = make_session(("agent_send", {"agent_id": "subagent-1", "message": "answer",
                                          "reply_to": "msg_stale"}), "done", first_prompt="reply")
    receipt = tool_results(session)[0]
    assert receipt.is_error
    assert json.loads(receipt.text())["status"] == "not_delivered"
    assert "question" in receipt.text().lower()


@pytest.mark.parametrize("kind", ["inform", "question", "reply"])
def test_mismatched_reply_parameters_identify_the_correction(make_session, kind):
    args = {"kind": kind, "agent_id": "subagent-1", "message": "Review complete."}
    if kind != "reply":
        args["reply_to"] = "msg_fixture"
    session = make_session(("agent_send", args), "done", first_prompt="Send the update")
    receipt, = tool_results(session)
    data = json.loads(receipt.text())
    assert receipt.is_error and data["status"] == "not_delivered"
    if kind == "reply":
        assert "requires reply_to" in data["reason"]
    else:
        assert kind in data["reason"] and "omit" in data["reason"].lower() and "reply_to" in data["reason"]


def test_child_update_queued_while_parent_idle_survives_reopen(make_session):
    session = make_session(persist=True)
    path = session.store.path
    idle_parent = threading.Event()
    updated = threading.Event()

    def child(ctx):
        if "You are a Virgo sub-agent" not in ctx.system:
            return faux.reply("parent doing other work")
        if len(ctx.messages) == 1:
            assert idle_parent.wait(4)
            return tool_reply("agent_send", {"agent_id": "parent", "message": "retained progress"})
        updated.set()
        return faux.reply("finished")

    faux.handler("test", child)
    faux.push("test", tool_reply("agent", {"description": "work", "prompt": "work", "background": True}))
    try:
        session.prompt("delegate")
        idle_parent.set()
        assert updated.wait(3)
    finally:
        idle_parent.set()
        session.shutdown()

    resumed = make_session(session=path)
    received = []

    def parent(ctx):
        received.extend(json.loads(m.text()) for m in ctx.messages if getattr(m, "kind", "") == "agent_message")
        return faux.reply("observed")

    faux.handler("test", parent)
    resumed.prompt("continue the retained session")
    assert [item["message"] for item in received] == ["retained progress"]
    resumed.shutdown()
    reopened = make_session(session=path)
    faux.handler("test", parent)
    reopened.prompt("continue again")
    messages = [m for m in reopened.main.messages if getattr(m, "kind", "") == "agent_message"]
    assert len(messages) == 1


def test_child_can_reply_to_a_parent_question_in_same_run(make_session):
    session = make_session()
    child_running, answer_now = threading.Event(), threading.Event()
    answer_receipts = []

    def hold(_args, _ctx):
        child_running.set()
        answer_now.wait(4)
        return ToolResult.text("released")

    session.register_tool(AgentTool("hold", "Hold until the parent asks a question",
                                    {"type": "object"}, hold, side_effect="read",
                                    execution_scope="broker"), roles=("subagent",))

    def child(ctx):
        if "You are a Virgo sub-agent" not in ctx.system:
            return faux.reply("parent done")
        if len(ctx.messages) == 1:
            return tool_reply("hold", {})
        if getattr(ctx.messages[-1], "kind", None) == "agent_send":
            question = json.loads(ctx.messages[-1].text())
            return tool_reply("agent_send", {"agent_id": "parent", "reply_to": question["message_id"],
                                             "message": "work is on schedule"})
        answer_receipts.append(json.loads(ctx.messages[-1].text()))
        return faux.reply("child done")

    faux.handler("test", child)
    faux.push("test", tool_reply("agent", {"description": "work", "prompt": "work", "background": True}))
    try:
        session.prompt("delegate")
        assert child_running.wait(3)
        faux.push("test", tool_reply("agent_send", {"agent_id": "subagent-1", "kind": "question",
                                                   "message": "How is it going?"}))
        session.prompt("ask the current child")
        question = json.loads(tool_results(session)[-1].text())
        assert question["status"] == "queued"
    finally:
        answer_now.set()
        session.wait_idle(timeout=5)
    reply = next(json.loads(m.text()) for m in session.main.messages if getattr(m, "kind", "") == "agent_message")
    assert reply["message"] == "work is on schedule"
    assert reply["reply_to"] == answer_receipts[0]["reply_to"] == question["message_id"]


def test_passive_message_follows_originating_branch(make_session):
    from virgo.agent.types import ToolContext
    from virgo.ai.types import UserMessage

    from tests.support.execution import child_runtime

    session = make_session()
    base = session.store.append_message(UserMessage("Fork here"))
    session.store.append_message(UserMessage("Original branch"))
    with child_runtime(session, "worker", parent=session.main) as child:
        session.store.leaf = base
        session.store.append_message(UserMessage("Other branch"))
        tool = session.tool("agent_send", role="subagent")
        ctx = ToolContext("update", child.cwd, child.agent.signal, child.name, origin=child.origin)
        sent = tool.execute({"agent_id": "parent", "message": "for the original branch only"}, ctx)
        assert not sent.is_error
        original_branch = child.origin.root.anchor
    faux.handler("test", lambda _ctx: faux.reply("done"))
    session.prompt("Read the other branch")
    assert not any(getattr(m, "kind", "") == "agent_message" for m in session.main.messages)
    session.store.leaf = original_branch
    session.prompt("Back in the original branch")
    updates = [m.text() for m in session.main.messages if getattr(m, "kind", "") == "agent_message"]
    assert len(updates) == 1 and "for the original branch only" in updates[0]


def test_legacy_records_do_not_hide_queued_child_messages(make_session):
    from virgo.ai.types import UserMessage

    session = make_session(persist=True)
    path = session.store.path
    session.store.append_message(UserMessage("plain legacy message", kind="agent_message"))
    session.store.append("custom", kind="agent_inbox", data={"old_format": True})
    session.store.append("custom", kind="agent_inbox",
                         data={"agent_id": "subagent-1", "message_id": "msg_fixture", "message": "recover me"})
    session.shutdown()
    resumed = make_session(session=path)
    faux.handler("test", lambda _ctx: faux.reply("done"))
    resumed.prompt("resume")
    assert any("recover me" in m.text() for m in resumed.main.messages if getattr(m, "kind", "") == "agent_message")


@pytest.mark.parametrize("setup_fails", [False, True])
def test_parent_can_message_a_child_as_soon_as_its_job_is_returned(make_session, monkeypatch, setup_fails):
    session = make_session()
    creating, release = threading.Event(), threading.Event()
    api = session.services["subagents"].api
    create_runtime = api.create_runtime

    def delayed_setup(*args, **kwargs):
        creating.set()
        assert release.wait(5)
        if setup_fails:
            raise RuntimeError("fixture setup failure")
        return create_runtime(*args, **kwargs)

    monkeypatch.setattr(api, "create_runtime", delayed_setup)
    child_requests = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            child_requests.append([m.text() for m in ctx.messages if getattr(m, "kind", None) == "agent_send"])
            if len(child_requests) == 1:
                question = json.loads(child_requests[-1][-1])
                return tool_reply("agent_send", {"agent_id": "parent", "reply_to": question["message_id"],
                                                "message": "I have the new instruction."})
            return faux.reply("Child finished.")
        return faux.reply("Acknowledged.")

    faux.handler("test", respond)
    faux.push("test", tool_reply("agent", {"description": "inspect", "prompt": "Inspect.", "background": True}))
    try:
        session.prompt("Delegate.")
        assert creating.wait(5)
        started, = tool_results(session)
        child_id, job_id = started.details["agent_id"], started.details["job_id"]
        faux.push("test", tool_reply("agent_send", {"agent_id": child_id, "message": "Early instruction."}))
        session.prompt("Redirect the starting child.")
        sent = tool_results(session)[-1]
        assert not sent.is_error and child_id in sent.text() and job_id in sent.text()
        faux.push("test", tool_reply("agent_send", {"agent_id": child_id, "kind": "question",
                                                  "message": "Did the instruction arrive?"}))
        session.prompt("Ask the starting child.")
        asked = json.loads(tool_results(session)[-1].text())
        assert asked["status"] == "queued" and asked["job_id"] == job_id
    finally:
        release.set()
        assert session.wait_idle(timeout=5)

    job = session.services["jobs"].get(job_id)
    if setup_fails:
        assert not child_requests and job.status == "failed"
        assert "0 delivered to conversation, 2 expired" in job.result
        monkeypatch.setattr(api, "create_runtime", create_runtime)
        faux.push("test", tool_reply("agent", {"agent_id": child_id, "description": "retry", "prompt": "Retry."}),
                  faux.reply("Fresh work."), faux.reply("Acknowledged."))
        session.prompt("Continue that conversation.")
        assert not tool_results(session)[-1].is_error
        handle = session.subagent_store_for().get(child_id)
        assert not any(getattr(m, "kind", None) == "agent_send" for m in handle.store.build_context()[0])
    else:
        assert job.status == "completed" and "2 delivered to conversation, 0 expired" in job.result
        assert len(child_requests) == 2
        assert child_requests[0][0] == "Early instruction."
        assert json.loads(child_requests[0][1])["message_id"] == asked["message_id"]
        assert child_requests[0] == child_requests[1]
    faux.push("test", tool_reply("agent_send", {"agent_id": child_id, "message": "Late instruction."}))
    session.prompt("Send to the finished child.")
    assert tool_results(session)[-1].is_error
    session.shutdown()
