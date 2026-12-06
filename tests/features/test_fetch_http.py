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
from tests.support.http import FixtureHandler, bypass_proxies, fake_api, serve


@pytest.fixture
def fetch_chunks(make_session, monkeypatch):
    bypass_proxies(monkeypatch)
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
    assert not result.is_error and result.content[1].text == payload.decode()


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
@pytest.mark.parametrize("size", ["encoded", "decoded"])
@pytest.mark.parametrize("excess", [0, 1])
def test_compressed_size_limits(fetch_chunks, encoding, size, excess):
    payload = b"A" * (256 if size == "decoded" else 1)
    body = gzip.compress(payload) if encoding == "gzip" else zlib.compress(payload)
    maximum = len(payload if size == "decoded" else body) - excess
    result = fetch_chunks(encoding, [body], maximum=maximum)
    assert result.is_error is bool(excess), result.text()
    if excess:
        receipt = json.loads(result.text())
        key = "tools.fetch.large" if size == "encoded" else "tools.fetch.large_decoded"
        assert receipt["error"] == english(key)
    else:
        assert result.content[1].text == payload.decode()


def test_deflate_bad_checksum(fetch_chunks):
    body = zlib.compress(b"Evidence: 42.")
    result = fetch_chunks("deflate", [body[:-1], bytes([body[-1] ^ 1])])
    assert result.is_error and json.loads(result.text())["error"]


@pytest.mark.parametrize("case", [
    "plain", "gzip", "bomb", "short-http-body", "cancel", "deadline", "cancel-mid-body", "deadline-mid-body",
])
def test_real_http_stream_boundaries(make_session, monkeypatch, case):
    bypass_proxies(monkeypatch)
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
            assert seen == [("/page", f"public.example:{port}", None)]
        finally:
            release.set()
            worker.join(3)


def test_http_proxy_redirect_and_no_proxy(make_session, monkeypatch):
    bypass_proxies(monkeypatch)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "direct.example")
    url = "http://public.example/page"
    dns, connections = [], []
    fake_ip = "198.18.2.29"
    monkeypatch.setattr(web_fetch, "_addresses", lambda host, *_: dns.append(host) or [fake_ip])
    connect = socket.create_connection

    with fake_api(status=302, response_headers={"Location": "http://169.254.169.254/"}) as origin:
        port = int(origin["url"].rsplit(":", 1)[1])
        redirect = f"http://direct.example:{port}/next"
        with fake_api(status=302, response_headers={"Location": redirect}) as proxy:
            monkeypatch.setenv("HTTP_PROXY", proxy["url"])
            proxy_port = int(proxy["url"].rsplit(":", 1)[1])

            def local_connect(address, *args, **kwargs):
                assert address in {("127.0.0.1", proxy_port), (fake_ip, port)}
                connections.append(address)
                return connect(("127.0.0.1", address[1]), *args, **kwargs)

            monkeypatch.setattr(socket, "create_connection", local_connect)
            result = run_tool(make_session(), "Read the page", "web_fetch", {"url": url})
            assert result.is_error and json.loads(result.text())["error"] == english("tools.fetch.public_only")
            assert dns == ["direct.example"] and connections == [("127.0.0.1", proxy_port), (fake_ip, port)]
            proxied, = proxy["requests"]
            direct, = origin["requests"]
            assert proxied["path"] == url and proxied["headers"]["host"] == "public.example"
            assert direct["path"] == "/next" and direct["headers"]["host"] == f"direct.example:{port}"


def test_web_fetch_deflate_multi_address_fallback_and_html_tables(make_session, monkeypatch):
    bypass_proxies(monkeypatch)
    html = (
        "<html><head><title>Spec</title></head><body>"
        "<nav><a href='/x'>Menu</a>"  # intentionally unclosed <nav>
        "<main><table><tr><th>Name</th><th>Value</th></tr>"
        "<tr><td>alpha</td><td><code>42</code></td></tr></table>"
        "<a href='https://example.org/empty'>   </a>"
        "<a href='https://example.org/ok'>Docs</a></main></body></html>"
    )
    body = zlib.compress(html.encode("utf-8"))
    attempts: list[tuple[str, float]] = []

    class Handler(FixtureHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Encoding", "deflate")
            self.end_headers()
            self.wfile.write(body)

    original_connect = socket.create_connection

    def connect(address, timeout=None, *args, **kwargs):
        host, port = address
        attempts.append((host, timeout))
        if host == "2606:2800:220:1:248:1893:25c8:1946":
            raise OSError("IPv6 unreachable")
        assert host == "93.184.216.34"
        return original_connect(("127.0.0.1", port), timeout, *args, **kwargs)

    with serve(Handler) as base:
        port = int(base.rsplit(":", 1)[1])
        monkeypatch.setattr(socket, "create_connection", connect)
        monkeypatch.setattr(
            web_fetch,
            "_addresses",
            lambda *args: ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"],
        )
        s = make_session(settings={"compaction": {"enabled": False}, "fetch": {"timeout": 20}})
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
        content = result.content[1].text
        assert "alpha" in content and "`42`" in content
        assert "alpha42" not in content
        assert "[](https://example.org/empty)" not in content
        assert "[Docs](https://example.org/ok)" in content
        assert [host for host, _ in attempts] == ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"]
        assert attempts[0][1] <= 5.0 and attempts[1][1] > attempts[0][1]
