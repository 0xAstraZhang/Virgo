"""Usage and permission audits are recorded without entering the model context."""

from __future__ import annotations

import copy
import gzip
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from virgo import ai
from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage, TextContent, Usage, UserMessage
from virgo.harness.session import Runtime
from virgo.harness.store import SessionStore

from tests.support.anthropic import block_events, message_end, message_start
from tests.support.execution import admit_inline
from tests.support.harness import RecordingUI, tool_call_event
from tests.support.http import bypass_proxies, fake_api, sse


def test_auxiliary_usage_survives_reload_without_entering_model_context(make_session, monkeypatch):
    session = make_session(persist=True)
    session.store.append_message(UserMessage("request"))
    session.store.append_message(AssistantMessage([TextContent("answer")], usage=Usage(10, 20, 30, 40)))
    before = session.store.build_context()
    bypass_proxies(monkeypatch)
    body = sse([
        message_start(input_tokens=1, cache_read_input_tokens=3, cache_creation_input_tokens=4, output_tokens=1),
        *block_events(0, {"type": "text", "text": ""}, {"type": "text_delta", "text": "private internal reply"}),
        *message_end("end_turn", 2),
    ], named=True)
    with fake_api(body=body) as server:
        model = ai.Model("fixture", "test", "anthropic", base_url=server["url"], options={"apiKey": "test-key"})
        reply = session.complete("goal", "private system", "private prompt", model=model, effort="medium")
    assert reply.text() == "private internal reply"
    restored = SessionStore.load(session.store.path)
    assert restored.total_usage() == dict(input=11, output=22, cache_read=33, cache_write=44)
    assert restored.build_context() == before
    start, = restored.custom("model_attempt_start")
    end, = restored.custom("model_attempt_end")
    assert start["attempt_id"] == end["attempt_id"] == reply.attempt_id
    assert end["usage"] == dict(input_tokens=8, cached_input_tokens=3, cache_write_tokens=4,
                                output_tokens=2, reasoning_tokens=None)
    assert "provider_reported_cost_usd" not in end
    request = restored.artifact_path("requests") / f"{reply.attempt_id}.1.json.gz"
    assert json.loads(gzip.decompress(request.read_bytes())) == server["requests"][0]["json"]
    raw = session.store.path.read_text()
    assert all(secret not in raw for secret in ("private system", "private prompt", "private internal reply"))
    session.new_session()
    assert session.store.total_usage() == dict(input=0, output=0, cache_read=0, cache_write=0)


def test_parallel_auxiliary_calls_are_counted_once(make_session, monkeypatch):
    session = make_session(persist=True)
    monkeypatch.setattr(ai, "complete", lambda *a, **kw: AssistantMessage(usage=Usage(1, 2, 3, 4)))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: session.complete("workflow", "", ""), range(20)))
    restored = SessionStore.load(session.store.path)
    assert len(restored.custom("model_call")) == 20
    assert restored.total_usage() == dict(input=20, output=40, cache_read=60, cache_write=80)
    assert len(restored.branch()) == 20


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
    result = admit_inline(session, "write", args)
    assert (result is not None) is (decision == "deny")
    audit = session.store.custom("permission_request")
    assert len(audit) == (1 if approval == "ask" else 0)
    if audit:
        assert audit[0]["approved"] is (decision == "allow")
        assert audit[0]["scope"] == ("persistent" if answer == "a" else "session")
        assert "arguments" not in audit[0]
    assert not session.store.custom("model_call")
    assert not session.store.path.exists() or "private payload" not in session.store.path.read_text()


def test_revalidation_reports_argument_change_without_review(broker_session, tmp_path):
    session = broker_session(ui=RecordingUI(answers=["y"]))
    event = tool_call_event(session, "write", {"path": "inside", "content": "one"})
    assert session._before_tool(event) is None
    event.args["path"] = str(tmp_path / "outside")
    denied = session._before_tool_execute(event)
    assert denied is not None and denied.details["boundary"]["target"] == str(tmp_path / "outside")
    assert not session.ui.questions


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


def test_main_request_header_distinguishes_omitted_effort_from_default(make_session, monkeypatch):
    from virgo.ai.providers import openai

    session = make_session(persist=True, settings={"providers": {"openai": {"api": "openai"}}})
    session.set_model("openai/test")
    model = session.main.model
    model.reasoning = True
    model.default_reasoning_level = "high"
    model.options["reasoningEffortMap"] = {"medium": None, "max": "max"}
    monkeypatch.setattr(openai, "stream", faux.stream)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    for effort in ("medium", "max"):
        session.effort = effort
        session.prompt("hello")
    first, second = session.store.custom("request_header")
    assert (first["api"], first["requested_effort"], first["wire_effort"], first["effective_effort"]) == (
        "openai", "medium", None, "high",
    )
    assert second["wire_effort"] == second["effective_effort"] == "max"
