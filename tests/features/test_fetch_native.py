"""Native fetch through Session, actual Anthropic SDK, HTTP/SSE and history conversion."""

import json

import pytest

from virgo.ai import complete
from virgo.ai.transform import normalize
from virgo.ai.types import Model, RawContent
from virgo.ai.web import native_event

from tests.support.anthropic import ANTHROPIC_EVENTS, block_events, message_end
from tests.support.http import bypass_proxies, fake_api, sse

URL = "https://example.com/paper"
DOCUMENT = {"type": "web_fetch_tool_result", "tool_use_id": "srvtoolu_fetch", "content": {
    "type": "web_fetch_result", "url": URL, "retrieved_at": "2026-11-13T00:00:00Z",
    "content": {"type": "document", "title": "Evidence", "source": {
        "type": "text", "media_type": "text/plain", "data": "The measured result is 42."},
        "citations": {"enabled": True}},
}}


def wire(result=DOCUMENT):
    return [
        ANTHROPIC_EVENTS[0],
        *block_events(0, {"type": "server_tool_use", "id": "srvtoolu_fetch", "name": "web_fetch", "input": {}},
                      {"type": "input_json_delta", "partial_json": json.dumps({"url": URL})}),
        *block_events(1, result),
        *block_events(2, {"type": "text", "text": "42.", "citations": [{
            "type": "char_location", "document_index": 0, "document_title": "Evidence",
            "start_char_index": 0, "end_char_index": 30, "cited_text": "The measured result is 42."}]}),
        *message_end("end_turn", 20),
    ]


@pytest.fixture
def fetch_server(monkeypatch):
    bypass_proxies(monkeypatch)
    with fake_api() as server:
        yield server


@pytest.fixture
def read_page(make_session, fetch_server):
    def run(*, events=None, mode="auto", persist=False):
        if events is not None:
            fetch_server["body"] = sse(events, named=True)
        settings = {"search": {"mode": "off"}, "compaction": {"enabled": False}, "fetch": {"mode": mode}}
        session = make_session(persist=persist, settings=settings)
        configure(session, fetch_server["url"])
        session.prompt("Read " + URL)
        return session, session.main.messages[-1]

    return run


def configure(s, url):
    s.main.model = Model("test-anthropic", "claude-sonnet-4-6", "anthropic", url,
                         options={"apiKey": "fake-key", "nativeFetch": True})


def test_native_fetch_roundtrip_and_provider_switch(read_page, fetch_server):
    s, msg = read_page(events=wire(), persist=True)
    assert msg.stop_reason == "stop", msg.error_message
    assert msg.native_started
    assert URL in msg.text()
    assert not msg.tool_calls()
    assert {t.get("name") for t in fetch_server["requests"][0]["json"]["tools"]} >= {"web_fetch"}
    native = [ev for ev in s.ui.events if ev.stream_event and ev.stream_event.type.startswith("native_tool_")]
    assert len(native) >= 5
    s.prompt("Continue")
    replay = fetch_server["requests"][1]["json"]["messages"]
    assert any(block == DOCUMENT for m in replay for block in m["content"])
    foreign = normalize([msg], Model("other", "other", "openai"))
    assert not any(isinstance(b, RawContent) for m in foreign for b in m.content)
    assert URL in foreign[0].text() and "The measured result is 42." in foreign[0].text()
    assert any("web_fetch_tool_result" in json.dumps(entry) for entry in s.store.branch())

    # Transcript stream skips empty server_tool_use deltas and duplicate result end snapshots (2 turns -> 2 starts).
    stream_entries = s.store.custom("transcript_stream")
    assert not any(r["stream_type"] == "native_tool_delta" for r in stream_entries)
    fetch_streams = [r for r in stream_entries if (r.get("block") or {}).get("data", {}).get("type") == "web_fetch_tool_result"]
    assert len(fetch_streams) == 2 and all(r["stream_type"] == "native_tool_start" for r in fetch_streams)



def test_fetch_interruption_keeps_evidence_without_retry(read_page, fetch_server):
    _, msg = read_page(events=wire()[:6])
    assert msg.stop_reason == "error" and msg.native_started
    assert len(fetch_server["requests"]) == 1
    assert URL in msg.text() and "partial" in msg.text().lower()



@pytest.mark.parametrize("status,description,kind", [
    (400, "web_fetch_20250910 is not supported", "fetch_unsupported"),
    (404, "page not found", "fatal"),
    (401, "invalid credentials", "fatal"),
])
def test_fetch_capability_error_is_distinct(read_page, fetch_server, status, description, kind):
    fetch_server.update(status=status, body=json.dumps({"error": {"type": "invalid_request_error", "message": description}}).encode())
    _, msg = read_page(mode="native")
    assert msg.error_kind == kind
    assert len(fetch_server["requests"]) == 1



def test_auxiliary_completion_never_enables_fetch(make_session, fetch_server):
    fetch_server["body"] = sse(ANTHROPIC_EVENTS, named=True)
    s = make_session()
    configure(s, fetch_server["url"])
    complete(s.main.model, "Summarize", "A summary")
    assert not fetch_server["requests"][0]["json"].get("tools")



@pytest.mark.parametrize("kind", ["pdf", "error"])
def test_native_pdf_and_error_preserve_protocol_without_fake_plaintext(read_page, kind):
    import copy

    result = copy.deepcopy(DOCUMENT)
    if kind == "pdf":
        result["content"]["content"]["source"] = {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQ="}
    else:
        result["content"] = {"type": "web_fetch_tool_result_error", "error_code": "url_not_accessible"}
    s, msg = read_page(events=wire(result), persist=True)
    assert msg.content[1].data == result
    assert msg.native_started and msg.stop_reason == "stop"
    info = native_event(result)
    assert info["status"] == ("completed" if kind == "pdf" else "failed")
    foreign = normalize([msg], Model("other", "other", "openai"))
    assert "JVBERi0xLjQ=" not in json.dumps(info) + foreign[0].text()
    if kind == "pdf":
        assert "not portable" in foreign[0].text()
        stream_json = json.dumps(s.store.custom("transcript_stream"))
        assert "JVBERi0xLjQ=" not in stream_json and "[PDF document]" in stream_json
        assert "JVBERi0xLjQ=" in json.dumps(s.store.branch())
