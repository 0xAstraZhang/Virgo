"""Reactive compaction driven by real provider adapters and scripted HTTP responses."""

import json

import pytest

from virgo.harness.store import SessionStore

from tests.support.http import bypass_proxies, fake_api
from tests.support.sdk_streams import POST_PATH, PROVIDERS, api_name, text_reply

HISTORY_MARKER = "ORIGINAL_LARGE_TOOL_RESULT"


def session_with_history(make_session, project, provider, url, window):
    (project / "history.txt").write_text(f"{HISTORY_MARKER}\n" * 500, encoding="utf-8")
    long_user_history = "Retain this user history. " * 500

    session = make_session(
        ("read", {"path": "history.txt"}, "historical-read"),
        "Inspected the file.",
        persist=True,
        refresh_models=False,
        settings={
            "compaction": {
                "enabled": True,
                "keepRecentTokens": 0,
                "triggerTokens": None if window == 0 else 1_000_000,
            },
            "providers": {"local": {
                "api": api_name(provider), "baseUrl": url, "apiKey": "local-test-key",
                "models": {"test": {"contextWindow": window, "reasoning": False}},
            }},
        },
    )
    session.prompt(long_user_history)
    session.set_model("local/test")
    return session


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "exchanges, window",
    [
        pytest.param(("overflow", "success"), 64_000, id="prune-only"),
        pytest.param(("overflow", "overflow", "summary", "success"), 64_000, id="prune-retry-overflow"),
        pytest.param(("overflow", "overflow", "summary", "success"), 0, id="unknown-window"),
        pytest.param(("overflow", "summary", "success"), 2_048, id="still-over-budget-after-prune"),
        pytest.param(("overflow", "overflow", "summary", "overflow"), 64_000, id="bounded-after-summary"),
    ],
)
def test_provider_overflow_recovery(make_session, project, monkeypatch, provider, exchanges, window):
    bypass_proxies(monkeypatch)
    overflow_message = "prompt is too long: 90000 tokens exceeds the maximum context length"
    error = {"message": overflow_message, "type": "invalid_request_error"}
    if provider == "anthropic":
        body = {"type": "error", "error": error}
    else:
        body = {"error": {**error, "code": "context_length_exceeded"}}
    overflow = {"status": 400, "body": json.dumps(body).encode()}
    summary = "CHECKPOINT: preserve the findings and continue."
    recovered = "The original turn recovered."
    replies = {
        "overflow": overflow,
        "summary": {"body": b"".join(text_reply(provider, summary))},
        "success": {"body": b"".join(text_reply(provider, recovered))},
    }
    with fake_api(replies=[replies[exchange] for exchange in exchanges]) as server:
        session = session_with_history(make_session, project, provider, server["url"], window)
        session.prompt("Finish the original task.")

    requests = server["requests"]
    assert [req["path"] for req in requests] == [POST_PATH[provider]] * len(exchanges)
    payloads = [json.dumps(req["json"]) for req in requests]
    assert HISTORY_MARKER in payloads[0]
    assert all(HISTORY_MARKER not in payload for payload in payloads[1:])
    assert ["context summarization assistant" in payload for payload in payloads] == [
        exchange == "summary" for exchange in exchanges
    ]
    assert "Pruned tool result" in payloads[1]
    if "summary" in exchanges:
        assert summary in payloads[-1]
    if exchanges[-1] == "success":
        assert session.main.agent.last_text == recovered
    else:
        assert session.main.messages[-1].error_kind == "overflow"

    store = SessionStore.load(session.store.path)
    compactions = [entry for entry in store.branch() if entry["type"] == "compaction"]
    expected = [("prune", "overflow", None)]
    if "summary" in exchanges:
        expected.append(("summary", "overflow", "serialized"))
    assert [(e["mode"], e["reason"], e.get("strategy")) for e in compactions] == expected


@pytest.mark.parametrize("message", [
    "Image size exceeds the allowed maximum",
    "max_tokens exceeds the allowed maximum output tokens",
    "max_tokens must be less than the model's context window",
])
def test_anthropic_parameter_error_preserves_history(make_session, project, monkeypatch, message):
    bypass_proxies(monkeypatch)
    error = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    with fake_api(replies=[{"status": 400, "body": json.dumps(error).encode()}]) as server:
        session = session_with_history(make_session, project, "anthropic", server["url"], 64_000)
        session.prompt("Finish the original task.")

    assert [r["path"] for r in server["requests"]] == [POST_PATH["anthropic"]]
    assert all(entry["type"] != "compaction" for entry in SessionStore.load(session.store.path).branch())
    failure = session.main.messages[-1]
    assert (failure.stop_reason, failure.error_kind) == ("error", "fatal")
    assert message in failure.error_message
    assert failure.error_details["context"]["http"]["status_code"] == 400
