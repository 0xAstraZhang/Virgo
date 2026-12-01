"""Actual streamed HTTP, with a test-only socket mapping from a public IP to loopback."""

import gzip
import socket
import threading
import time

import pytest

from virgo.ai.types import AssistantMessage, TextContent, ToolCall
from virgo.tools import web_fetch

from tests.support.harness import install_responses, tool_results
from tests.support.http import FixtureHandler, serve


@pytest.mark.parametrize("case", ["plain", "gzip", "bomb", "truncated", "cancel", "deadline"])
def test_real_http_stream_boundaries(make_session, monkeypatch, case):
    ready, release = threading.Event(), threading.Event()
    body = gzip.compress(b"Evidence: 42.\n" * (5000 if case == "bomb" else 1)) if case in {"gzip", "bomb", "truncated"} else b"Evidence: 42."
    if case == "truncated":
        body = gzip.compress(b"Evidence: 42.")[:-5]
    seen = []

    class Handler(FixtureHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("host"), self.headers.get("authorization")))
            ready.set()
            if case in {"cancel", "deadline"}:
                release.wait(2)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            if case in {"gzip", "bomb", "truncated"}:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            try:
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
        s = make_session(settings={"compaction": {"enabled": False}, "fetch": {"maxBytes": 1024, "timeout": 0.2 if case == "deadline" else 5}})
        install_responses(monkeypatch,
            AssistantMessage(content=[ToolCall("fetch", "web_fetch", {"url": f"http://public.example:{port}/page"})], stop_reason="tool_use"),
            AssistantMessage(content=[TextContent("Done")]),
        )
        worker = threading.Thread(target=s.prompt, args=("Read the page",))
        worker.start()
        try:
            assert ready.wait(2)
            if case == "cancel":
                before = time.monotonic()
                s.main.agent.signal.set()
                worker.join(0.8)
                assert not worker.is_alive(), "Cancellation must not wait for stalled HTTP headers"
                assert time.monotonic() - before < 1
            else:
                worker.join(2)
                assert not worker.is_alive()
            result = tool_results(s)[-1]
            assert result.is_error is (case not in {"plain", "gzip"}), result.text()
            if case in {"plain", "gzip"}:
                assert "42" in result.text()
            assert seen == [("/page", f"public.example:{port}", None)]
        finally:
            release.set()
            worker.join(3)


def test_web_fetch_deflate_multi_address_fallback_and_html_tables(make_session, monkeypatch):
    import json
    import zlib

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
