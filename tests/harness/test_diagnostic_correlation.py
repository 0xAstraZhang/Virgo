"""Diagnostic identities follow the failing operation across retries and session switches."""

from __future__ import annotations

import threading

import pytest

from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage, Model
from virgo.cli.console import event_json
from virgo.harness import preferences


def test_recovered_retry_exposes_its_log_reference_in_text_and_json(make_session, monkeypatch):
    session = make_session(faux.error("temporary", kind="retryable"), "recovered",
                           refresh_models=False)
    monkeypatch.setattr(session.main.agent.signal, "wait", lambda _: False)
    session.prompt("work")
    record = session.diagnostics.history_page()["records"][0]
    assert record["error_id"] in session.ui.text
    assert record["log_path"] in session.ui.text
    retries = [event_json(event) for event in session.ui.events
               if event.type == "message_update" and event.stream_event.type == "retry"]
    assert len(retries) == 1
    assert retries[0]["error_details"]["error_id"] == record["error_id"]
    assert retries[0]["error_details"]["context"]["attempt"] == 1
    assert session.main.messages[-1].stop_reason == "stop"
    assert session.main.agent.last_text == "recovered"


def test_startup_and_end_hooks_bind_to_new_run_via_public_records(make_session, monkeypatch):
    session = make_session(
        faux.error("temporary", kind="retryable"), "first",
        faux.error("turn2 failure"), "second",
        persist=True, refresh_models=False,
    )
    monkeypatch.setattr(session.main.agent.signal, "wait", lambda _: False)
    session.prompt("first turn")
    previous_run = session.main.run_id
    previous_call = session.store.custom("model_attempt_start")[-1]["model_call_id"]

    def before(runtime, prompts):
        assert runtime.diagnostic_context()["model_call_id"] is None
        raise RuntimeError("startup hook failed")

    def after(runtime):
        raise RuntimeError("end hook failed")

    session.bus.on("before_agent_start", before)
    session.bus.on("agent_end", after)
    session.prompt("second turn")
    failures = {record["message"]: record for record in session.diagnostics.recent()}
    startup = failures["startup hook failed"]["context"]
    ended = failures["end hook failed"]["context"]
    model_fail = failures["turn2 failure"]["context"]
    latest_call = session.store.custom("model_attempt_start")[-1]["model_call_id"]
    assert startup["run_id"] == ended["run_id"] == model_fail["run_id"] == session.main.run_id != previous_run
    assert startup["model_call_id"] is None
    assert model_fail["attempt"] == 1
    assert ended["model_call_id"] == model_fail["model_call_id"] == latest_call != previous_call


def test_child_prompt_starts_fresh_run_and_resets_attempt_counter(make_session, monkeypatch):
    session = make_session(
        faux.error("temporary", kind="retryable"), "first", "second",
        persist=True, refresh_models=False,
    )
    monkeypatch.setattr(session.main.agent.signal, "wait", lambda _: False)
    child = session.create_runtime("worker", "subagent", tools=[])
    starts = []

    def observe(event):
        if event.type == "agent_start":
            ctx = child.diagnostic_context()
            starts.append((ctx["run_id"], ctx["model_call_id"]))

    child.agent.subscribe(observe)
    child.agent.prompt("one")
    first_call = child.diagnostic_context()["model_call_id"]
    child.agent.prompt("two")
    second_call = child.diagnostic_context()["model_call_id"]
    assert starts[0][0] and starts[1][0] and starts[0][0] != starts[1][0]
    assert starts[0][1] is None and starts[1][1] is None
    assert first_call and second_call and second_call != first_call
    attempts = [row for row in session.store.custom("model_attempt_start") if row["agent"] == "worker"]
    assert [row["attempt"] for row in attempts] == [1, 2, 1]
    assert attempts[-1]["model_call_id"] == second_call


def test_retry_reports_stderr_fallback_when_diagnostic_path_is_unwritable(make_session, monkeypatch, capsys):
    session = make_session(faux.error("temporary", kind="retryable"), "recovered", refresh_models=False)
    monkeypatch.setattr(session.main.agent.signal, "wait", lambda _: False)
    session.diagnostics.close()
    session.diagnostics.path.mkdir(parents=True)
    session.prompt("work")
    record = session.diagnostics.history_page()["records"][0]
    assert record["error_id"] in session.ui.text
    assert "details were sent to stderr" in session.ui.text
    assert record["error_id"] in capsys.readouterr().err
    assert session.main.agent.last_text == "recovered"


@pytest.mark.parametrize("during_run", [False, True])
def test_in_context_compaction_records_distinct_call_id_and_actual_api_at_boundaries(
    make_session, monkeypatch, during_run,
):
    from tests.support.harness import install_responses

    session = make_session(
        faux.error("temporary", kind="retryable"), "earlier answer",
        persist=True, refresh_models=False,
        settings={"compaction": {"keepRecentTokens": 1, "pruneRatio": 0.0}},
    )
    monkeypatch.setattr(session.main.agent.signal, "wait", lambda _: False)
    session.prompt("earlier request")
    runtime = session.main
    previous_run = runtime.run_id
    previous_call = runtime.diagnostic_context()["model_call_id"]

    model = Model("openai", "test", "openai", context_window=200_000)
    runtime.model = session.model = model
    compaction_failure = AssistantMessage(
        provider="openai", model="test", api="openai-responses",
        stop_reason="error", error_message="compaction failed",
    )
    if during_run:
        session.settings.set("compaction.triggerTokens", 1)
        main_failure = AssistantMessage(
            provider="openai", model="test", api="openai",
            stop_reason="error", error_message="main failed",
        )
        install_responses(monkeypatch, compaction_failure, main_failure)
        session.prompt("next request")
    else:
        install_responses(monkeypatch, compaction_failure)
        assert runtime.compact(model=model, reason="manual") is None

    comp_record = next(
        r for r in session.diagnostics.recent() if r["context"].get("purpose") == "compaction"
    )
    ctx = comp_record["context"]
    assert ctx["attempt"] == 1
    assert ctx["api"] == "openai-responses"
    assert ctx["model_call_id"] and ctx["model_call_id"] != previous_call
    if during_run:
        main_record = next(
            r for r in session.diagnostics.recent()
            if r["context"].get("purpose") == "agent" and r["message"] == "main failed"
        )
        assert ctx["run_id"] == main_record["context"]["run_id"] == runtime.run_id != previous_run
        assert ctx["model_call_id"] != main_record["context"]["model_call_id"]
        assert main_record["context"]["attempt"] == 1
    else:
        assert ctx["run_id"] is None
    comp_calls = [row for row in session.store.custom("model_call") if row["purpose"] == "compaction"]
    assert comp_calls[-1]["model_call_id"] == ctx["model_call_id"]


def test_catalog_cache_write_failure_keeps_refresh_owner_with_live_directory(make_session, monkeypatch):
    import json

    from tests.support.http import bypass_proxies, fake_api

    bypass_proxies(monkeypatch)
    entered, release = threading.Event(), threading.Event()

    def reply(_request):
        entered.set()
        assert release.wait(3)
        return {"body": json.dumps({"data": []}).encode(), "content_type": "application/json"}

    with fake_api(replies=reply) as server:
        session = make_session(refresh_models=False, settings={"providers": {
            "local": {"api": "openai", "baseUrl": server["url"], "apiKey": "test-key"},
        }})
        (session.paths.user / "model-metadata").write_text("not a directory")
        owner = session.store
        monkeypatch.setattr(preferences, "BUILTIN_PROVIDERS", {})
        session.models.refresh_done.clear()
        preferences.start_model_refresh(session)
        try:
            assert entered.wait(3)
            session.new_session()
        finally:
            release.set()
        assert session.models.refresh_done.wait(3)
    records = [record for record in session.diagnostics.recent() if record["phase"] == "catalog.save"]
    assert len(records) == 1
    assert records[0]["context"]["session_id"] == owner.id != session.store.id
