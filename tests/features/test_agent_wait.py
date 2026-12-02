"""A parent can wait for selected child conversations without extra model calls."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from virgo.ai.providers import faux

from tests.support.harness import run_tool, run_turn, tool_results, wait_until


@pytest.mark.parametrize("mode", ["any", "all"])
def test_agent_wait_returns_real_child_states_and_outputs(make_session, mode):
    session = make_session()
    release = {name: threading.Event() for name in ("first", "second")}
    waiting = threading.Event()
    main_calls = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            name = ctx.messages[0].text()
            assert release[name].wait(5)
            return faux.reply(name + " answer")
        main_calls.append(ctx)
        if ctx.messages[-1].role == "user" and ctx.messages[-1].text() in release:
            name = ctx.messages[-1].text()
            return faux.reply(tools=[("agent", {"prompt": name, "description": name, "background": True})])
        if ctx.messages[-1].role == "user" and ctx.messages[-1].text() == "wait":
            return faux.reply(tools=[("agent_wait", {"job_ids": ids, "mode": mode})])
        return faux.reply("done")

    def observe(event, runtime):
        if runtime.role == "main" and event.type == "tool_execution_start" and event.tool_name == "agent_wait":
            waiting.set()

    session.bus.on("agent_event", observe)
    faux.handler("test", respond)
    assert session.tool("agent_wait") is not None
    assert session.tool("agent_wait", role="subagent") is None
    with ThreadPoolExecutor() as pool:
        try:
            for name in release:
                session.prompt(name)
            ids = [result.details["job_id"] for result in tool_results(session)]
            before = len(main_calls)
            future = pool.submit(session.prompt, "wait")
            assert waiting.wait(5)
            # Preflight emits tool_execution_start before the waiter has acquired delivery.
            wait_until(lambda: session.services["jobs"].get(ids[1]).agent_waiters > 0)
            release["second"].set()
            if mode == "all":
                assert session.services["jobs"].get(ids[1]).done.wait(5)
                assert not future.done()
                assert len(main_calls) == before + 1
                release["first"].set()
            future.result(5)
            receipt = json.loads(tool_results(session)[-1].text())
            assert receipt["wait_ended"] == "completed"
            first, second = receipt["jobs"]
            assert first["job_id"] == ids[0]
            assert first["status"] == ("completed" if mode == "all" else "running")
            assert second["job_id"] == ids[1] and second["status"] == "completed"
            assert "second answer" in second["result"]
            assert len(main_calls) == before + 2
            assert not any(getattr(msg, "kind", None) == "notification" for msg in session.main.messages)
        finally:
            for event in release.values():
                event.set()
    assert session.wait_idle(5)


def test_agent_wait_rejects_another_conversations_job(make_session):
    session = make_session()
    faux.handler("test", lambda ctx: faux.reply("done"))
    run_turn(session, "start", ("agent", {"prompt": "work", "description": "work", "background": True}))
    job_id = tool_results(session)[0].details["job_id"]
    assert session.wait_idle(5)
    session.new_session()
    result = run_tool(session, "wait", "agent_wait", {"job_ids": [job_id]})
    assert result.is_error and "this conversation" in result.text()


def test_foreground_agent_returns_one_answer_without_extra_notification(make_session):
    session = make_session(("agent", {"prompt": "work", "description": "work"}), "answer", "done",
                           first_prompt="delegate")
    result, = tool_results(session)
    assert result.details["job_id"]
    assert result.details["job_id"] in result.text()
    assert not any(getattr(message, "kind", None) == "notification" for message in session.main.messages)
    assert session.wait_idle(timeout=1)
    assert not session.run_pending()


def test_user_input_releases_foreground_wait_without_stopping_child(make_session):
    session = make_session()
    started, release = threading.Event(), threading.Event()

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            started.set()
            assert release.wait(5)
            return faux.reply("finished after interruption")
        return faux.reply("acknowledged")

    faux.handler("test", respond)
    with ThreadPoolExecutor() as pool:
        try:
            parent = pool.submit(run_turn, session, "delegate", ("agent", {"prompt": "work", "description": "work"}))
            assert started.wait(5)
            assert session.steer("Please update me")
            parent.result(5)
            receipt = json.loads(tool_results(session)[-1].text())
            assert receipt["wait_ended"] == "user_input" and receipt["status"] == "running"
            job = session.services["jobs"].get(receipt["job_id"])
            assert not job.signal.is_set()
        finally:
            release.set()
    assert job.done.wait(5)
    assert session.wait_idle(timeout=1)
    notes = [msg.text() for msg in session.main.messages if getattr(msg, "kind", None) == "notification"]
    assert len(notes) == 1
    assert "finished after interruption" in notes[0] and job.id in notes[0]


def test_direct_foreground_cancellation_reaches_the_running_child(make_session):
    from virgo.agent.types import ToolContext

    session = make_session()
    started, release = threading.Event(), threading.Event()
    cancellation = threading.Event()
    context = ToolContext("call", session.cwd, cancellation, origin=session.main.origin)

    def respond(_ctx):
        started.set()
        assert release.wait(5)
        return faux.reply("released")

    faux.handler("test", respond)
    with ThreadPoolExecutor() as pool:
        try:
            future = pool.submit(session.tool("agent").execute, {"description": "work", "prompt": "work"}, context)
            assert started.wait(5)
            cancellation.set()
            receipt = json.loads(future.result(5).as_text())
            job = session.services["jobs"].get(receipt["job_id"])
            assert receipt["wait_ended"] == "cancelled"
            assert job.signal.is_set()
        finally:
            release.set()
    assert job.done.wait(5) and job.status == "killed"
