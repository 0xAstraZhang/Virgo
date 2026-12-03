"""A parent can wait for selected child conversations without extra model calls."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from virgo.ai.providers import faux
from virgo.harness import jobs as jobs_module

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


def test_agent_wait_pages_the_original_answer_even_when_json_expands_it(make_session):
    answer = 'quote"\\' * 12000
    session = make_session(("agent", {"prompt": "work", "description": "work"}), answer, "done",
                           first_prompt="delegate")
    job_id = tool_results(session)[0].details["job_id"]
    response = run_tool(session, "recover answer", "agent_wait", {"job_ids": [job_id]})
    item, = json.loads(response.text())["jobs"]
    assert item["truncated"] and item["total_chars"] == len(session.services["jobs"].get(job_id).result)
    page = run_tool(session, "continue", "read_output", {"output_id": item["output_id"],
                                                         "byte_offset": item["next_byte_offset"]})
    assert not page.is_error and len(item["result"]) > 1200
    assert (item["result"] + page.content[-1].text) == session.services["jobs"].get(job_id).result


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


@pytest.mark.parametrize("interrupt", ["user_input", "needs_reply"])
@pytest.mark.parametrize("completion_first", [False, True], ids=["watcher", "waiter"])
def test_interrupt_racing_foreground_completion_has_one_recipient(make_session, monkeypatch, interrupt, completion_first):
    session = make_session()
    jobs = session.services["jobs"]
    wait_for_jobs = jobs.wait_for_jobs
    started, finish = threading.Event(), threading.Event()
    answer = "the single terminal result"
    task = {"description": "racing child", "prompt": "wait for release"}
    delegated = [("agent", task)]
    if interrupt == "needs_reply":
        delegated.append(("agent", {"description": "asking sibling", "prompt": "ask a question"}))

    def finish_at_handoff(selected, **kwargs):
        job = selected[0]
        racing = kwargs.get("foreground") and job.label.endswith(task["description"])
        if racing and completion_first:
            # Completion is already reserved for the foreground tool when it observes the interrupt.
            if interrupt == "needs_reply":
                wait_until(lambda: session.services["agent_messages"].questions(job.accounting_store, announced_only=True))
            else:
                wait_until(session.main.agent.has_pending_user_input)
            finish.set()
            assert job.done.wait(5)
        ended, questions = wait_for_jobs(selected, **kwargs)
        if racing and not completion_first and ended == interrupt:
            # The foreground waiter has relinquished ownership. Force the watcher to
            # finish delivery before the original tool can render its intermediate receipt.
            finish.set()
            assert job.done.wait(5)
        return ended, questions

    monkeypatch.setattr(jobs, "wait_for_jobs", finish_at_handoff)

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            if ctx.messages[0].text() == task["prompt"]:
                started.set()
                assert finish.wait(5)
                return faux.reply(answer)
            if not any(getattr(msg, "tool_name", None) == "agent_send" for msg in ctx.messages):
                assert started.wait(5)
                return faux.reply(tools=[("agent_send", {
                    "agent_id": "parent", "kind": "question", "message": "Which format?",
                })])
            return faux.reply("Sibling done")
        if not any(getattr(msg, "tool_name", None) == "agent_send" for msg in ctx.messages):
            for msg in ctx.messages:
                if getattr(msg, "tool_name", None) == "agent" and msg.text().startswith("{"):
                    for question in json.loads(msg.text()).get("questions", []):
                        return faux.reply(tools=[("agent_send", {
                            "agent_id": question["agent_id"], "reply_to": question["message_id"], "message": "CSV",
                        })])
        return faux.reply("acknowledged")

    faux.handler("test", respond)
    faux.push("test", faux.reply(tools=delegated))
    with ThreadPoolExecutor() as pool:
        try:
            parent = pool.submit(session.prompt, "delegate")
            assert started.wait(5)
            if interrupt == "user_input":
                assert session.steer("Give me a progress update.")
            parent.result(5)
        finally:
            finish.set()
    assert session.wait_idle(2)
    receipt = next(result for result in tool_results(session)
                   if result.tool_name == "agent" and result.details["description"] == task["description"])
    assert (answer in receipt.text()) == completion_first
    if not completion_first:
        live = json.loads(receipt.text())
        assert live["wait_ended"] == interrupt and live["next"]
    notes = [msg.text() for msg in session.main.messages if getattr(msg, "kind", None) == "notification"]
    assert sum(answer in note and receipt.details["job_id"] in note for note in notes) == int(not completion_first)


def test_timed_child_wait_releases_without_consuming_later_notification(make_session):
    session = make_session()
    jobs = session.services["jobs"]
    release = threading.Event()
    job = jobs.start_callable("slow", lambda _: (release.wait(5), "finished")[1], store=session.main.origin.root,
                              on_created=lambda job: setattr(job, "child_agent_id", "slow-child"))
    try:
        result = run_tool(session, "wait briefly", "agent_wait", {"job_ids": [job.id], "timeout": 0.02})
        assert json.loads(result.text())["wait_ended"] == "timeout"
        assert not job.done.is_set()
    finally:
        release.set()
    assert job.done.wait(5) and not job.receipt_ready


@pytest.mark.parametrize("cancel", [False, True], ids=["deadline", "cancel-wait"])
def test_default_child_wait_is_bounded_and_interruptible(make_session, monkeypatch, cancel):
    from virgo.agent.types import ToolContext

    session = make_session()
    ctx = ToolContext("wait", session.cwd, threading.Event(), origin=session.main.origin)
    release = threading.Event()
    jobs = session.services["jobs"]
    job = jobs.start_callable("slow", lambda _: release.wait(5) and "finished", store=ctx.origin.root,
                              on_created=lambda j: setattr(j, "child_agent_id", "slow-child"))
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        assert elapsed <= 600
        if cancel:
            ctx.signal.set()

    monkeypatch.setattr(jobs_module, "time", SimpleNamespace(time=jobs_module.time.time, monotonic=lambda: elapsed))
    monkeypatch.setattr(jobs._completed, "wait", advance)
    try:
        result = session.tool("agent_wait").execute({"job_ids": [job.id]}, ctx)
        assert result.details["wait_ended"] == ("cancelled" if cancel else "timeout")
        assert result.is_error is cancel and not job.signal.is_set()
        assert job.required_for_completion is (not cancel)
        if cancel:
            assert elapsed < 600
        else:
            assert elapsed == 600
    finally:
        release.set()
        assert job.done.wait(5)
    assert session.wait_idle(2)
    notes = [m.text() for m in session.main.messages if getattr(m, "kind", None) == "notification"]
    assert len(notes) == 1 and job.id in notes[0]


def test_foreground_agent_receipt_and_wait_return_the_same_answer(make_session):
    session = make_session(("agent", {"prompt": "read", "description": "read"}), "answer", "done", first_prompt="delegate")
    completed = json.loads(tool_results(session)[-1].text())
    waited = run_tool(session, "inspect", "agent_wait", {"job_ids": [completed["job_id"]]})
    item, = json.loads(waited.text())["jobs"]
    for key in ("agent_id", "job_id", "result", "status"):
        assert completed[key] == item[key]
    assert item["result"] == "answer"


def test_shared_child_answer_budget_preserves_each_short_answer(make_session):
    from virgo.agent.types import ToolContext

    session = make_session()
    ctx = ToolContext("wait", session.cwd, threading.Event(), origin=session.main.origin)
    manager = session.services["jobs"]
    answer = "界" * 1000
    jobs = [manager.start_callable(f"child {i}", lambda _: answer, store=ctx.origin.root,
                                   on_created=lambda job: setattr(job, "child_agent_id", job.id))
            for i in range(20)]
    assert all(job.done.wait(5) for job in jobs)
    result = session.tool("agent_wait").execute({"job_ids": [j.id for j in jobs]}, ctx)
    assert len(result.as_text().encode()) <= 51200
    items = json.loads(result.as_text())["jobs"]
    assert len(items) == len(jobs) and any(item.get("truncated") for item in items)
    for item in items:
        text = item["result"]
        if item.get("truncated"):
            page = session.tool("read_output").execute({"output_id": item["output_id"],
                                                       "byte_offset": item["next_byte_offset"]}, ctx)
            assert not page.is_error
            text += page.content[-1].text
        assert text == answer


def test_fitting_answers_are_complete_even_when_json_sizes_differ(make_session):
    from virgo.agent.types import ToolContext

    session = make_session()
    ctx = ToolContext("wait", session.cwd, threading.Event(), origin=session.main.origin)
    manager = session.services["jobs"]
    answers = ["\x01" * 900, "a" * 901] + ["b" * 2800] * 13
    jobs = [manager.start_callable("answer", lambda _, text=answer: text, store=ctx.origin.root,
                                   on_created=lambda job: setattr(job, "child_agent_id", job.id))
            for answer in answers]
    assert all(job.done.wait(5) for job in jobs)
    result = session.tool("agent_wait").execute({"job_ids": [j.id for j in jobs]}, ctx)
    assert [item["result"] for item in json.loads(result.as_text())["jobs"]] == answers
