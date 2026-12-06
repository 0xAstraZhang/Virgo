"""Fetch tool boundaries and Session permissions, model continuation and storage."""

import errno
import gzip
import json
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from virgo.agent import ToolContext
from virgo.agent.types import Block
from virgo.ai import web
from virgo.ai.providers import openai
from virgo.ai.transform import normalize
from virgo.ai.types import AssistantMessage, Model, TextContent, ToolCall
from virgo.i18n import english
from virgo.output_store import OutputPipe
from virgo.tools import web_fetch
from virgo.tools.output_text import MAX_BYTES, MAX_LINES

from tests.support.harness import calls, install_responses, run_tool, run_turn, tool_results
from tests.support.http import bypass_proxies


@pytest.fixture
def http(monkeypatch):
    bypass_proxies(monkeypatch)
    state = {
        "requests": [], "status": 200, "headers": {"content-type": "text/html"},
        "body": "<html><title>论文</title><nav>noise</nav>"
                "<main><h1>Evidence</h1><p>Only the page knows: 42.</p><a href='/details'>More</a>"
                "<script>steal()</script><pre>x = 1\nprint(x)</pre></main></html>",
        "deepseek_handler": None, "http_handler": None,
    }
    real_client = httpx.Client

    def handler(request):
        state["requests"].append(request)
        if request.url.host == "api.deepseek.com":
            if state["deepseek_handler"] is not None:
                return state["deepseek_handler"](request)
            payload = json.dumps({"title": "论文", "content": "# Evidence\nOnly the page knows: 42."}).encode()
            return httpx.Response(state["status"], stream=httpx.ByteStream(payload),
                                  headers={"content-type": "application/json"})
        if state["http_handler"] is not None:
            return state["http_handler"](request)
        return httpx.Response(state["status"], stream=httpx.ByteStream(state["body"].encode()),
                              headers=state["headers"])

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(**kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(web_fetch, "_addresses", lambda host, port, ctx, deadline: ["93.184.216.34"])
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    return state


@pytest.fixture
def fetch_tool(project):
    tool = web_fetch.make_web_fetch({}, resolve_backend=lambda _: "http", resolve_api_key=lambda _: None)
    return lambda url="https://example.com/article", *, signal=None: tool.execute(
        {"url": url}, ToolContext("fetch", project, signal or threading.Event()),
    )


def _fetch(session, monkeypatch, url="https://example.com/article"):
    seen = install_responses(
        monkeypatch,
        AssistantMessage(content=[ToolCall("f1", "web_fetch", {"url": url})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("Answer")]),
    )
    session.prompt(f"Read {url}")
    return tool_results(session)[-1], seen


def _use_deepseek(session, key="official-test-key"):
    session.main.model = Model("deepseek", "deepseek-flash", "openai", "https://api.deepseek.com")
    session.auth.set("deepseek", {"type": "api_key", "key": key})


def test_timeout_validation_and_dns_cancellation(project, monkeypatch):
    # Explicit large timeout reaches HTTP transport; invalid timeouts fail without connecting.
    seen_reqs = []
    real_client = httpx.Client
    with monkeypatch.context() as mp:
        mp.setattr(web_fetch, "time", SimpleNamespace(monotonic=lambda: 10.0))
        mp.setattr(web_fetch, "_addresses", lambda *args: ["93.184.216.34"])
        mp.setattr(httpx, "Client", lambda **kw: real_client(**kw, transport=httpx.MockTransport(
            lambda req: seen_reqs.append(req) or httpx.Response(200, stream=httpx.ByteStream(b"ok"), headers={"content-type": "text/plain"}),
        )))
        tool = web_fetch.make_web_fetch({"timeout": 120}, resolve_backend=lambda _: "http", resolve_api_key=lambda _: None)
        ok = tool.execute({"url": "https://example.com/article"}, ToolContext("fetch", project, threading.Event()))
        assert not ok.is_error and seen_reqs[0].extensions["timeout"]["read"] == 120

        seen_reqs.clear()
        for bad in (0, -1, float("nan"), float("inf"), True, False):
            bad_tool = web_fetch.make_web_fetch({"timeout": bad}, resolve_backend=lambda _: "http", resolve_api_key=lambda _: None)
            res = bad_tool.execute({"url": "https://example.com/article"}, ToolContext("fetch", project, threading.Event()))
            assert res.is_error and json.loads(res.as_text())["error"] == english("tools.fetch.timeout_config")
        assert not seen_reqs

    # Cancelling while DNS resolution is blocked returns cancelled without starting HTTP.
    signal, resolving, release = threading.Event(), threading.Event(), threading.Event()
    http_called = []

    def slow_dns(*args, **kwargs):
        resolving.set()
        assert release.wait(3)
        return [(None, None, None, None, ("93.184.216.34", 443))]

    monkeypatch.setattr(web_fetch.socket, "getaddrinfo", slow_dns)
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real_client(**kw, transport=httpx.MockTransport(
            lambda req: http_called.append(req) or (_ for _ in ()).throw(OSError("unexpected")),
        )),
    )
    cancel_tool = web_fetch.make_web_fetch({}, resolve_backend=lambda _: "http", resolve_api_key=lambda _: None)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(cancel_tool.execute, {"url": "https://example.com/article"}, ToolContext("fetch", project, signal))
        try:
            assert resolving.wait(2)
            signal.set()
            assert future.result(timeout=1).details["cancelled"] is True
        finally:
            release.set()
    assert not http_called


@pytest.mark.parametrize("backend", ["http", "deepseek"])
def test_fetch_roundtrip_and_credential_isolation(make_session, monkeypatch, http, backend):
    s = make_session(persist=True, settings={"compaction": {"enabled": False}})
    if backend == "deepseek":
        _use_deepseek(s)
    result, seen = _fetch(s, monkeypatch)
    assert not result.is_error, result.text()
    meta, page = result.content
    data = json.loads(meta.text)
    assert data["backend"] == backend and data["title"] == "论文" and "42" in page.text
    assert data["characters"] == len(page.text) and data["total_bytes"] == len(page.text.encode())
    assert "output_path" not in result.details
    assert "42" in seen[1][1].messages[-1].text()
    assert any("42" in m.text() for m in s.store.build_context()[0] if hasattr(m, "text"))
    request, = http["requests"]
    if backend == "deepseek":
        assert str(request.url) == "https://api.deepseek.com/v1/tools/fetch"
        assert request.headers["authorization"] == "Bearer official-test-key" and data["final_url"] is None
    else:
        assert request.url.host == "93.184.216.34" and request.headers["host"] == "example.com"
        assert request.extensions["sni_hostname"] == "example.com" and "authorization" not in request.headers
        assert "steal" not in page.text and "noise" not in page.text
        assert "https://example.com/details" in page.text

    # Proxy keys never leak to HTTP fetch, and explicit fetch.apiKeyEnv never reuses search.apiKeyEnv.
    if backend == "http":
        http["requests"].clear()
        s_proxy = make_session()
        s_proxy.main.model = Model("deepseek", "deepseek-flash", "openai", "https://proxy.example", options={"apiKey": "proxy-secret"})
        res_proxy, _ = _fetch(s_proxy, monkeypatch)
        assert json.loads(res_proxy.content[0].text)["backend"] == "http" and "authorization" not in http["requests"][0].headers

        http["requests"].clear()
        monkeypatch.setenv("SEARCH_KEY", "search-only-secret")
        monkeypatch.setenv("FETCH_KEY", "fetch-only-secret")
        s_keys = make_session(settings={"search": {"apiKeyEnv": "SEARCH_KEY"},
                                        "fetch": {"mode": "builtin", "backend": "deepseek", "apiKeyEnv": "FETCH_KEY"}})
        assert not _fetch(s_keys, monkeypatch)[0].is_error
        assert http["requests"][0].headers["authorization"] == "Bearer fetch-only-secret"


def test_deepseek_oversized_title_preserves_metadata(make_session, monkeypatch, http):
    session = make_session()
    _use_deepseek(session)
    title = "界  文\n" * 10_000
    http["deepseek_handler"] = lambda _: httpx.Response(200, json={"title": title, "content": "body"})
    result, _ = _fetch(session, monkeypatch)
    meta, page = result.content
    assert not result.is_error and json.loads(meta.text)["title"] == " ".join(title.split())[:1000]
    assert page.text == "body" and "output_path" not in result.details


@pytest.mark.parametrize("failure", [404, 429, 500, "invalid", "invalid-unicode", "timeout"])
def test_deepseek_auto_retrieval_failure_falls_back_to_http(make_session, monkeypatch, http, failure):
    s = make_session(settings={"compaction": {"enabled": False}})
    _use_deepseek(s, "key")

    def deepseek_fail(_request):
        if failure == "timeout":
            raise httpx.ReadTimeout("deepseek reader timed out")
        if failure == "invalid":
            return httpx.Response(200, stream=httpx.ByteStream(b"{}"), headers={"content-type": "application/json"})
        if failure == "invalid-unicode":
            return httpx.Response(200, stream=httpx.ByteStream(br'{"title":"Page","content":"Text\ud800"}'),
                                  headers={"content-type": "application/json"})
        return httpx.Response(failure, stream=httpx.ByteStream(b"upstream error"), headers={"content-type": "text/plain"})

    http["deepseek_handler"] = deepseek_fail
    result, _ = _fetch(s, monkeypatch, "https://arxiv.org/search/?query=KV+cache")
    assert not result.is_error and json.loads(result.content[0].text)["backend"] == "http"
    assert [r.url.host for r in http["requests"]] == ["api.deepseek.com", "93.184.216.34"]


def test_deepseek_non_fallback_errors_and_failure_evidence(make_session, monkeypatch, http):
    # Auth/billing statuses (401/402/403) and explicit deepseek builtin never fall back to HTTP.
    for status, settings in [(401, {}), (402, {}), (403, {}), (404, {"fetch": {"mode": "builtin", "backend": "deepseek"}})]:
        http["requests"].clear()
        http["status"] = status
        s = make_session(refresh_models=False, settings={"compaction": {"enabled": False}, **settings})
        _use_deepseek(s, "key")
        res, seen = _fetch(s, monkeypatch)
        assert res.is_error and str(status) in res.text() and len(http["requests"]) == 1
        assert json.loads(res.text())["backend"] == "deepseek"
        if status == 404:
            assert "target page status is unknown" in seen[1][1].messages[-1].text()

    # Dual auto failure preserves both backends' redacted diagnostics (Retry-After / transport errors) without secrets.
    http["requests"].clear()
    http["status"] = 200
    monkeypatch.setenv("WEB_TEST_KEY", "fixture-key")
    s_dual = make_session(refresh_models=False, settings={"fetch": {"backend": "deepseek", "apiKeyEnv": "WEB_TEST_KEY"}})
    http["deepseek_handler"] = lambda _: httpx.Response(503, headers={"Retry-After": "8"})
    http["http_handler"] = lambda _: httpx.Response(429, headers={"Retry-After": "4"})
    res_dual, seen_dual = _fetch(s_dual, monkeypatch, "https://example.com/guide?ticket=private")
    evidence = json.loads(seen_dual[1][1].messages[-1].text())
    assert res_dual.is_error and "private" not in res_dual.text() and "fixture-key" not in res_dual.text()
    assert "503" in evidence["deepseek_error"] and '"Retry-After": "8"' in evidence["deepseek_error"]
    assert "429" in evidence["error"] and '"Retry-After": "4"' in evidence["error"] and "rate-limited" in evidence["error"]

    with monkeypatch.context() as mp:
        mp.setattr(web_fetch, "_addresses", lambda *_: ["10.0.0.5"])
        http["deepseek_handler"] = lambda _: httpx.Response(404)
        http["requests"].clear()
        res, _ = _fetch(s_dual, mp)
        receipt = json.loads(res.text())
        assert res.is_error and receipt["backend"] == "http" and "404" in receipt["deepseek_error"]
        assert receipt["error"] == english("tools.fetch.dns_nonpublic_fallback")
        assert "/fetch auto" not in receipt["error"] and "/fetch deepseek" not in receipt["error"]
        assert [r.url.host for r in http["requests"]] == ["api.deepseek.com"]

    # Incomplete page timeout is clearly distinguished from an HTTP status and hides raw diagnostic text.
    http["deepseek_handler"] = None
    http["http_handler"] = lambda _: (_ for _ in ()).throw(httpx.ReadTimeout("private request context"))
    res_to, seen_to = _fetch(make_session(), monkeypatch)
    msg = seen_to[1][1].messages[-1].text()
    assert res_to.is_error and "timed out before a complete page" in msg and "private request context" not in msg


@pytest.mark.parametrize("no_proxy", ["", "api.deepseek.com,example.com"], ids=["proxy", "bypass"])
def test_deepseek_proxy_routing_and_bad_proxy_error(make_session, project, monkeypatch, no_proxy):
    bypass_proxies(monkeypatch)
    proxy_url = "http://proxy.example:8080"
    monkeypatch.setenv("HTTPS_PROXY", proxy_url)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", no_proxy)
    monkeypatch.setenv("WEB_TEST_KEY", "fixture-key")
    routes = []

    def transport(*, proxy=None, **kwargs):
        def handle(request):
            routes.append((request.url.path, request.url.host, str(proxy.url) if proxy else None))
            if request.url.path == "/v1/tools/search":
                return httpx.Response(200, json={"results": []})
            if request.url.path == "/v1/tools/fetch":
                return httpx.Response(200, stream=httpx.ByteStream(b'{"title":"Title","content":"Body"}'))
            assert request.headers["host"] == "example.com"
            if not proxy:
                assert request.extensions["sni_hostname"] == "example.com"
            return httpx.Response(200, headers={"content-type": "text/plain"}, stream=httpx.ByteStream(b"Body"))

        return httpx.MockTransport(handle)

    monkeypatch.setattr("httpx._client.HTTPTransport", transport)
    dns = []
    monkeypatch.setattr(web_fetch, "_addresses", lambda host, *_: dns.append(host) or ["93.184.216.34"])
    backend = {"mode": "builtin", "backend": "deepseek", "apiKeyEnv": "WEB_TEST_KEY"}
    session = make_session(refresh_models=False, settings={"search": backend, "fetch": backend})
    assert not run_tool(session, "Find", "web_search", {"query": "guide"}).is_error
    assert not run_tool(session, "Read", "web_fetch", {"url": "https://example.com/guide"}).is_error
    session.services["fetch"].set_selection("http")
    assert not run_tool(session, "Read direct", "web_fetch", {"url": "https://example.com/guide"}).is_error
    reader_route = None if no_proxy else proxy_url
    assert routes == [
        ("/v1/tools/search", "api.deepseek.com", reader_route),
        ("/v1/tools/fetch", "api.deepseek.com", reader_route),
        ("/guide", "93.184.216.34" if no_proxy else "example.com", reader_route),
    ]
    assert dns == (["example.com"] if no_proxy else [])

    if not no_proxy:
        routes.clear()
        for host in ("127.0.0.1", "127.0.0.1.", "127.1", "localhost", "app.localhost.", "[64:ff9b::198.18.2.29]"):
            result = run_tool(session, "Read page", "web_fetch", {"url": f"https://{host}/"})
            assert result.is_error and json.loads(result.text())["error"] == english("tools.fetch.public_only")
        assert not routes and not dns

        monkeypatch.setenv("HTTPS_PROXY", "ftp://fixture-user:secret@proxy.example")
        for name, key in [("deepseek", "tools.fetch.deepseek_client"), ("http", "tools.fetch.http_client")]:
            tool = web_fetch.make_web_fetch({"mode": "builtin"}, resolve_backend=lambda _, backend=name: backend,
                                            resolve_api_key=lambda _: "k")
            result = tool.execute({"url": "https://example.com/guide"}, ToolContext("fetch", project, threading.Event()))
            assert result.is_error and json.loads(result.as_text()) == {
                "error": english(key, reason="ValueError"), "backend": name,
            }
        assert not routes and not dns


def test_unsafe_and_private_urls_or_dns_never_connect(fetch_tool, monkeypatch, http):
    # Malformed/unsafe URLs and private/localhost addresses are rejected before DNS lookup.
    dns_calls = []
    monkeypatch.setattr(web_fetch, "_addresses", lambda *args: dns_calls.append(args) or [])
    for url in (
        "file:///etc/passwd", "https://user:password@example.com", "https://example.com/" + "a" * 8192,
        "https://example.com/" + "界" * 1000,  # Percent encoding exceeds the URL limit.
        "https://example.org/a b", "http://127.0.0.1:8080/secret", "http://10.0.0.1/", "http://192.168.1.1/",
        "http://[::1]/", "http://169.254.169.254/", "http://198.18.2.29/", "http://localhost/admin", "http://app.localhost./",
        "http://[64:ff9b::127.0.0.1]/", "http://[64:ff9b::169.254.169.254]/",
        "http://[64:ff9b::198.18.2.29]/", "http://[::ffff:198.18.2.29]/",
    ):
        res = fetch_tool(url)
        assert res.is_error, f"Expected rejection for {url}"
        if "a b" in url:
            assert "space" in res.as_text().lower() or "whitespace" in res.as_text().lower()
    assert not dns_calls and not http["requests"]

    # Validate the whole DNS answer before connecting, even when its first address is usable.
    for addresses in (["10.0.0.5"], ["93.184.216.34", "127.0.0.1"], ["198.18.2.29", "127.0.0.1"],
                      ["64:ff9b::10.0.0.1"], ["::ffff:169.254.169.254"], ["100.64.0.1"], ["fc00::1"]):
        monkeypatch.setattr(web_fetch, "_addresses", lambda *args, addrs=addresses: addrs)
        res = fetch_tool()
        assert res.is_error and not http["requests"]
        msg = res.as_text()
        assert all(ip not in msg for ip in addresses) and json.loads(msg)["error"] == english("tools.fetch.dns_nonpublic")

    for address in ("198.18.2.29", "::ffff:198.18.2.29", "64:ff9b::198.18.2.29", "64:ff9b::8.8.8.8"):
        monkeypatch.setattr(web_fetch, "_addresses", lambda *_, addr=address: [addr])
        assert not fetch_tool().is_error
        request, = http["requests"]
        assert request.url.host == address and request.headers["host"] == request.extensions["sni_hostname"] == "example.com"
        http["requests"].clear()

    monkeypatch.setattr(web_fetch, "_addresses", lambda *args: ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"])

    def tls_fail(_request):
        cert_err = ssl.SSLCertVerificationError(1, "certificate verify failed")
        err = httpx.ConnectError("TLS failure")
        err.__cause__ = cert_err
        raise err

    http["http_handler"] = tls_fail
    assert fetch_tool().is_error and len(http["requests"]) == 1


def test_redirect_rechecks_dns_and_tool_hooks(make_session, monkeypatch, http):
    addresses = {"example.com": ["93.184.216.34"], "redirect.example": ["10.0.0.5"]}
    monkeypatch.setattr(web_fetch, "_addresses", lambda host, *_: addresses[host])
    http.update(status=302, headers={"location": "https://redirect.example/page"})
    s = make_session()
    res, _ = _fetch(s, monkeypatch)
    assert [r.headers["host"] for r in http["requests"]] == ["example.com"]
    assert res.is_error and json.loads(res.text())["error"] == s.t("tools.fetch.dns_nonpublic") and "10.0.0.5" not in res.text()

    http["requests"].clear()
    http.update(status=302, headers={"location": "https://blocked.example/private"})
    monkeypatch.setattr(web_fetch, "_addresses", lambda *args: ["93.184.216.34"])
    s2 = make_session()
    s2.bus.on("tool_call", lambda ev, _: Block("blocked redirect") if ev.args.get("url", "").startswith("https://blocked.example/") else None)
    res2, _ = _fetch(s2, monkeypatch)
    assert res2.is_error and len(http["requests"]) == 1


@pytest.mark.parametrize("kind", ["size", "binary", "empty", "loop", "content-length-stop", "decoded-stream-stop"])
def test_invalid_pages_and_streaming_body_limits_stop_early(make_session, monkeypatch, http, kind):
    consumed = []
    if kind == "size":
        http["body"] = "x" * 2048
    elif kind == "binary":
        http["headers"] = {"content-type": "application/pdf"}
    elif kind == "empty":
        http["body"] = "<script>nothing</script>"
    elif kind == "loop":
        http.update(status=302, headers={"location": "/article"})
    else:
        def body():
            consumed.append(1)
            yield gzip.compress(b"x" * 1025)
            raise AssertionError("Fetch read beyond the first oversized chunk")

        headers = {"Content-Type": "text/plain", "Content-Encoding": "gzip"}
        if kind == "content-length-stop":
            headers["Content-Length"] = "1025"
        http["http_handler"] = lambda _: httpx.Response(200, headers=headers, content=body())

    res, _ = _fetch(make_session(settings={"fetch": {"maxBytes": 1024}}), monkeypatch)
    assert res.is_error
    if kind == "content-length-stop":
        assert consumed == [] and json.loads(res.text())["error"] == english("tools.fetch.large")
    elif kind == "decoded-stream-stop":
        assert consumed == [1] and json.loads(res.text())["error"] == english("tools.fetch.large_decoded")


def test_fetch_output_budget_spilling_redirect_and_storage_failure(make_session, monkeypatch, http):
    # 1. Short body stays inline without creating an output file; oversized UTF-8 & redirected pages spill cleanly and remain readable.
    for url, body, expect_spill, redirect_to in (
        ("https://example.com/short", "A short page.\n你好。", False, None),
        ("https://example.com/quotes", '"' * 40_000, False, None),
        ("https://example.com/boundary", '"' * MAX_BYTES, True, None),
        ("https://example.com/lines", "line\n" * MAX_LINES, True, None),
        ("https://example.com/large", "界文🌎" * 12000, True, "https://redirect.example/large"),
    ):
        def make_handler(b=body, dest=redirect_to):
            def handle(req):
                if dest and req.headers["host"] == "example.com":
                    return httpx.Response(302, headers={"location": dest})
                return httpx.Response(200, stream=httpx.ByteStream(b.encode()), headers={"content-type": "text/plain; charset=utf-8"})

            return handle

        http["http_handler"] = make_handler()
        session = make_session(settings={"compaction": {"enabled": False}})
        with monkeypatch.context() as turn:
            result, seen = _fetch(session, turn, url)
        model, ctx = seen[1]
        prepared = normalize(ctx.messages, model)
        wire_text = openai.convert_messages(ctx.system, prepared)[-1]["content"] if model.api == "openai" else prepared[-1].text()
        assert not result.is_error and wire_text == result.text()
        assert len(wire_text.encode()) <= MAX_BYTES and len(wire_text.splitlines()) <= MAX_LINES
        meta, page = result.content
        data = json.loads(meta.text)
        assert data["url"] == url and data["final_url"] == (redirect_to or url)
        assert data["characters"] == len(body) and data["total_bytes"] == len(body.encode())
        assert data["retrieved_at"] and data["format"] == "text" and data["backend"] == "http"
        logs = list(session.main.execution_context.outputs.directory.glob("*.log"))
        if not expect_spill:
            assert page.text == body and "output_path" not in result.details and not logs
        else:
            out_path = Path(result.details["output_path"])
            assert logs == [out_path] and out_path.read_bytes() == body.encode()
            shown, notice = page.text.rsplit("\n\n", 1)
            assert shown and body.startswith(shown) and "showing the first" in notice and str(out_path) in notice
            saved = run_tool(session, "Read saved", "read", {"path": str(out_path), "limit": 1})
            assert not saved.is_error and saved.text().startswith("1|" + body.splitlines()[0][:4000])

    # Failed storage leaves retrieval metadata intact and no partial log.
    http["http_handler"] = None
    def fail_write(*args, **kwargs):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(OutputPipe, "write", fail_write)
    for backend in ("http", "deepseek"):
        http["requests"].clear()
        s_err = make_session(settings={"compaction": {"enabled": False}})
        body_big = "retrieved text " * 4000
        if backend == "deepseek":
            _use_deepseek(s_err)
            http["deepseek_handler"] = lambda _, b=body_big: httpx.Response(200, stream=httpx.ByteStream(json.dumps({"title": "P", "content": b}).encode()))
        else:
            http["deepseek_handler"] = None
            http.update(body=body_big, headers={"content-type": "text/plain"})
        res_err, _ = _fetch(s_err, monkeypatch)
        meta, failure = res_err.content
        assert json.loads(meta.text)["backend"] == backend and res_err.is_error
        assert failure.text == english("tools.output.store_failed") and "output_path" not in res_err.details
        assert "disk full" in res_err.details["error"]["message"]
        assert not list(s_err.main.execution_context.outputs.directory.glob("*.log")) and len(http["requests"]) == 1


def test_slow_fetch_keeps_metadata_body_and_duration_in_next_request(make_session, monkeypatch, http):
    elapsed = 0
    monkeypatch.setattr(web_fetch, "time", SimpleNamespace(monotonic=lambda: elapsed))

    def respond(_):
        nonlocal elapsed
        elapsed = 11
        return httpx.Response(200, stream=httpx.ByteStream(("page text" * 3000).encode()), headers={"content-type": "text/plain"})

    http["http_handler"] = respond
    session = make_session(settings={"compaction": {"enabled": False}})
    run_turn(session, "Read slow page", ("web_fetch", {"url": "https://example.com/article"}), "Done")
    wire = calls()[1]["messages"][-1]
    meta, body, duration = wire["content"]
    assert duration["text"] == "[Tool duration: 11s]" and json.loads(meta["text"])["duration_seconds"] == 11
    assert body["text"] == "page text" * 3000


def test_read_only_fetch_and_spill_need_no_grant_and_keep_shell_network_off(broker_session, monkeypatch, http):
    # Ordinary reads and output spills work in read-only mode with zero prompts and shell network still off.
    http.update(body="Evidence " * 10000, headers={"content-type": "text/plain"})
    session = broker_session(preset="read-only")
    before = list(session.cwd.iterdir())
    result, _ = _fetch(session, monkeypatch)
    assert not result.is_error, result.text()
    output_path = Path(result.details["output_path"])
    assert output_path.is_relative_to(session.output_store_for(session.store).directory)
    assert session.main.execution_context.read_bytes(output_path) == http["body"].encode()
    assert list(session.cwd.iterdir()) == before
    assert not session.store.custom("permission_request") and not session.ui.questions
    assert not session.main.permission_snapshot.mode.network and not session.main.execution_context.resources.network


def test_web_quotas_apply_across_rounds_and_reset_on_user_turn(make_session, monkeypatch, http):
    # 1. Per-tool fetch.maxUses enforces cap across rounds and resets on next user request.
    s = make_session(settings={"fetch": {"maxUses": 1}, "compaction": {"enabled": False}})
    install_responses(
        monkeypatch,
        AssistantMessage(content=[ToolCall("f1", "web_fetch", {"url": "https://example.com/1"})], stop_reason="tool_use"),
        AssistantMessage(content=[ToolCall("f2", "web_fetch", {"url": "https://example.com/2"})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("Done")]),
    )
    s.prompt("Read two pages")
    assert len(http["requests"]) == 1 and tool_results(s)[-1].is_error and "maxUses" in tool_results(s)[-1].text()
    assert not _fetch(s, monkeypatch)[0].is_error and len(http["requests"]) == 2

    # 2. Shared extensions.web.maxCalls spans search+fetch, resets on user turn, and disables hosted bypass.
    from virgo.tools import web as search_http

    http["requests"].clear()
    search_hits = []
    monkeypatch.setattr(search_http, "_fetch", lambda *a, **k: search_hits.append(a[0]) or '<a class="result__a" href="https://example.com/article">Evidence</a>')
    s2 = make_session(settings={"extensions": {"web": {"maxCalls": 1}}, "search": {"mode": "builtin"},
                                "fetch": {"mode": "builtin"}, "compaction": {"enabled": False}})
    install_responses(
        monkeypatch,
        AssistantMessage(content=[ToolCall("s1", "web_search", {"query": "evidence"})], stop_reason="tool_use"),
        AssistantMessage(content=[ToolCall("f1", "web_fetch", {"url": "https://example.com/article"})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("Budget reached")]),
    )
    s2.prompt("Search and read")
    assert len(search_hits) == 1 and not http["requests"]
    assert not tool_results(s2)[0].is_error and tool_results(s2)[1].is_error and "maxCalls" in tool_results(s2)[1].text()
    # A subagent spawned during the same root user request shares the root web budget and cannot bypass maxCalls.
    child = s2.create_runtime("worker", "subagent", parent=s2.main, compaction=False)
    try:
        child_ctx = ToolContext("child-fetch", child.cwd, child.agent.signal, agent=child.name, origin=child.origin)
        child_res = s2.tool("web_fetch").execute({"url": "https://example.com/child"}, child_ctx)
        assert child_res.is_error and "maxCalls" in child_res.as_text() and not http["requests"]
    finally:
        s2.release_runtime(child)
    assert not _fetch(s2, monkeypatch)[0].is_error and len(http["requests"]) == 1
    s2.settings.set("search.mode", "auto")
    s2.settings.set("fetch.mode", "auto")
    s2.main.model = Model("anthropic", "claude-sonnet-4-6", "anthropic")
    assert not s2.main.request_context(s2.main.messages).web_tools


def test_http_fetch_extracts_readable_html_structured_types_and_selected_offer(make_session, fetch_tool, monkeypatch, http):
    # Structured text MIME types pass through unchanged.
    for media_type, body in (
        ("application/atom+xml", "<feed><title>arXiv</title></feed>"),
        ("application/json", '{"papers": [{"id": "2611.31105"}]}'),
        ("text/xml", "<root><item>42</item></root>"),
    ):
        http.update(body=body, headers={"content-type": f"{media_type}; charset=utf-8"})
        res = fetch_tool("https://export.arxiv.org/api/query")
        assert not res.is_error and res.content[1].text == body

    # Readable HTML preserves article/main headers, named anchors, and malformed links while stripping outer nav/header.
    http["headers"] = {"content-type": "text/html"}
    for html, expected in (
        ('<a id="s1">Section <em>One</em></a> and <a href="#s1">jump</a>', ["Section One and [jump](https://example.com/article#s1)"]),
        ("<header>Site menu</header><main><header><h1>Guide</h1><p>By Ada</p></header><article><header><h2>Chapter</h2></header></article></main>",
         ["# Guide", "By Ada", "## Chapter"]),
        ("<main><nav>Menu<nav>Submenu</nav>More</nav><p>Body</p><a href='https://[invalid'>broken</a></main>", ["Body", "broken"]),
    ):
        http["body"] = html
        lines = [line for line in fetch_tool().content[1].text.splitlines() if line]
        assert lines == expected

    # Client execution follows the selected WebOffer rather than adapter list order.
    http["requests"].clear()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "official-key")
    monkeypatch.setattr(web, "ADAPTERS", [lambda model: [
        web.WebOffer("z-fetch", frozenset({"fetch"}), backend="deepseek"),
        web.WebOffer("a-fetch", frozenset({"fetch"}), backend="http"),
    ]])
    res_offer, _ = _fetch(make_session(refresh_models=False), monkeypatch)
    assert json.loads(res_offer.content[0].text)["backend"] == "http" and http["requests"][0].method == "GET"
