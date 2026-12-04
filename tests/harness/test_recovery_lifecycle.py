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
from virgo.harness.runtime import retry_after_seconds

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
