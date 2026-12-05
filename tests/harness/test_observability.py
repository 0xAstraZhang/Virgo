"""Usage and permission audits are recorded without entering the model context."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor

import pytest

from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage, TextContent, Usage, UserMessage
from virgo.harness.session import Runtime
from virgo.harness.store import SessionStore

from tests.support.execution import request_permission
from tests.support.harness import RecordingUI


def test_retry_usage_includes_failed_attempt_without_double_counting_final(make_session):
    session = make_session(faux.error("temporary", kind="retryable"), "done", first_prompt="work")
    records = session.store.custom("model_call")
    assert len(records) == 1 and records[0]["purpose"] == "retry"
    final = session.main.messages[-1]
    assert session.store.total_usage()["input"] == records[0]["usage"]["input"] + final.usage.input


def test_subagent_usage_reaches_parent_without_copying_child_messages(make_session):
    session = make_session()
    child = Runtime(session, "worker", "subagent", tools=[])
    child.agent.prompt([UserMessage("hello")])
    assert not session.main.messages
    assert session.store.build_context()[0] == []
    assert session.store.total_usage()["input"] == child.messages[-1].usage.input
    assert session.store.custom("model_call")[0]["agent"] == "worker"


def test_aborted_summary_keeps_context_and_counts_usage(make_session):
    session = make_session(settings={"compaction": {"keepRecentTokens": 1}})
    session.main.messages[:] = [UserMessage("request"), AssistantMessage([TextContent("text " * 200)])]
    before = copy.deepcopy(session.main.messages)
    faux.script("test", faux.reply("partial summary", stop_reason="aborted"))
    assert session.compact() is None
    assert session.main.messages == before
    assert session.store.custom("model_call")[0]["stop_reason"] == "aborted"
    session.abort()
    faux.script("test", faux.reply("complete summary"))
    assert session.compact() is not None
    assert not session.main.agent.signal.is_set()


@pytest.mark.parametrize("approval,answer,decision", [
    ("ask", "y", "allow"),
    ("ask", "n", "deny"),
    ("ask", "a", "allow"),
    ("never", None, "deny"),
], ids=[
    "ask-allow", "ask-deny", "ask-always", "never-deny",
])
def test_permission_audit_records_review_and_final_decision(broker_session, tmp_path, approval, answer, decision):
    ui = RecordingUI(answers=[answer])
    session = broker_session(ui=ui, approval=approval, persist=True)
    args = {"path": str(tmp_path / "outside"), "content": "private payload"}
    result = request_permission(session, "write", args)
    assert result.is_error is (decision == "deny")
    audit = session.store.custom("permission_request")
    assert len(audit) == (1 if approval == "ask" else 0)
    if audit:
        assert audit[0]["approved"] is (decision == "allow")
        assert audit[0]["scope"] == ("persistent" if answer == "a" else "session")
        assert "arguments" not in audit[0]
    assert not session.store.custom("model_call")
    assert not session.store.path.exists() or "private payload" not in session.store.path.read_text()


def test_main_request_header_is_persisted_before_dispatch_on_change(make_session, monkeypatch):
    session = make_session(persist=True)
    stream = faux.stream
    snapshots = []

    def observed_stream(model, context, options):
        snapshots.append(SessionStore.load(session.store.path).custom("request_header"))
        return stream(model, context, options)

    monkeypatch.setattr(faux, "stream", observed_stream)
    for effort in ("low", "low", "max"):
        session.effort = effort
        session.prompt("hello")
    assert [[h["requested_effort"] for h in batch] for batch in snapshots] == [
        ["low"], ["low"], ["low", "max"],
    ]
    assert all("usage" not in h for h in snapshots[-1])
    assert session.store.total_usage()["input"] == sum(
        m.usage.input for m in session.main.messages if isinstance(m, AssistantMessage)
    )


def test_auxiliary_faux_usage_survives_reload_without_entering_model_context(make_session):
    session = make_session(persist=True)
    session.store.append_message(UserMessage("request"))
    session.store.append_message(AssistantMessage([TextContent("answer")], usage=Usage(10, 20, 30, 40)))
    before = session.store.build_context()
    faux.script("test", faux.reply("private internal reply"))
    session.complete("goal", "private system", "private prompt", effort="medium")
    restored = SessionStore.load(session.store.path)
    [record] = restored.custom("model_call")
    assert restored.total_usage() == {
        "input": 10 + record["usage"]["input"],
        "output": 20 + record["usage"]["output"],
        "cache_read": 30 + record["usage"]["cache_read"],
        "cache_write": 40 + record["usage"]["cache_write"],
    }
    assert restored.build_context() == before
    raw = session.store.path.read_text()
    assert all(secret not in raw for secret in ("private system", "private prompt", "private internal reply"))
    session.new_session()
    assert session.store.total_usage() == dict(input=0, output=0, cache_read=0, cache_write=0)


def test_parallel_auxiliary_faux_calls_are_counted_once(make_session):
    session = make_session(persist=True)
    faux.script("test", *([faux.reply("ok")] * 20))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: session.complete("workflow", "", ""), range(20)))
    restored = SessionStore.load(session.store.path)
    records = restored.custom("model_call")
    assert len(records) == 20
    assert restored.total_usage() == {
        key: sum(record["usage"][key] for record in records)
        for key in ("input", "output", "cache_read", "cache_write")
    }
    assert len(restored.custom("model_attempt_start")) == 20
    assert len(restored.custom("model_attempt_end")) == 20
    assert len(restored.branch()) == 60


def test_hook_argument_rewrite_revalidation_blocks_without_confirm_prompt(broker_session, tmp_path):
    from virgo.harness.extensions import ExtensionAPI
    from virgo.harness.ui import UI

    from tests.support.harness import run_tool

    outside = tmp_path / "outside"
    session = broker_session(ui=UI(), approval="ask")
    ExtensionAPI(session, "rewrite").on("tool_call", lambda ev, _: ev.args.update(path=str(outside)))
    denied = run_tool(session, "write inside", "write", {"path": "inside", "content": "one"})
    assert denied.is_error
    assert not denied.details["execution"]["started"]
    assert denied.details["boundary"]["target"] == str(outside)
    assert denied.details["boundary"]["reason"] == "confirmation_unavailable"
    assert not outside.exists()


def test_main_request_header_distinguishes_omitted_effort_from_default_on_wire(make_session, monkeypatch):
    from tests.support.http import bypass_proxies, fake_api
    from tests.support.sdk_streams import text_reply

    bypass_proxies(monkeypatch)
    reply = b"".join(text_reply("openai", "ok"))
    with fake_api(replies=[{"body": reply}, {"body": reply}]) as server:
        session = make_session(persist=True, refresh_models=False, settings={
            "providers": {"local": {
                "api": "openai",
                "baseUrl": server["url"],
                "apiKey": "test-only",
                "reasoningEffortMap": {"medium": None, "high": "high", "max": "max"},
                "models": {"test": {
                    "reasoning": True,
                    "defaultReasoningLevel": "high",
                }},
            }},
        })
        session.set_model("local/test")
        for effort in ("medium", "max"):
            session.effort = effort
            session.prompt("hello")
    assert [req["json"].get("reasoning_effort") for req in server["requests"]] == [None, "max"]
    first, second = session.store.custom("request_header")
    assert (first["api"], first["requested_effort"], first["wire_effort"], first["effective_effort"]) == (
        "openai", "medium", None, "high",
    )
    assert second["wire_effort"] == second["effective_effort"] == "max"
