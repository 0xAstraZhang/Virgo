"""Exercise foreground questions at the model boundary, including concurrent peers."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from virgo.agent.types import ToolContext
from virgo.ai.providers import faux
from virgo.ai.types import ToolResultMessage

from tests.support.harness import RecordingUI, run_tool, run_turn, tool_reply, tool_results, wait_until
from tests.support.shell import selected


def receipts(context, name):
    return [message for message in context.messages
            if isinstance(message, ToolResultMessage) and message.tool_name == name]


def test_foreground_question_yields_batch_then_parent_joins_original_workers(make_session):
    ui = RecordingUI()
    session = make_session(ui=ui)
    slow_started = threading.Event()
    finish_slow = threading.Event()
    answer_seen = threading.Event()
    question = "Which key breaks ties between rows with the same timestamp?"
    answer = "Use the immutable sequence number."
    parent_calls = []
    jobs = []

    def respond(context):
        if "You are a Virgo sub-agent" in context.system:
            if context.messages[0].text() == "Count the input rows.":
                slow_started.set()
                assert finish_slow.wait(10)
                return faux.reply("Counted 71 rows.")
            previous = receipts(context, "agent_send")
            if not previous:
                assert slow_started.wait(5)
                return tool_reply("agent_send", {"agent_id": "parent", "kind": "question", "message": question})
            if answer in previous[-1].text():
                answer_seen.set()
            return faux.reply("Tie-breaker chosen.")

        parent_calls.append(context)
        if len(parent_calls) == 1:
            return faux.reply(tools=[
                ("agent", {"description": "Choose key", "prompt": "Choose a stable tie-breaker."}),
                ("agent", {"description": "Count rows", "prompt": "Count the input rows."}),
            ])
        if len(parent_calls) == 2:
            launches = receipts(context, "agent")
            assert len(launches) == 2 and len({item.tool_call_id for item in launches}) == 2
            questions = {}
            for item in launches:
                receipt = json.loads(item.text())
                jobs.append(receipt["job_id"])
                for pending in receipt["questions"]:
                    questions[pending["message_id"]] = pending
            (pending,) = questions.values()
            assert pending["message"] == question
            return tool_reply("agent_send", {"agent_id": pending["agent_id"], "kind": "reply",
                                            "reply_to": pending["message_id"], "message": answer})
        if len(parent_calls) == 3:
            return tool_reply("agent_wait", {"job_ids": jobs, "mode": "all"})
        return faux.reply("Merged the two results.")

    faux.handler("test", respond)
    with ThreadPoolExecutor(max_workers=1) as pool:
        prompt = pool.submit(session.prompt, "Choose the ordering and count the rows in parallel.")
        try:
            wait_until(lambda: any(event.type == "tool_execution_start" and event.tool_name == "agent_wait"
                                   for event in ui.events))
            assert answer_seen.wait(5)
            assert len(jobs) == len(set(jobs)) == 2
            assert len(parent_calls) == 3
            assert not prompt.done()
        finally:
            finish_slow.set()
            if not answer_seen.is_set():
                session.abort()
        prompt.result(timeout=5)
    waits = [result for result in tool_results(session) if result.tool_name == "agent_wait"]
    assert len(waits) == 1
    assert not waits[0].is_error
    assert json.loads(waits[0].text())["wait_ended"] == "completed"
    assert "Counted 71 rows." in waits[0].text() and "Tie-breaker chosen." in waits[0].text()
    assert session.main.agent.last_text == "Merged the two results."


def test_cancelled_question_rejects_late_reply_and_child_history_remains_reusable(make_session):
    session = make_session()
    pending = {}
    stale = "Use the obsolete format."
    child_contexts = []

    def respond(context):
        if "You are a Virgo sub-agent" in context.system:
            child_contexts.append([message.text() for message in context.messages])
            if receipts(context, "agent_send"):
                return faux.reply("The child could not ask its parent.")
            return tool_reply("agent_send", {"agent_id": "parent", "kind": "question",
                                             "message": "Which output format is required?"})
        launches = receipts(context, "agent")
        if not pending and launches:
            pending.update(json.loads(launches[-1].text())["questions"][0])
            return tool_reply("job_kill", {"id": pending["job_id"]})
        return faux.reply("Stopped the formatting task.")

    faux.handler("test", respond)
    faux.push("test", tool_reply("agent", {"description": "Format", "prompt": "Format the output."}))
    session.prompt("Delegate formatting.")
    assert session.wait_idle(timeout=5)
    assert pending and len(child_contexts) == 1
    run_turn(session, "Send the late answer.", ("agent_send", {
        "agent_id": pending["agent_id"], "kind": "reply", "reply_to": pending["message_id"], "message": stale,
    }), "Recorded the failed delivery.")
    rejected = tool_results(session)[-1]
    assert rejected.is_error and pending["message_id"] in rejected.text()

    def inspect_reused(context):
        child_contexts.append([message.text() for message in context.messages])
        return faux.reply("Reused the existing conversation.")

    run_turn(session, "Ask for a new task.", ("agent", {
        "agent_id": pending["agent_id"], "description": "Summarize", "prompt": "Summarize the earlier task.",
    }), inspect_reused, "Done.")
    assert len(child_contexts) == 2
    assert "Format the output." in child_contexts[-1] and "Summarize the earlier task." in child_contexts[-1]
    assert all(stale not in text for text in child_contexts[-1])


def test_concurrent_foreground_questions_route_each_answer_to_its_sender(make_session):
    session = make_session()
    both_started = threading.Barrier(2)
    answers = {"Choose currency.": "JPY", "Choose timezone.": "UTC"}
    received = {}
    answered = set()
    jobs = []

    def respond(context):
        if "You are a Virgo sub-agent" in context.system:
            question = context.messages[0].text()
            previous = receipts(context, "agent_send")
            if previous:
                received[question] = previous[-1].text()
                return faux.reply(f"Resolved {question}")
            both_started.wait(timeout=5)
            return tool_reply("agent_send", {"agent_id": "parent", "kind": "question", "message": question})

        if not receipts(context, "agent"):
            return faux.reply(tools=[("agent", {"description": question, "prompt": question}) for question in answers])

        replies = []
        for result in receipts(context, "agent") + receipts(context, "agent_wait"):
            body = json.loads(result.text())
            if result.tool_name == "agent" and body["job_id"] not in jobs:
                jobs.append(body["job_id"])
            for question in body.get("questions", []):
                message_id = question["message_id"]
                if message_id not in answered:
                    replied = {"agent_id": question["agent_id"], "kind": "reply", "reply_to": message_id,
                               "message": answers[question["message"]]}
                    replies.append(("agent_send", replied))
                    answered.add(message_id)
        if replies:
            return faux.reply(tools=replies)
        if any(json.loads(item.text())["wait_ended"] == "completed"
               for item in receipts(context, "agent_wait")):
            return faux.reply("Both decisions delivered.")
        return tool_reply("agent_wait", {"job_ids": jobs, "mode": "all"})

    faux.handler("test", respond)
    session.prompt("Collect both decisions.")
    assert len(answered) == 2 and len(jobs) == 2
    assert answers.keys() == received.keys()
    for question, mine in answers.items():
        assert mine in received[question]
        assert all(other not in received[question] for other in answers.values() if other != mine)
    assert session.main.agent.last_text == "Both decisions delivered."


def test_parent_can_wait_on_dependency_before_answering_other_child(make_session):
    session = make_session()
    context = ToolContext("delegate", session.cwd, threading.Event(), origin=session.main.origin)
    agent = session.tool("agent")
    wait = session.tool("agent_wait")

    def respond(ctx):
        if ctx.messages[0].text() == "Read the declared timezone.":
            return faux.reply("Use UTC.")
        if not receipts(ctx, "agent_send"):
            return tool_reply("agent_send", {"agent_id": "parent", "kind": "question", "message": "Which timezone?"})
        return faux.reply("Report prepared.")

    faux.handler("test", respond)
    requester = agent.execute({"prompt": "Prepare the report.", "background": True}, context).details["job_id"]
    try:
        (question,) = json.loads(wait.execute({"job_ids": [requester]}, context).as_text())["questions"]
        lookup = agent.execute({"prompt": "Read the declared timezone.", "background": True}, context).details["job_id"]
        receipt = json.loads(wait.execute({"job_ids": [lookup]}, context).as_text())
        assert receipt["wait_ended"] == "completed"
        assert len(receipt["jobs"]) == 1
        assert "Use UTC." in receipt["jobs"][0]["result"]
        reply = session.tool("agent_send").execute({
            "agent_id": question["agent_id"], "kind": "reply", "reply_to": question["message_id"], "message": "UTC",
        }, context)
        assert not reply.is_error
        assert json.loads(wait.execute({"job_ids": [requester]}, context).as_text())["wait_ended"] == "completed"
    finally:
        session.abort()


def test_timed_job_output_returns_live_child_question(make_session):
    session = make_session()
    context = ToolContext("launch", session.cwd, threading.Event(), origin=session.main.origin)
    faux.push("test", tool_reply("agent_send", {"agent_id": "parent", "kind": "question", "message": "Which region?"}))
    receipt = session.tool("agent").execute({"prompt": "Choose region.", "background": True}, context)
    job_id = receipt.details["job_id"]
    try:
        result = session.tool("job_output").execute({"id": job_id, "wait": 5}, context)
        assert '"needs_reply"' in result.as_text()
        assert result.details["pending"] == [{"job_id": job_id, "status": "running"}]
        assert "Tool results returned" in result.as_text()
        (question,) = json.loads(result.content[-1].text)["questions"]
        assert question["job_id"] == job_id and question["message"] == "Which region?"
        assert not session.services["jobs"].get(job_id).done.is_set()
    finally:
        session.abort()


@pytest.mark.parametrize("timed_tool", ["job_output", "job_input"])
def test_foreground_question_interrupts_parallel_process_wait(make_session, python_command, timed_tool):
    session = make_session()
    shell = selected(session)
    command = python_command("import sys; sys.stdin.read()", shell=shell)
    run_turn(session, "Start reader.", (shell.tool_name, {"command": command, "background": True,
                                                         "interactive": True}), "Reader running.")
    job_id = tool_results(session)[-1].details["job_id"]
    args = {"id": job_id, "wait": 5} if timed_tool == "job_output" else {"id": job_id, "chars": "x", "yield_time": 5}
    faux.push("test", faux.reply(tools=[("agent", {"description": "Select", "prompt": "Select index."}),
                                       (timed_tool, args)]))

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            return tool_reply("agent_send", {"agent_id": "parent", "kind": "question", "message": "Which index?"})
        return faux.reply("Question received.")

    faux.handler("test", respond)
    try:
        session.prompt("Delegate and inspect the reader.")
        result = next(r for r in tool_results(session) if r.tool_name == timed_tool)
        assert "needs_reply" in result.text() and "Which index?" in result.text()
        if timed_tool == "job_input":
            assert "Sent 1 bytes" in result.text()
        assert not session.services["jobs"].get(job_id).done.is_set()
    finally:
        session.abort()


@pytest.mark.parametrize("question_before_write", [True, False], ids=["already-announced", "after-write"])
def test_background_question_interrupts_same_batch_job_input(make_session, python_command, question_before_write):
    session = make_session()
    shell = selected(session)
    received = session.cwd / "received"
    command = python_command(
        "from pathlib import Path\nimport sys\np = Path('received')\n"
        "p.write_bytes(sys.stdin.buffer.read(3))\n"
        "with p.open('ab') as f: f.write(sys.stdin.buffer.read())", shell=shell,
    )
    launch = run_tool(session, "Start reader.", shell.tool_name, {
        "command": command, "background": True, "interactive": True,
    })
    job_id = launch.details["job_id"]
    announced_before_write = threading.Event()
    if question_before_write:
        def await_question(event, runtime):
            if runtime is session.main and event.type == "tool_execution_end" and event.tool_name == "agent":
                wait_until(lambda: session.services["agent_messages"].questions(runtime.origin.root, announced_only=True))
                announced_before_write.set()

        session.bus.on("agent_event", await_question)

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            if receipts(ctx, "agent_send"):
                return faux.reply("Region resolved.")
            if not question_before_write:
                wait_until(received.exists)
            return tool_reply("agent_send", {"agent_id": "parent", "kind": "question", "message": "Which region?"})
        return faux.reply("Checking the reader.")

    faux.handler("test", respond)
    run_turn(session, "Delegate and send input.", faux.reply(tools=[
        ("agent", {"description": "Region", "prompt": "Choose region.", "background": True}),
        ("job_input", {"id": job_id, "chars": "界", "yield_time": 5}),
    ]))
    assert announced_before_write.is_set() == question_before_write
    child, sent = tool_results(session)[-2:]
    assert sent.details.get("wait_ended") == "needs_reply", sent.text()
    assert sent.details["duration"] < 4 and "Sent 3 bytes." in sent.text()
    question, = sent.details["questions"]
    assert question["job_id"] == child.details["job_id"] and question["message"] == "Which region?"
    assert question["message_id"] in sent.text()
    # A later batch can finish the lookup the child is asking about.
    eof = run_tool(session, "Finish the reader.", "job_input", {"id": job_id, "close_stdin": True, "yield_time": 5})
    assert not eof.is_error, eof.text()
    assert eof.details["exit_code"] == 0 and received.read_bytes() == "界".encode()
    assert "questions" not in eof.details
    run_turn(session, "Answer the question.", ("agent_send", {
        "agent_id": question["agent_id"], "reply_to": question["message_id"], "message": "Taipei",
    }))
    reply = tool_results(session)[-1]
    assert not reply.is_error and reply.details["status"] == "answered"
    assert session.wait_idle(5)
    notes = [m.text() for m in session.main.messages if getattr(m, "kind", None) == "notification"]
    for completed_id in (job_id, child.details["job_id"]):
        assert sum(completed_id in n and 'source="jobs"' in n for n in notes) == 1
    assert sum(question["message_id"] in n for n in notes) <= 1
