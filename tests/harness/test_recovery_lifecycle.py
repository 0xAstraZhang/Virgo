"""Evidence survives real session boundaries without driving extra model turns."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from email.utils import format_datetime

import pytest

from virgo.agent import AgentTool
from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage, TextContent
from virgo.diagnostics import capture_error
from virgo.harness.extensions import ExtensionAPI
from virgo.harness.runtime import retry_after_seconds
from virgo.harness.store import SessionStore

from tests.support.harness import calls, install_responses, run_turn, tool_results


def wire_text(request):
    return json.dumps([message["content"] for message in request["messages"]], ensure_ascii=False)


def failing_tool():
    def execute(*_args):
        try:
            raise OSError("fixture backend is unavailable")
        except OSError as cause:
            raise RuntimeError("fixture operation failed") from cause

    return AgentTool("fixture_failure", "fixture", {"type": "object"}, execute)


def install_failure(session):
    tool = failing_tool()
    session.register_tool(tool)
    session.main.tools.append(tool)


@pytest.fixture
def saved_task(make_session):
    session = make_session("initial", persist=True, refresh_models=False, first_prompt="original task")
    return session


def fail_after_switch(session, reason):
    original = session.main
    entered, release = threading.Event(), threading.Event()

    def work(_signal):
        entered.set()
        assert release.wait(5)
        raise OSError(reason)

    job = session.services["jobs"].start_callable("fixture", work)
    try:
        assert entered.wait(5)
        session.new_session()
    finally:
        release.set()
    assert job.done.wait(5)
    assert not session.wakeups
    return original, job


def test_background_failure_targets_original_runtime_after_switch(saved_task):
    original, job = fail_after_switch(saved_task, "background owner evidence")
    error_id = job.error_details["error_id"]
    assert saved_task.diagnostics.lookup(error_id)["context"]["session_id"] == original.store.id
    saved_task.open_session(original.store.path)
    faux.push("test", faux.reply("checked failure"))
    assert saved_task.run_pending()
    evidence = wire_text(calls()[-1])
    assert error_id in evidence and "background owner evidence" in evidence


def test_notification_failure_retains_evidence_without_waking_another_runtime(saved_task, monkeypatch):
    def broken_notify(*_args, **_kwargs):
        raise RuntimeError("notification unavailable")

    monkeypatch.setattr(saved_task, "notify", broken_notify)
    original, job = fail_after_switch(saved_task, "delivery-independent evidence")
    saved_task.open_session(original.store.path)
    run_turn(saved_task, "continue", "inspected")
    assert saved_task.diagnostics.lookup(job.error_details["error_id"])["message"] == "delivery-independent evidence"
    assert any("notification unavailable" in item["message"] for item in saved_task.diagnostics.recent())


def test_reported_fault_does_not_start_an_extra_model_turn(make_session):
    session = make_session("answer", refresh_models=False, first_prompt="task")
    session.ui.woken.clear()
    record = session.main.report_error(ValueError("late observation"), phase="fixture.late")
    assert len(calls()) == 1 and not session.ui.woken.is_set()
    assert not session.run_pending() and len(calls()) == 1
    run_turn(session, "next request", "next answer")
    assert record["error_id"] not in wire_text(calls()[-1])
    assert len(calls()) == 2


def test_tool_failure_chain_remains_available_in_diagnostic_log(make_session):
    session = make_session(("fixture_failure", {}), "stopped",
                           refresh_models=False)
    install_failure(session)
    session.prompt("inspect")
    record = tool_results(session)[0].details["error"]
    assert session.diagnostics.lookup(record["error_id"])["cause_chain"][-1]["message"] == "fixture backend is unavailable"


def test_runtime_local_tools_survive_refresh(make_session):
    session = make_session(("runtime_only", {}), "done", refresh_models=False)
    tool = AgentTool("runtime_only", "local", {"type": "object"}, lambda *_args: "local result")
    child = session.create_runtime("worker", "subagent", tools=[tool])
    child.agent.prompt("use your local tool")
    assert child.tools == [tool]
    assert "local result" in wire_text(calls()[-1])


def test_session_lifecycle_handler_failure_reaches_diagnostic_log(make_session):
    session = make_session("inspected", refresh_models=False)

    def failed(_session):
        raise OSError("session lifecycle evidence")

    session.bus.on("session_start", failed)
    session.new_session()
    record = next(item for item in session.diagnostics.recent() if item["message"] == "session lifecycle evidence")
    assert session.diagnostics.lookup(record["error_id"]) == record


@pytest.mark.parametrize("value, expected", [("2", 2), ("0", 0), ("-1", None), ("nan", None),
                                            ("inf", None), ("bad", None), (None, None), (True, None)])
def test_retry_after_values(value, expected):
    assert retry_after_seconds({"context": {"http": {"retry_after": value}}}) == expected


def test_retry_after_http_date():
    date = datetime(2026, 11, 14, 1, 2, tzinfo=UTC)
    details = {"context": {"http": {"retry_after": format_datetime(date, usegmt=True)}}}
    assert retry_after_seconds(details, now=date.timestamp() - 7) == 7
    assert retry_after_seconds(details, now=date.timestamp() + 7) == 0


@pytest.mark.parametrize("budget, requests, sleeps", [(10, 2, [4.0]), (2, 1, [])])
def test_provider_retry_after_uses_existing_attempts_and_wait_budget(make_session, monkeypatch,
                                                                   budget, requests, sleeps):
    failure = AssistantMessage(stop_reason="error", error_message="rate limited", error_kind="retryable")
    failure.error_details = capture_error("rate limited", phase="provider.stream", kind="retryable",
                                         context={"http": {"status_code": 429, "retry_after": "4"}})
    session = make_session(refresh_models=False, settings={"retry": {"maxWaitSeconds": budget}})
    seen = install_responses(monkeypatch, failure, AssistantMessage([TextContent("recovered")]))
    waited = []
    monkeypatch.setattr(session.main.agent.signal, "wait", lambda delay: waited.append(delay) or False)
    session.prompt("task")
    assert waited == sleeps and len(seen) == requests
    assert not session.run_pending() and len(seen) == requests
    if requests == 2:
        assert session.main.agent.last_text == "recovered"


@pytest.mark.parametrize("steer,persistent", [(False, False), (True, False), (False, True)])
def test_content_filter_prunes_unread_tool_batch_once(make_session, project, steer, persistent):
    (project / "first.txt").write_text("filtered result " * 100)
    (project / "second.txt").write_text("sibling result " * 100)
    batch = faux.reply(tools=[("read", {"path": path}, path) for path in ("first.txt", "second.txt")])
    session = make_session(batch, persist=True, refresh_models=False)
    if persistent:
        ExtensionAPI(session, "fixture").add_request_fallback("retry", lambda *_args: "retry")
    if steer:
        session.bus.on("turn_end", lambda event, _rt: session.steer("Use both results")
                       if event.tool_results else None)

    def respond(ctx):
        if persistent or any("filtered result" in msg.text() for msg in ctx.messages):
            return faux.error("Input rejected", "content_filter")
        return faux.reply("Recovered")

    faux.handler("test", respond)
    session.prompt("Read both files")
    assert len(calls()) == 3
    if steer:
        assert calls()[-1]["messages"][-1]["content"] == "Use both results"
    reopened = SessionStore.load(session.store.path)
    prune = reopened.last_compaction(mode="prune")
    results = tool_results(session)
    assert prune["reason"] == "content_filter" and prune["tokens_reclaimed"] > 0
    entries = zip(session.main.messages, session.main.ids, strict=True)
    assert prune["pruned"] == {entry_id: msg.text() for msg, entry_id in entries if msg in results}
    assert [r.tool_call_id for r in results] == ["first.txt", "second.txt"]
    for r in results:
        assert r.text().startswith("[Tool output omitted: rejected by provider content filter (read)")
        assert all(value not in r.text() for value in ("filtered result", "sibling result", ".txt"))
    assert session.t("harness.content_filter.pruned", count=2) in session.ui.lines
    assert (session.main.messages, session.main.ids) == reopened.build_context()
    retries = [e["data"] for e in reopened.entries if e.get("kind") == "model_call" and e["data"]["purpose"] == "retry"]
    assert [r["error_kind"] for r in retries] == ["content_filter"]
    if persistent:
        failed = session.main.messages[-1]
        assert failed.error_message == "Input rejected\n" + session.t("harness.content_filter.guidance")
        assert failed.error_details["message"] == "Input rejected"
    else:
        assert session.main.agent.last_text == "Recovered"
        session.open_session(reopened.path)
        session.prompt("Continue")
        assert session.main.agent.last_text == "Recovered" and "sibling result" not in wire_text(calls()[-1])


def test_content_filter_user_rejection_survives_resume_and_compaction(make_session):
    blocked = "rejected user input"
    session = make_session("prior work " * 500, first_prompt="Original task", persist=True, refresh_models=False,
                           settings={"compaction": {"keepRecentTokens": 0}})

    def respond(ctx):
        if any(blocked in msg.text() for msg in ctx.messages):
            return faux.error("Input rejected", "content_filter")
        return faux.reply("OK")

    faux.handler("test", respond)
    session.prompt(blocked)
    failed = session.main.messages[-1]
    assert failed.error_kind == "content_filter" and len(calls()) == 2
    assert failed.error_message == "Input rejected\n" + session.t("harness.content_filter.guidance")
    session.prompt("Try again")
    assert session.main.agent.last_text == "OK"
    session.open_session(session.store.path)
    session.prompt("One more question")
    assert session.main.agent.last_text == "OK"
    assert all(blocked not in wire_text(req) for req in calls()[2:])

    # With the error at the cut, its rejected user would be both summarized and pinned as tail owner.
    session.prompt(blocked)
    assert session.main.messages[-1].error_kind == "content_filter"
    faux.push("test", faux.error("Context length exceeded", "overflow"))
    summary = session.compact()
    assert summary and summary["strategy"] == "serialized"
    assert all(blocked not in wire_text(req) for req in calls()[-2:])
    assert all(blocked not in msg.text() for msg in session.main.messages)
    assert (session.main.messages, session.main.ids) == SessionStore.load(session.store.path).build_context()
