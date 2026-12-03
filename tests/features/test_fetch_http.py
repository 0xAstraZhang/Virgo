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


@pytest.mark.parametrize("layout", ["whole", "members", "across-members", "bytewise"])
def test_chunked_gzip_members(fetch_chunks, layout):
    members = [gzip.compress(part, mtime=0) for part in (b"Evidence: ", b"", b"42.")]
    body = b"".join(members)
    boundary = len(members[0])
    chunks = {
        "whole": [body],
        "members": members,
        "across-members": [body[:boundary - 1], body[boundary - 1:boundary + 1], body[boundary + 1:]],
        "bytewise": [body[i:i + 1] for i in range(len(body))],
    }[layout]
    result = fetch_chunks("gzip", chunks)
    assert not result.is_error, result.text()
    assert json.loads(result.text())["content"] == "Evidence: 42."


@pytest.mark.parametrize("wbits", [zlib.MAX_WBITS, -zlib.MAX_WBITS], ids=["zlib", "raw"])
@pytest.mark.parametrize("layout", ["whole", "first-byte", "bytewise"])
def test_chunked_deflate(fetch_chunks, wbits, layout):
    payload = b"Evidence: 42."
    body = zlib.compress(payload, wbits=wbits)
    chunks = {
        "whole": [body],
        "first-byte": [body[:1], body[1:]],
        "bytewise": [body[i:i + 1] for i in range(len(body))],
    }[layout]
    result = fetch_chunks("deflate", chunks)
    assert not result.is_error, result.text()
    assert json.loads(result.text())["content"] == payload.decode()


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
def test_raw_deflate_with_zlib_like_header(fetch_chunks, bytewise):
    # A stored block containing "X", followed by a final empty block. Its
    # alignment padding and length happen to form a valid zlib header (78 01).
    body = bytes.fromhex("78 01 00 fe ff 58 03 00")
    assert zlib.decompress(body, -zlib.MAX_WBITS) == b"X"
    chunks = [bytes([byte]) for byte in body] if bytewise else [body]
    result = fetch_chunks("deflate", chunks)
    assert not result.is_error, result.text()
    assert json.loads(result.text())["content"] == "X"


@pytest.mark.parametrize("size", ["encoded", "decoded"])
@pytest.mark.parametrize("excess", [0, 1])
def test_gzip_member_size_limits(fetch_chunks, size, excess):
    parts = [b"A", b"B"] if size == "encoded" else [b"A" * 128, b"B" * 128]
    members = [gzip.compress(part, mtime=0) for part in parts]
    limit = sum(map(len, members if size == "encoded" else parts)) - excess
    result = fetch_chunks("gzip", members, maximum=limit)
    assert result.is_error is bool(excess), result.text()
    receipt = json.loads(result.text())
    if excess:
        key = "tools.fetch.large" if size == "encoded" else "tools.fetch.large_decoded"
        assert receipt["error"] == english(key)
    else:
        assert receipt["content"] == b"".join(parts).decode()


@pytest.mark.parametrize("damage", ["partial-header", "partial-trailer", "bad-crc", "junk"])
def test_invalid_later_gzip_member(fetch_chunks, damage):
    member = gzip.compress(b"second", mtime=0)
    tail = {
        "partial-header": member[:1],
        "partial-trailer": member[:-1],
        "bad-crc": member[:-8] + bytes([member[-8] ^ 1]) + member[-7:],
        "junk": b"junk",
    }[damage]
    result = fetch_chunks("gzip", [gzip.compress(b"first", mtime=0), tail])
    assert result.is_error and json.loads(result.text())["error"]


@pytest.mark.parametrize("wbits", [zlib.MAX_WBITS, -zlib.MAX_WBITS], ids=["zlib", "raw"])
@pytest.mark.parametrize("damage", ["short-header", "truncated", "trailing"])
def test_invalid_chunked_deflate(fetch_chunks, wbits, damage):
    body = zlib.compress(b"Evidence: 42.", wbits=wbits)
    chunks = {
        "short-header": [body[:1]],
        "truncated": [body[:1], body[1:-1]],
        "trailing": [body[:1], body[1:], b"junk"],
    }[damage]
    result = fetch_chunks("deflate", chunks)
    assert result.is_error and json.loads(result.text())["error"] == english("tools.fetch.incomplete")


@pytest.mark.parametrize("wbits", [zlib.MAX_WBITS, -zlib.MAX_WBITS], ids=["zlib", "raw"])
def test_deflate_decoded_limit(fetch_chunks, wbits):
    body = zlib.compress(b"X" * 129, wbits=wbits)
    result = fetch_chunks("deflate", [body], maximum=128)
    assert result.is_error and json.loads(result.text())["error"] == english("tools.fetch.large_decoded")


def test_deflate_bad_checksum(fetch_chunks):
    body = zlib.compress(b"Evidence: 42.")
    result = fetch_chunks("deflate", [body[:-1], bytes([body[-1] ^ 1])])
    assert result.is_error and json.loads(result.text())["error"]


@pytest.mark.parametrize("case", [
    "plain", "gzip", "bomb", "truncated", "cancel", "deadline", "cancel-between-members", "deadline-between-members",
])
def test_real_http_stream_boundaries(make_session, monkeypatch, case):
    ready, release = threading.Event(), threading.Event()
    between_members = case.endswith("-between-members")
    body = gzip.compress(b"Evidence: 42.\n" * (5000 if case == "bomb" else 1)) if case in {"gzip", "bomb", "truncated"} else b"Evidence: 42."
    if case == "truncated":
        body = gzip.compress(b"Evidence: 42.")[:-5]
    seen = []

    class Handler(FixtureHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("host"), self.headers.get("authorization")))
            if not between_members:
                ready.set()
            if case in {"cancel", "deadline"}:
                release.wait(2)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            if case in {"gzip", "bomb", "truncated"} or between_members:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            try:
                if between_members:
                    self.wfile.write(gzip.compress(b"first"))
                    ready.set()
                    release.wait(3)
                    self.wfile.write(gzip.compress(b"second"))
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
