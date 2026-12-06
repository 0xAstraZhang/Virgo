"""Anthropic and Chat Completions streams through the real SDKs against a local server."""

from __future__ import annotations

import copy
import gzip
import json
import os
import stat
import threading
from datetime import UTC, datetime
from functools import partial
from urllib.parse import urlsplit

import pytest

from virgo import ai
from virgo.ai.providers import anthropic as anth
from virgo.ai.types import (
    Context,
    StreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolSpec,
    UserMessage,
)
from virgo.ai.validate import INVALID_ARGUMENTS

from tests.support.anthropic import ANTHROPIC_EVENTS, block_events
from tests.support.http import FixtureHandler, bypass_proxies, serve, sse
from tests.support.sdk_streams import chat_chunk, text_reply


@pytest.fixture
def sdk_stream(server, monkeypatch):
    """Resolve a catalog model with test credentials and dispatch through its real SDK."""
    models = {"anthropic": "claude-opus-5-5", "openai": "gpt-5", "deepseek": "deepseek-flash"}

    def send(provider, ctx=None, *, api=None, **options):
        monkeypatch.setenv(f"{provider.upper()}_API_KEY", "test-key")
        providers = {provider: {"api": api}} if api else None
        model = ai.resolve_model(f"{provider}/{models[provider]}", providers)
        model.base_url = server["url"]
        if ctx is None:
            ctx = Context("", [UserMessage("x")])
        return ai.stream(model, ctx, StreamOptions(**options))

    return send


def test_anthropic_streaming_roundtrip(server, sdk_stream):
    server["body"] = sse(ANTHROPIC_EVENTS, named=True)
    ctx = Context(
        "SYS",
        [UserMessage("read the readme")],
        [ToolSpec("read", "Read a file", {"type": "object", "properties": {"path": {"type": "string"}}})],
    )
    events = list(sdk_stream("anthropic", ctx, effort="medium"))
    msg = events[-1].partial
    assert events[-1].type == "done" and msg.stop_reason == "tool_use"
    assert isinstance(msg.content[0], ThinkingContent) and msg.content[0].signature == "sig-abc"
    assert isinstance(msg.content[1], TextContent) and msg.content[1].text == "Reading it."
    assert isinstance(msg.content[2], ToolCall) and msg.content[2].arguments == {"path": "README.md"}
    assert msg.usage.input == 12 and msg.usage.cache_read == 100 and msg.usage.output == 40
    req = server["requests"][0]
    body = req["json"]
    assert req["path"].startswith("/v1/messages")
    assert body["model"] == "claude-opus-5-5" and body["stream"] is True
    assert body["thinking"]["type"] == "adaptive" and body["output_config"] == {"effort": "medium"}
    assert body["cache_control"] == {"type": "ephemeral"} and body["fallbacks"] == "default"
    assert body["tools"][0]["eager_input_streaming"] is True
    assert anth.BETA_BINDING in req["headers"].get("anthropic-beta", "")


def test_anthropic_http_errors_are_classified(server, sdk_stream):
    server["status"] = 400
    server["body"] = json.dumps({"type": "error", "error": {
        "type": "invalid_request_error", "message": "prompt is too long: 1200000 tokens > 1000000 maximum",
    }}).encode()
    msg = sdk_stream("anthropic").result()
    assert msg.stop_reason == "error" and msg.error_kind == "overflow"


def test_anthropic_tool_request_finishes_at_message_stop(server, sdk_stream):
    server.update(stall=True, stall_at="delta", prefix=sse(ANTHROPIC_EVENTS, named=True))
    msg = sdk_stream("anthropic").result()
    assert msg.stop_reason == "tool_use" and msg.tool_calls()[0].arguments == {"path": "README.md"}
    assert server["peer_closed"].wait(1) and not server["expired"].is_set()


openai_chunk = partial(chat_chunk, model="gpt-5", chunk_id="c1")


@pytest.mark.parametrize(("api", "field", "expected"), [
    ("openai", "max_completion_tokens", 7),
    ("openai-responses", "max_output_tokens", 16),
    ("anthropic", "max_tokens", 7),
    ("openai-codex", None, None),
])
def test_dispatched_budget_matches_provider_request(server, api, field, expected):
    server["status"] = 400
    server["body"] = b'{"error":{"message":"fixture"}}'
    model = ai.Model(provider=api, id="fixture", api=api, base_url=server["url"],
                     options={"apiKey": "test-key", "authMetadata": {"accountId": "fixture"}})
    events = []
    ai.stream(model, Context("", [UserMessage("fixture")]),
              StreamOptions(max_tokens=7, request_observer=events.append)).result()
    body = server["requests"][0]["json"]
    wire = {k: v for k, v in body.items() if k in {"max_tokens", "max_completion_tokens", "max_output_tokens"}}
    assert wire == ({field: expected} if field else {})
    start, = (e for e in events if e["phase"] == "start")
    assert start["output_budget"] == {"field": field, "value": expected}


@pytest.mark.parametrize("api", ["openai", "openai-responses", "anthropic", "openai-codex"])
def test_raw_http_error_body_is_retained_per_attempt(server, tmp_path, api):
    from contextlib import closing

    from virgo.ai.providers._http import AsyncSDKBridge

    server.update(status=400, body=b'{ "error": { "message": "bad request" }, "extra": 42 }')
    model = ai.Model(provider=api, id="fixture", api=api, base_url=server["url"],
                     options={"apiKey": "test-key", "authMetadata": {"accountId": "fixture"}})
    events = []
    with closing(AsyncSDKBridge()) as bridge:
        opts = StreamOptions(io_bridge=bridge, response_dir=tmp_path, request_observer=events.append)
        for _ in range(2):
            assert ai.stream(model, Context("", [UserMessage("fixture")]), opts).result().stop_reason == "error"
    paths = [tmp_path / f"{event['id']}.1.body" for event in events if event["phase"] == "start"]
    assert len(set(paths)) == 2
    assert all(path.read_bytes() == server["body"] for path in paths)


def test_sdk_request_build_error_does_not_count_a_model_dispatch(server, sdk_stream, monkeypatch):
    from openai import AsyncOpenAI

    def reject_before_http(self, *args, **kwargs):
        raise ValueError("fixture request validation error")

    monkeypatch.setattr(AsyncOpenAI, "_build_request", reject_before_http)
    observed = []
    attempts = []
    msg = sdk_stream("openai", request_observer=observed.append, attempt_observer=attempts.append).result()
    assert msg.stop_reason == "error"
    assert not server["requests"]
    assert observed == []
    assert [event["phase"] for event in attempts] == ["attempt_start", "attempt_end"]
    assert attempts[0]["id"] == attempts[1]["id"]
    assert attempts[1]["stop_reason"] == "error"


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_stream_dropped_mid_response_is_retryable(server, sdk_stream, provider):
    # The Anthropic SDK does not wrap transport errors raised while a response is streamed, so the
    # drop was classified as fatal and never retried. (The OpenAI SDK wraps them itself.)
    server["drop"] = True
    if provider == "anthropic":
        server["body"] = sse(ANTHROPIC_EVENTS[:7], named=True)
    else:
        server["body"] = sse([openai_chunk({"role": "assistant", "content": "Hel"})], done=False)
    msg = sdk_stream(provider, api="openai" if provider == "openai" else None).result()
    assert msg.stop_reason == "error" and msg.error_kind == "retryable" and msg.error_message
    assert msg.text()  # the partial output arrived before the drop


@pytest.mark.parametrize("mode,wire_end,expected_stop,output_tokens", [
    pytest.param("drop", 7, "error", None, id="drop_after_start"),
    pytest.param("eof", -1, "error", 40, id="eof_after_delta"),
    pytest.param("abort", None, "aborted", None, id="aborted"),
    pytest.param("close", None, "incomplete", None, id="closed_early"),
])
def test_anthropic_interrupted_stream_preserves_reported_usage(
    server, sdk_stream, mode, wire_end, expected_stop, output_tokens,
):
    wire = copy.deepcopy(ANTHROPIC_EVENTS[:wire_end])
    wire[0]["message"]["usage"] = {
        "input_tokens": 12, "output_tokens": 1, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 5,
    }
    server.update(body=sse(wire, named=True), drop=mode == "drop")
    observed = []
    signal = threading.Event()
    active = sdk_stream("anthropic", signal=signal, request_observer=observed.append)
    if mode in ("drop", "eof"):
        msg = active.result()
        assert msg.stop_reason == "error" and msg.error_kind == "retryable"
    else:
        with active:
            for event in active:
                if event.type == "text_delta":
                    if mode == "close":
                        break
                    signal.set()
            if mode == "abort":
                assert active.result().stop_reason == "aborted"

    assert [e["phase"] for e in observed] == ["start", "end"]
    end = observed[1]
    assert end["stop_reason"] == expected_stop
    assert end["usage"] == {
        "input_tokens": 117,
        "cached_input_tokens": 100,
        "cache_write_tokens": 5,
        "output_tokens": output_tokens,
        "reasoning_tokens": None,
    }


@pytest.mark.parametrize("arguments,location", [
    ("null", None), ('"src"', None), ("[1, 2]", None),
    ('{\n  "sample": "private fixture", "value":\n}', {"line": 3, "column": 1}),
])
@pytest.mark.parametrize("provider", ["anthropic", "openai", "openai-responses", "openai-codex"])
def test_non_object_tool_arguments_are_marked_invalid(server, provider, arguments, location):
    # They used to reach the agent loop as None / str / list and crash the run in dict(arguments).
    if provider == "anthropic":
        events = [
            ANTHROPIC_EVENTS[0],
            *block_events(0, ANTHROPIC_EVENTS[8]["content_block"], {"type": "input_json_delta", "partial_json": arguments}),
            *ANTHROPIC_EVENTS[-2:],
        ]
        server["body"] = sse(events, named=True)
    elif provider == "openai":
        call = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "read", "arguments": arguments}}
        server["body"] = sse([openai_chunk({"tool_calls": [call]}), openai_chunk({}, finish="tool_calls")])
    else:
        item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read", "arguments": arguments}
        server["body"] = sse([{"type": "response.completed", "response": {"status": "completed", "output": [item]}}],
                             named=provider == "openai-responses")
    ctx = Context("", [UserMessage("hi")], [ToolSpec("read", "Read", {"type": "object"})])
    model = ai.Model(provider, "fixture", provider, base_url=server["url"],
                     options={"apiKey": "test-key", "authMetadata": {"accountId": "fixture"}})
    msg = ai.stream(model, ctx, StreamOptions()).result()
    assert msg.stop_reason == "tool_use"
    assert msg.tool_calls()[0].arguments == {INVALID_ARGUMENTS: location}


@pytest.mark.parametrize("decoded", [{"path": "notes.txt"}, {}, [], ["private fixture"]])
def test_anthropic_complete_input_block_without_json_deltas(server, sdk_stream, decoded):
    block = {**ANTHROPIC_EVENTS[8]["content_block"], "input": decoded}
    server["body"] = sse([ANTHROPIC_EVENTS[0], *block_events(0, block), *ANTHROPIC_EVENTS[-2:]], named=True)
    message = sdk_stream("anthropic").result()
    assert message.stop_reason == "tool_use"
    assert message.tool_calls()[0].arguments == (decoded if isinstance(decoded, dict) else {INVALID_ARGUMENTS: None})


def test_openai_streaming_roundtrip(server, sdk_stream):
    call = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"pa'}}
    chunks = [
        openai_chunk({"role": "assistant", "content": "Hel"}),
        openai_chunk({"content": "lo"}),
        openai_chunk({"tool_calls": [call]}),
        openai_chunk({"tool_calls": [{"index": 0, "function": {"arguments": 'th": "a"}'}}]}),
        openai_chunk({}, finish="tool_calls"),
        openai_chunk(usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}),
    ]
    server["body"] = sse(chunks, named=False)
    ctx = Context("SYS", [UserMessage("hi")], [ToolSpec("read", "Read", {"type": "object"})])
    msg = sdk_stream("openai", ctx, api="openai", effort="xhigh").result()
    assert msg.stop_reason == "tool_use" and msg.text() == "Hello"
    assert msg.tool_calls()[0].arguments == {"path": "a"} and msg.usage.output == 4
    body = server["requests"][0]["json"]
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    assert body["reasoning_effort"] == "high" and "max_completion_tokens" in body


@pytest.mark.parametrize("finish", ["insufficient_system_resource", "aborted"])
def test_deepseek_interrupted_generation_is_retryable(server, sdk_stream, finish):
    server["body"] = sse([openai_chunk({"content": "Partial"}), openai_chunk({}, finish=finish)])
    events = list(sdk_stream("deepseek"))
    msg = events[-1].partial
    assert (events[-1].type, msg.stop_reason, msg.error_kind) == ("error", "error", "retryable")
    assert msg.text() == "Partial" and finish in msg.error_message


@pytest.mark.parametrize("cache_fields,expected_cached", [
    ({"prompt_tokens_details": {"cached_tokens": 60}}, 60),
    ({"prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 40}, 60),
    ({"prompt_tokens_details": {"cached_tokens": None}, "prompt_cache_hit_tokens": 60}, 60),
    ({"prompt_tokens_details": {"cached_tokens": 60}, "prompt_cache_hit_tokens": 60}, 60),
    ({"prompt_tokens_details": {"cached_tokens": 0}, "prompt_cache_hit_tokens": 60}, 0),
    ({}, 0),
])
def test_openai_compatible_cache_usage(server, sdk_stream, cache_fields, expected_cached):
    chunks = [
        openai_chunk({"content": "ok"}, finish="stop"),
        openai_chunk(usage={"prompt_tokens": 100, "completion_tokens": 4, "total_tokens": 104, **cache_fields}),
    ]
    server["body"] = sse(chunks, named=False)
    msg = sdk_stream("deepseek", Context("System instructions", [UserMessage("hi")])).result()
    assert msg.stop_reason == "stop" and msg.text() == "ok"
    assert msg.usage.input == 100 - expected_cached
    assert msg.usage.cache_read == expected_cached
    assert msg.usage.total == 104


@pytest.mark.parametrize("finish", ["stop", None, "vendor_future_reason"])
def test_capture_preserves_wire_finish_reason(server, sdk_stream, tmp_path, finish):
    chunk = openai_chunk({}, finish=finish)
    if finish is None:
        del chunk["choices"][0]["finish_reason"]
    server["body"] = sse([chunk])
    msg = sdk_stream("openai", response_dir=tmp_path).result()
    assert (tmp_path / f"{msg.attempt_id}.1.body").read_bytes() == server["body"]


def test_body_write_failure_is_local_and_terminal(server, sdk_stream, tmp_path):
    server["body"] = sse([openai_chunk({}, finish="stop")])
    invalid = tmp_path / "responses"
    invalid.touch()
    msg = sdk_stream("openai", response_dir=invalid).result()
    assert msg.error_kind == "fatal" and "Could not save provider response" in msg.error_message
    assert len(server["requests"]) == 1


@pytest.mark.parametrize("symlink", [False, True], ids=["file", "symlink"])
def test_request_capture_failure_prevents_dispatch(server, sdk_stream, tmp_path, symlink):
    directory = tmp_path / "requests"
    if symlink:
        target = tmp_path / "target"
        target.mkdir()
        directory.symlink_to(target, target_is_directory=True)
    else:
        directory.touch()
    attempts = []
    msg = sdk_stream("openai", request_dir=directory, attempt_observer=attempts.append).result()
    assert msg.error_kind == "fatal" and "Could not save provider request" in msg.error_message
    assert not server["requests"]
    assert [event["phase"] for event in attempts] == ["attempt_start", "attempt_end"]
    assert attempts[0]["started_at"] <= attempts[1]["ended_at"]
    assert "duration_s" not in attempts[1] and "request_count" not in attempts[1]
    if symlink:
        assert not list(target.iterdir())


def test_redirect_bodies_share_one_attempt(tmp_path, monkeypatch):
    from tests.support.http import fake_api

    bypass_proxies(monkeypatch)
    complete = sse([openai_chunk({}, finish="stop")])

    def redirect(request):
        if request["path"] != "/final?private=123":
            return {"status": 307, "response_headers": {"Location": "/final?private=123"}, "body": b"redirect"}
        return {"body": complete}

    with fake_api(replies=redirect) as server:
        model = ai.Model("fixture", "test", "openai", base_url=server["url"], options={"apiKey": "fixture"})
        events = []
        opts = StreamOptions(response_dir=tmp_path, request_dir=tmp_path / "requests", request_observer=events.append)
        msg = ai.stream(model, Context("", [UserMessage("hello")]), opts).result()
    assert msg.stop_reason == "stop"
    assert (tmp_path / f"{msg.attempt_id}.1.body").read_bytes() == b"redirect"
    assert (tmp_path / f"{msg.attempt_id}.2.body").read_bytes() == complete
    assert [event["phase"] for event in events] == ["start", "end"]
    assert events[-1]["request_count"] == events[-1]["response_count"] == len(server["requests"]) == 2
    assert events[-1]["endpoint"] == server["url"] + "/final"
    for count, request in enumerate(server["requests"], 1):
        path = opts.request_dir / f"{msg.attempt_id}.{count}.json.gz"
        assert json.loads(gzip.decompress(path.read_bytes())) == request["json"]


@pytest.mark.parametrize("api", ["openai", "openai-responses", "anthropic", "openai-codex"])
def test_wire_request_capture_and_http_telemetry(tmp_path, monkeypatch, api):
    bypass_proxies(monkeypatch)
    received = []
    reply = b"".join(text_reply("responses" if api.startswith("openai-") else api, "ok"))

    class Handler(FixtureHandler):
        def do_POST(self):  # noqa: N802
            received.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            if len(received) == 1:
                self.send_body(reply, content_type="text/event-stream")
            else:
                self.send_body(b'{"error":{"message":"rate limited"}}', status=429, content_type="application/json")

    sensitive = {
        "Authorization": "Bearer test-key",
        "X-Api-Key": "test-key",
        "X-Key": "private-gateway-key",
        "Ocp-Apim-Subscription-Key": "azure-subscription-key",
        "X-Auth": "custom-auth-value",
        "X-Gateway-Sig": "opaque-gateway-signature",
        "Cookie": "sid=private",
        "x-codex-turn-state": "opaque",
        "chatgpt-account-id": "account",
        "X-Client-Secret": "private",
    }
    headers = {**sensitive, "User-Agent": "virgo-test-agent/1.0",
               "X-Echo": "test-key extra-credential private-gateway-key",
               "X-Ref": "https://example.org/path?private=secret-value"}
    ctx = Context("wire system", [UserMessage("wire prompt ☃")], [ToolSpec("read", "Read a file", {"type": "object"})])
    with serve(Handler) as url:
        model = ai.Model(api, "fixture", api, base_url=url.replace("://", "://user:pw@"),
                         options={"apiKey": "test-key", "token": "extra-credential",
                                  "authMetadata": {"accountId": "account"}, "headers": headers})
        for status in (200, 429):
            attempts, calls = [], []
            opts = StreamOptions(request_dir=tmp_path / "requests", attempt_observer=attempts.append,
                                 request_observer=calls.append)
            msg = ai.stream(model, ctx, opts).result()
            begin, dispatch, end = attempts
            assert calls == [dispatch, end]
            assert (begin["phase"], dispatch["phase"], end["phase"]) == ("attempt_start", "start", "end")
            assert begin["id"] == dispatch["id"] == end["id"] == msg.attempt_id
            assert end["response_received"] is True and end["http_status"] == status
            assert end["request_count"] == end["response_count"] == 1
            times = [datetime.fromisoformat(value) for value in (begin["started_at"], end["started_at"], end["ended_at"])]
            assert all(t.tzinfo == UTC and t.microsecond % 1000 == 0 for t in times)
            assert times == sorted(times) and end["duration_s"] >= 0
            if status == 200:
                assert msg.text() == "ok" and 0 <= end["ttft_s"] <= end["duration_s"]
            else:
                assert end["ttft_s"] is None

            path, wire_headers, raw = received[-1]
            assert end["endpoint"] == url + urlsplit(path).path
            captured = opts.request_dir / f"{msg.attempt_id}.1.json.gz"
            assert gzip.decompress(captured.read_bytes()) == raw
            if os.name == "posix":
                assert stat.S_IMODE(captured.stat().st_mode) == 0o600
            body = json.loads(raw)
            assert "wire system" in str(body.get("system") or body.get("instructions") or body["messages"])
            assert "wire prompt ☃" in str(body.get("messages") or body["input"]) and "read" in str(body["tools"])

            saved = end["request_headers"]
            for name in sensitive:
                if name == "Cookie" and api == "openai-codex":  # The account route supplies its own cookies.
                    continue
                assert saved[name.lower()] == "[redacted]"
            for secret in ("private-gateway-key", "azure-subscription-key", "custom-auth-value",
                           "opaque-gateway-signature", "extra-credential"):
                assert secret not in json.dumps(saved)
            for name in ("content-type", "user-agent"):
                assert saved[name] == wire_headers[name]
            if api == "anthropic":
                assert saved["anthropic-version"] == wire_headers["anthropic-version"]
            if api == "openai-codex":
                assert saved["openai-beta"] == wire_headers["openai-beta"]
            assert saved["x-echo"] == "[redacted]"
            assert saved["x-ref"] == "[redacted]"

    from virgo.ai.providers._errors import sanitize_headers

    assert sanitize_headers({
        "X-Key": "private-gateway-value",
        "Ocp-Apim-Subscription-Key": "azure-secret",
        "X-Auth": "custom-auth",
        "Anthropic-Beta": "interleaved-thinking-2025-05-14",
        "Content-Type": "application/json",
    }) == {
        "x-key": "[redacted]",
        "ocp-apim-subscription-key": "[redacted]",
        "x-auth": "[redacted]",
        "anthropic-beta": "interleaved-thinking-2025-05-14",
        "content-type": "application/json",
    }


def test_request_observer_distinguishes_pre_response_drop_from_mid_stream_drop(server, sdk_stream, monkeypatch):
    import socket

    # 1. Server closes TCP socket before sending HTTP response headers -> response_received is False.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def drop_immediately():
        conn, _ = listener.accept()
        try:
            conn.recv(4096)
        finally:
            conn.close()
            listener.close()

    worker = threading.Thread(target=drop_immediately, daemon=True)
    worker.start()
    observed_pre = []
    model = ai.Model("openai", "gpt-5", "openai", base_url=f"http://127.0.0.1:{port}", options={"apiKey": "test-key"})
    msg_pre = ai.stream(model, Context("", [UserMessage("hi")]),
                        StreamOptions(request_observer=observed_pre.append)).result()
    worker.join(timeout=2)
    assert msg_pre.stop_reason == "error" and msg_pre.error_kind == "retryable"
    end_pre, = (e for e in observed_pre if e["phase"] == "end")
    assert end_pre["response_received"] is False
    assert end_pre["http_status"] is None
    assert end_pre["request_count"] == 1 and end_pre["response_count"] == 0 and end_pre["ttft_s"] is None

    # 2. Server sends HTTP 200 headers then drops mid-stream -> response_received is True, http_status is 200.
    server["drop"] = True
    server["body"] = sse([openai_chunk({"role": "assistant", "content": "Hel"})], done=False)
    observed_mid = []
    msg_mid = sdk_stream("openai", request_observer=observed_mid.append).result()
    assert msg_mid.stop_reason == "error" and msg_mid.error_kind == "retryable"
    end_mid, = (e for e in observed_mid if e["phase"] == "end")
    assert end_mid["response_received"] is True
    assert end_mid["http_status"] == 200
