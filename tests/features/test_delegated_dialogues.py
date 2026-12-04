"""Foreground delegates share a parent turn and return independent answers."""

import threading

from virgo.ai.providers import faux

from tests.support.harness import tool_results


def test_foreground_children_run_concurrently_and_return_to_the_same_turn(make_session):
    session = make_session()
    both_started = threading.Barrier(2)
    prompts = ["Count the rows.", "Check the dates."]

    def respond(context):
        if "You are a Virgo sub-agent" in context.system:
            both_started.wait(timeout=5)
            return faux.reply("Finished: " + context.messages[0].text())
        return faux.reply("Merged both results.")

    faux.push("test", faux.reply(tools=[("agent", {"description": task, "prompt": task}) for task in prompts]))
    faux.handler("test", respond)
    session.prompt("Delegate both checks.")
    first, second = tool_results(session)
    for result, prompt in zip((first, second), prompts, strict=True):
        assert not result.is_error, result.text()
        assert result.text() == f"Finished: {prompt}\n[agent_id: {result.details['agent_id']}]"
    assert first.details["agent_id"] != second.details["agent_id"]
    assert not session.services["jobs"].snapshot() and not session.wakeups
    assert session.main.agent.last_text == "Merged both results."


def test_background_child_can_be_listed_waited_and_resumed(make_session):
    import json

    from tests.support.harness import run_tool, run_turn

    session = make_session()
    started, finish = threading.Event(), threading.Event()

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            started.set()
            assert finish.wait(5)
            return faux.reply("Child finding.")
        return faux.reply("Acknowledged.")

    faux.handler("test", respond)
    args = {"description": "Review", "prompt": "Inspect the dates.", "background": True, "read_only": True}
    run_turn(session, "Delegate", ("agent", args))
    launch = tool_results(session)[-1]
    job_id, agent_id = launch.details["job_id"], launch.details["agent_id"]
    try:
        assert started.wait(5)
        assert json.loads(launch.text()) == {"agent_id": agent_id, "job_id": job_id, "status": "running",
                                             "resumed": False, "read_only": True, "description": "Review"}
        row, = json.loads(run_tool(session, "Inspect jobs", "job_list", {}).text())
        assert (row["job_id"], row["agent_id"], row["status"]) == (job_id, agent_id, "running")
        pending = run_tool(session, "Check status", "job_output", {"id": [job_id]})
        assert json.loads(pending.text()) == {"pending": [{"job_id": job_id, "agent_id": agent_id, "status": "running"}],
                                             "completed": [], "wait_ended": "snapshot"}
    finally:
        finish.set()
    output = run_tool(session, "Collect result", "job_output", {"id": job_id, "wait": 5})
    assert output.details["wait_ended"] == "completed" and "Child finding." in output.text()
    assert session.wait_idle(timeout=5)
    notes = [msg.text() for msg in session.main.messages if getattr(msg, "kind", None) == "notification"]
    assert len(notes) == 1 and "Child finding." in notes[0]
    run_turn(session, "Follow up", ("agent", {"description": "Follow up", "prompt": "Summarize.", "agent_id": agent_id}),
             "Summary.", "Done.")
    follow_up = tool_results(session)[-1]
    assert follow_up.details["resumed"] and follow_up.details["read_only"]
    assert follow_up.text().endswith(f"[agent_id: {agent_id}]")


def test_direct_foreground_cancellation_reaches_the_running_child(make_session):
    from concurrent.futures import ThreadPoolExecutor

    from virgo.agent.types import ToolContext

    session = make_session()
    started, release = threading.Event(), threading.Event()
    context = ToolContext("call", session.cwd, threading.Event(), origin=session.main.origin)

    def respond(_ctx):
        started.set()
        assert release.wait(5)
        return faux.reply("released")

    faux.handler("test", respond)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(session.tool("agent").execute, {"description": "work", "prompt": "work"}, context)
        try:
            assert started.wait(5)
            context.signal.set()
        finally:
            release.set()
        result = future.result(5)
    assert result.is_error and result.details["cancelled"]
    assert session.subagent_store_for().summary(result.details["agent_id"])["status"] == "aborted"
    assert not session.services["jobs"].snapshot()
