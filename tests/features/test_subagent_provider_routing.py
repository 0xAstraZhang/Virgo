"""A child uses its configured provider and replays its own durable wire history."""

from __future__ import annotations

import json

import pytest

from virgo.ai.providers import faux
from virgo.harness.telemetry import RunTelemetry

from tests.support.anthropic import ANTHROPIC_EVENTS, block_events, message_end, message_start
from tests.support.harness import run_tool
from tests.support.http import bypass_proxies, fake_api, sse


def configure_child(session, url, *, model="claude-opus-5-5", effort="low"):
    session.settings.save_user({
        "providers": {"child-api": {"api": "anthropic", "baseUrl": url, "apiKeyEnv": "TEST_CHILD_KEY"}},
        "subagents": {"model": f"child-api/{model}", "effort": effort},
    })


def text_reply(text):
    return sse([
        message_start(input_tokens=16, output_tokens=1),
        *block_events(0, {"type": "text", "text": ""}, {"type": "text_delta", "text": text}),
        *message_end("end_turn", 8),
    ], named=True)


def test_delegation_reopens_signed_tool_history_on_locked_provider(make_session, project, monkeypatch):
    bypass_proxies(monkeypatch)
    monkeypatch.setenv("TEST_CHILD_KEY", "test-only")
    (project / "README.md").write_text("Document read by child.")
    final_text = text_reply("Read complete.")
    telemetry = RunTelemetry()
    with fake_api(replies=[
        {"body": sse(ANTHROPIC_EVENTS, named=True)}, {"body": final_text}, {"body": final_text},
    ]) as peer:
        session = make_session(persist=True, refresh_models=False, run_telemetry=telemetry, settings={"effort": "high"})
        configure_child(session, peer["url"])
        assert "model" not in session.tool("agent").parameters["properties"]
        first = run_tool(session, "Delegate the read", "agent", {
            "description": "inspect", "prompt": "Inspect README.md", "read_only": True,
        })
        assert not first.is_error and "Read complete." in first.text(), first.text()
        agent_id = first.details["agent_id"]
        session.settings.save_user({"subagents": {"model": "faux/changed"}})
        path = session.store.path
        session.shutdown()

        reopened = make_session(session=path, refresh_models=False, run_telemetry=telemetry)
        again = run_tool(reopened, "Resume the child", "agent", {
            "agent_id": agent_id, "description": "follow up", "prompt": "Confirm the file contents.",
        })
        assert not again.is_error and again.details["resumed"] and again.details["read_only"], again.text()
        assert not faux.CALLS["changed"]
        requests = [request["json"] for request in peer["requests"]]

    assert len(requests) == 3
    for request in requests:
        assert request["model"] == "claude-opus-5-5" and request["output_config"] == {"effort": "low"}
        assert "fallbacks" not in request
        names = {tool["name"] for tool in request["tools"]}
        assert "read" in names
        assert names.isdisjoint({"write", "edit", "bash", "powershell", "request_permissions", "agent"})
    initial_history = requests[1]["messages"]
    thinking, _, call = initial_history[1]["content"]
    assert thinking == {"type": "thinking", "thinking": "Let me think.", "signature": "sig-abc"}
    assert call["type"] == "tool_use" and call["id"] == "toolu_1"
    result, = initial_history[2]["content"]
    assert result["tool_use_id"] == call["id"]
    assert result["is_error"] is False and "Document read by child." in result["content"][0]["text"]
    assert requests[2]["messages"][:len(initial_history)] == initial_history
    assert requests[2]["messages"][-1]["content"][0]["text"] == "Confirm the file contents."

    record = telemetry.snapshot(complete=True, setup_s=0, execution_s=0)
    assert record["complete"]
    child_calls = [call for call in record["model_calls"] if call["agent"] == agent_id]
    assert [(call["provider"], call["model"], call["effort"], call["usage_source"]) for call in child_calls] == [
        ("child-api", "claude-opus-5-5", "low", "provider")
    ] * 3
    assert [call["usage"]["output_tokens"] for call in child_calls] == [40, 8, 8]
    parent_calls = [call for call in record["model_calls"] if call["agent"] == "main"]
    assert [call["provider"] for call in parent_calls] == ["faux"] * 4
    saved_calls = [e["data"] for e in reopened.store.entries
                   if e.get("kind") == "model_call" and e["data"]["agent"] == agent_id]
    assert [(call["model"], call["usage"]["output"]) for call in saved_calls] == [
        ("child-api/claude-opus-5-5", count) for count in (40, 8, 8)
    ]


def test_child_provider_observes_parent_read_only_denial(broker_session, project, monkeypatch):
    bypass_proxies(monkeypatch)
    monkeypatch.setenv("TEST_CHILD_KEY", "test-only")
    write = sse([
        message_start(input_tokens=5, output_tokens=1),
        *block_events(0, {"type": "tool_use", "id": "attempt", "name": "write", "input": {}},
                      {"type": "input_json_delta", "partial_json": '{"path":"draft.txt","content":"draft"}'}),
        *message_end("tool_use", 12),
    ], named=True)
    with fake_api(replies=[{"body": write}, {"body": text_reply("Read-only limit observed.")}]) as peer:
        session = broker_session(preset="read-only", approval="never", refresh_models=False)
        configure_child(session, peer["url"])
        receipt = run_tool(session, "Review the draft", "agent", {"description": "review", "prompt": "Review the draft."})
        assert "Read-only limit observed." in receipt.text(), receipt.text()
        _, follow_up = peer["requests"]
        denied, = follow_up["json"]["messages"][-1]["content"]
        assert denied["type"] == "tool_result" and denied["is_error"] and denied["tool_use_id"] == "attempt"
    assert not (project / "draft.txt").exists()


@pytest.mark.parametrize("have_credentials", [False, True], ids=["missing-key", "unknown-model"])
def test_child_provider_failure_has_no_parent_model_fallback(make_session, monkeypatch, have_credentials):
    bypass_proxies(monkeypatch)
    if have_credentials:
        monkeypatch.setenv("TEST_CHILD_KEY", "test-only")
    else:
        monkeypatch.delenv("TEST_CHILD_KEY", raising=False)
    error = {"type": "error", "error": {"type": "not_found_error", "message": "Unknown model child-unknown"}}
    with fake_api(status=404, body=json.dumps(error).encode()) as peer:
        session = make_session(refresh_models=False, settings={"retry": {"fallbackModel": "faux/backup"}})
        configure_child(session, peer["url"], model="child-unknown", effort=None)
        result = run_tool(session, "Delegate", "agent", {"description": "inspect", "prompt": "Inspect a file."})
        assert result.is_error, result.text()
        if have_credentials:
            request, = peer["requests"]
            assert request["json"]["model"] == "child-unknown"
            assert "Unknown model child-unknown" in result.text()
        else:
            assert peer["requests"] == []
            assert "credential" in result.text().lower() and "child-api" in result.text()
        assert len(faux.CALLS["test"]) == 2 and not faux.CALLS["backup"]
