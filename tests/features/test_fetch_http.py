"""Actual streamed HTTP, with a test-only socket mapping from a public IP to loopback."""

import gzip
import json
import socket
import threading
import time
import zlib

import pytest

from virgo.ai.types import AssistantMessage, TextContent, ToolCall
from virgo.i18n import english
from virgo.tools import web_fetch

from tests.support.harness import install_responses, run_tool, tool_results
from tests.support.http import FixtureHandler, serve


@pytest.fixture
def fetch_chunks(make_session, monkeypatch):
    original_connect = socket.create_connection

    def fetch(encoding, chunks, *, maximum=1024):
        requests = []

        class Handler(FixtureHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                requests.append((self.path, self.headers["Host"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Encoding", encoding)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                # HTTP chunk framing preserves the splits even when TCP coalesces writes.
                frames = [b"%x\r\n" % len(chunk) + chunk + b"\r\n" for chunk in chunks]
                self.wfile.write(b"".join(frames) + b"0\r\n\r\n")

        with serve(Handler) as base:
            port = int(base.rsplit(":", 1)[1])
            host = "93.184.216.34"

            def connect(address, *args, **kwargs):
                assert address == (host, port)
                return original_connect(("127.0.0.1", port), *args, **kwargs)

            monkeypatch.setattr(socket, "create_connection", connect)
            url = f"http://{host}:{port}/page"
            session = make_session(settings={"fetch": {"mode": "builtin", "backend": "http", "maxBytes": maximum}})
            result = run_tool(session, "Read the page", "web_fetch", {"url": url})
            assert requests == [("/page", f"{host}:{port}")]
            return result

    return fetch


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
@pytest.mark.parametrize("layout", ["whole", "first-byte", "bytewise"])
def test_chunked_compression(fetch_chunks, encoding, layout):
    payload = b"Evidence: 42."
    body = gzip.compress(payload) if encoding == "gzip" else zlib.compress(payload)
    chunks = {
        "whole": [body], "first-byte": [body[:1], body[1:]], "bytewise": [bytes([byte]) for byte in body],
    }[layout]
    result = fetch_chunks(encoding, chunks)
    assert not result.is_error and json.loads(result.text())["content"] == payload.decode()


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
@pytest.mark.parametrize("size", ["encoded", "decoded"])
@pytest.mark.parametrize("excess", [0, 1])
def test_compressed_size_limits(fetch_chunks, encoding, size, excess):
    payload = b"A" * (256 if size == "decoded" else 1)
    body = gzip.compress(payload) if encoding == "gzip" else zlib.compress(payload)
    maximum = len(payload if size == "decoded" else body) - excess
    result = fetch_chunks(encoding, [body], maximum=maximum)
    assert result.is_error is bool(excess), result.text()
    receipt = json.loads(result.text())
    if excess:
        key = "tools.fetch.large" if size == "encoded" else "tools.fetch.large_decoded"
        assert receipt["error"] == english(key)
    else:
        assert receipt["content"] == payload.decode()


def test_deflate_bad_checksum(fetch_chunks):
    body = zlib.compress(b"Evidence: 42.")
    result = fetch_chunks("deflate", [body[:-1], bytes([body[-1] ^ 1])])
    assert result.is_error and json.loads(result.text())["error"]


@pytest.mark.parametrize("case", [
    "plain", "gzip", "bomb", "short-http-body", "cancel", "deadline", "cancel-mid-body", "deadline-mid-body",
])
def test_real_http_stream_boundaries(make_session, monkeypatch, case):
    ready, release = threading.Event(), threading.Event()
    mid_body = case.endswith("-mid-body")
    body = b"Evidence: 42."
    compressed = case in {"gzip", "bomb", "short-http-body"} or mid_body
    if compressed:
        body = gzip.compress(body * (5000 if case == "bomb" else 1))
    seen = []

    class Handler(FixtureHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("host"), self.headers.get("authorization")))
            if not mid_body:
                ready.set()
            if case in {"cancel", "deadline"}:
                release.wait(2)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            if case == "short-http-body":
                self.send_header("Content-Length", str(len(body) + 1))
            self.end_headers()
            try:
                if mid_body:
                    self.wfile.write(body[:12])
                    ready.set()
                    release.wait(3)
                    self.wfile.write(body[12:])
                else:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass


    original_connect = socket.create_connection

    def connect(address, *args, **kwargs):
        host, port = address
        assert host == "93.184.216.34", "HTTP must connect to the validated address"
        return original_connect(("127.0.0.1", port), *args, **kwargs)

    with serve(Handler) as base:
        port = int(base.rsplit(":", 1)[1])
        monkeypatch.setattr(socket, "create_connection", connect)
        monkeypatch.setattr(web_fetch, "_addresses", lambda *args: ["93.184.216.34"])
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        timeout = 0.2 if case.startswith("deadline") else 5
        s = make_session(settings={"compaction": {"enabled": False}, "fetch": {"maxBytes": 1024, "timeout": timeout}})
        install_responses(monkeypatch,
            AssistantMessage(content=[ToolCall("fetch", "web_fetch", {"url": f"http://public.example:{port}/page"})], stop_reason="tool_use"),
            AssistantMessage(content=[TextContent("Done")]),
        )
        worker = threading.Thread(target=s.prompt, args=("Read the page",))
        worker.start()
        try:
            assert ready.wait(2)
            if case.startswith("cancel"):
                before = time.monotonic()
                s.main.agent.signal.set()
                worker.join(0.8)
                assert not worker.is_alive(), "Cancellation must not wait for a stalled HTTP response"
                assert time.monotonic() - before < 1
            else:
                worker.join(2)
                assert not worker.is_alive()
            result = tool_results(s)[-1]
            assert result.is_error is (case not in {"plain", "gzip"}), result.text()
            if case in {"plain", "gzip"}:
                assert "42" in result.text()
            if case.startswith("deadline"):
                assert english("tools.fetch.timeout") in result.text()
                if case == "deadline-mid-body":
                    assert "timed out before a complete page" in result.text()
                    assert "public.example" not in result.text()
            assert seen == [("/page", f"public.example:{port}", None)]
        finally:
            release.set()
            worker.join(3)


def test_web_fetch_deflate_multi_address_fallback_and_html_tables(make_session, monkeypatch):
    html = (
        "<html><head><title>Spec</title></head><body>"
        "<nav><a href='/x'>Menu</a>"  # intentionally unclosed <nav>
        "<main><table><tr><th>Name</th><th>Value</th></tr>"
        "<tr><td>alpha</td><td><code>42</code></td></tr></table>"
        "<a href='https://example.org/empty'>   </a>"
        "<a href='https://example.org/ok'>Docs</a></main></body></html>"
    )
    body = zlib.compress(html.encode("utf-8"))
    attempts: list[str] = []

    class Handler(FixtureHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Encoding", "deflate")
            self.end_headers()
            self.wfile.write(body)

    original_connect = socket.create_connection

    def connect(address, *args, **kwargs):
        host, port = address
        attempts.append(host)
        if host == "2606:2800:220:1:248:1893:25c8:1946":
            raise OSError("IPv6 unreachable")
        assert host == "93.184.216.34"
        return original_connect(("127.0.0.1", port), *args, **kwargs)

    with serve(Handler) as base:
        port = int(base.rsplit(":", 1)[1])
        monkeypatch.setattr(socket, "create_connection", connect)
        monkeypatch.setattr(
            web_fetch,
            "_addresses",
            lambda *args: ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"],
        )
        s = make_session(settings={"compaction": {"enabled": False}, "fetch": {"timeout": 5}})
        install_responses(
            monkeypatch,
            AssistantMessage(
                content=[ToolCall("fetch", "web_fetch", {"url": f"http://public.example:{port}/spec"})],
                stop_reason="tool_use",
            ),
            AssistantMessage(content=[TextContent("Done")]),
        )
        s.prompt("Read spec")
        result = tool_results(s)[-1]
        assert not result.is_error, result.text()
        payload = json.loads(result.text())
        content = payload["content"]
        assert "alpha" in content and "`42`" in content
        assert "alpha42" not in content
        assert "[](https://example.org/empty)" not in content
        assert "[Docs](https://example.org/ok)" in content
        assert attempts == ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"]


def test_http_read_timeout_redacts_transport_context_loopback(make_session, monkeypatch):
    from types import SimpleNamespace

    from tests.support.http import bypass_proxies, fake_api

    bypass_proxies(monkeypatch)
    monkeypatch.setattr(web_fetch, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(web_fetch, "_addresses", lambda *args: ["93.184.216.34"])
    original_connect = socket.create_connection

    with fake_api(content_type="text/plain", stall=True, stall_at="body", stall_timeout=2.0) as server:
        port = int(server["url"].rsplit(":", 1)[1])

        def connect(address, *args, **kwargs):
            assert address == ("93.184.216.34", port)
            return original_connect(("127.0.0.1", port), *args, **kwargs)

        monkeypatch.setattr(socket, "create_connection", connect)
        session = make_session(settings={"compaction": {"enabled": False}, "fetch": {"timeout": 0.1}})
        result = run_tool(session, "Read slow page", "web_fetch", {"url": f"http://public.example:{port}/secret-path"})
        assert result.is_error
        receipt = json.loads(result.text())
        assert "timed out before a complete page" in receipt["error"] and "(ReadTimeout)" in receipt["error"]
        assert "secret-path" not in result.text() and "93.184.216.34" not in result.text()
