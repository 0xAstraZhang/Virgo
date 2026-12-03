"""Fetch tool boundaries and Session permissions, model continuation and storage."""

import errno
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from virgo.agent import ToolContext
from virgo.ai import web
from virgo.ai.providers import openai
from virgo.ai.transform import normalize
from virgo.ai.types import AssistantMessage, Model, TextContent, ToolCall
from virgo.i18n import english
from virgo.output_store import OutputPipe
from virgo.tools import web_fetch

from tests.support.harness import calls, install_responses, run_tool, run_turn, tool_reply, tool_results
from tests.support.http import bypass_proxies


@pytest.fixture
def http(monkeypatch):
    state = {"requests": [], "status": 200, "body": "<html><title>论文</title><nav>noise</nav>"
             "<main><h1>Evidence</h1><p>Only the page knows: 42.</p><a href='/details'>More</a>"
             "<script>steal()</script><pre>x = 1\nprint(x)</pre></main></html>", "headers": {"content-type": "text/html"},
             "deepseek_handler": None, "http_handler": None}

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

    monkeypatch.setattr(httpx, "Client",
                        lambda **kw: real_client(**kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(web_fetch, "_addresses", lambda host, port, ctx, deadline: ["93.184.216.34"])
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    return state


@pytest.fixture
def fetch_tool(project):
    tool = web_fetch.make_web_fetch({}, resolve_backend=lambda _: "http", resolve_api_key=lambda _: None)

    def execute(url="https://example.com/article", *, signal=None):
        context = ToolContext("fetch", project, signal or threading.Event())
        return tool.execute({"url": url}, context)

    return execute


def test_cancel_while_dns_is_pending_skips_http(fetch_tool, monkeypatch):
    signal, resolving, release, finished = (threading.Event() for _ in range(4))
    original = web_fetch._http

    def resolve(*args, **kwargs):
        resolving.set()
        assert release.wait(3)
        return [(None, None, None, None, ("93.184.216.34", 443))]

    def retrieve(*args):
        try:
            return original(*args)
        finally:
            finished.set()

    send = Mock(side_effect=OSError("Unexpected HTTP connection"))
    client = httpx.Client(transport=httpx.MockTransport(send))
    monkeypatch.setattr(web_fetch.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(web_fetch, "_http", retrieve)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    with ThreadPoolExecutor() as pool:
        result = pool.submit(fetch_tool, signal=signal)
        try:
            assert resolving.wait(2)
            signal.set()
            assert result.result(timeout=1).details["cancelled"] is True
        finally:
            release.set()
    assert finished.wait(1)
    client.close()
    send.assert_not_called()


def fetch(s, monkeypatch, url="https://example.com/article"):
    seen = install_responses(monkeypatch,
        AssistantMessage(content=[ToolCall("f1", "web_fetch", {"url": url})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("Answer")]),
    )
    s.prompt(f"Read {url}")
    return tool_results(s)[-1], seen


@pytest.mark.parametrize("backend", ["http", "deepseek"])
def test_fetch_result_reaches_model_and_persisted_history(make_session, monkeypatch, http, backend):
    s = make_session(persist=True, settings={"compaction": {"enabled": False}})
    if backend == "deepseek":
        s.main.model = Model("deepseek", "deepseek-flash", "openai", "https://api.deepseek.com")
        s.auth.set("deepseek", {"type": "api_key", "key": "official-test-key"})
    result, seen = fetch(s, monkeypatch)
    assert not result.is_error, result.text()
    data = json.loads(result.text())
    assert data["backend"] == backend and "42" in data["content"]
    assert data["title"] == "论文" and not data["truncated"]
    assert "42" in seen[1][1].messages[-1].text()
    assert any("42" in m.text() for m in s.store.build_context()[0] if hasattr(m, "text"))
    request, = http["requests"]
    if backend == "deepseek":
        assert str(request.url) == "https://api.deepseek.com/v1/tools/fetch"
        assert json.loads(request.content) == {"url": "https://example.com/article"}
        assert request.headers["authorization"] == "Bearer official-test-key"
        assert data["final_url"] is None
    else:
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "example.com"
        assert request.extensions["sni_hostname"] == "example.com"
        assert "authorization" not in request.headers
        assert "steal" not in data["content"] and "noise" not in data["content"]
        assert "https://example.com/details" in data["content"]


@pytest.mark.parametrize("status", [401, 402, 403])
def test_deepseek_errors_are_not_capability_fallbacks(make_session, monkeypatch, http, status):
    s = make_session(settings={"compaction": {"enabled": False}})
    s.main.model = Model("deepseek", "deepseek-flash", "openai", "https://api.deepseek.com")
    s.auth.set("deepseek", {"type": "api_key", "key": "key"})
    http["status"] = status
    result, _ = fetch(s, monkeypatch)
    assert result.is_error and str(status) in result.text()
    assert len(http["requests"]) == 1


@pytest.mark.parametrize("failure", [404, 429, 500, "invalid", "invalid-unicode", "timeout"])
def test_deepseek_auto_retrieval_failure_falls_back_to_http(make_session, monkeypatch, http, failure):
    s = make_session(settings={"compaction": {"enabled": False}})
    s.main.model = Model("deepseek", "deepseek-flash", "openai", "https://api.deepseek.com")
    s.auth.set("deepseek", {"type": "api_key", "key": "key"})

    def deepseek_fail(_request):
        if failure == "timeout":
            raise httpx.ReadTimeout("deepseek reader timed out")
        if failure == "invalid":
            return httpx.Response(200, stream=httpx.ByteStream(b"{}"),
                                  headers={"content-type": "application/json"})
        if failure == "invalid-unicode":
            return httpx.Response(200, stream=httpx.ByteStream(br'{"title":"Page","content":"Text\ud800"}'),
                                  headers={"content-type": "application/json"})
        return httpx.Response(failure, stream=httpx.ByteStream(b"upstream error"),
                              headers={"content-type": "text/plain"})

    http["deepseek_handler"] = deepseek_fail
    result, _ = fetch(s, monkeypatch, "https://arxiv.org/search/?query=KV+cache&order=-announced_date_first")
    assert not result.is_error, result.text()
    data = json.loads(result.text())
    assert data["backend"] == "http"
    assert "42" in data["content"]
    assert [r.url.host for r in http["requests"]] == ["api.deepseek.com", "93.184.216.34"]


def test_deepseek_explicit_builtin_does_not_fallback_to_http(make_session, monkeypatch, http):
    s = make_session(settings={"compaction": {"enabled": False},
                               "fetch": {"mode": "builtin", "backend": "deepseek"}})
    s.main.model = Model("deepseek", "deepseek-flash", "openai", "https://api.deepseek.com")
    s.auth.set("deepseek", {"type": "api_key", "key": "key"})
    http["status"] = 404
    result, _ = fetch(s, monkeypatch)
    assert result.is_error and "404" in result.text()
    assert len(http["requests"]) == 1


@pytest.mark.parametrize("no_proxy", ["", "api.deepseek.com"], ids=["proxy", "bypass"])
def test_deepseek_search_and_fetch_proxy_routing(make_session, monkeypatch, no_proxy):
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
            assert request.headers["host"] == request.extensions["sni_hostname"] == "example.com"
            assert "authorization" not in request.headers
            return httpx.Response(200, headers={"content-type": "text/plain"}, stream=httpx.ByteStream(b"Body"))

        return httpx.MockTransport(handle)

    # Let HTTPX select its route from the environment, then serve it entirely in memory.
    monkeypatch.setattr("httpx._client.HTTPTransport", transport)
    monkeypatch.setattr(web_fetch, "_addresses", lambda *args: ["93.184.216.34"])
    backend = {"mode": "builtin", "backend": "deepseek", "apiKeyEnv": "WEB_TEST_KEY"}
    session = make_session(refresh_models=False, settings={"search": backend, "fetch": backend})
    assert not run_tool(session, "Find the guide", "web_search", {"query": "guide"}).is_error
    page = {"url": "https://example.com/guide"}
    assert not run_tool(session, "Read the guide", "web_fetch", page).is_error
    session.services["fetch"].set_selection("http")
    assert not run_tool(session, "Read the guide directly", "web_fetch", page).is_error
    reader_route = None if no_proxy else proxy_url
    assert routes == [
        ("/v1/tools/search", "api.deepseek.com", reader_route),
        ("/v1/tools/fetch", "api.deepseek.com", reader_route),
        ("/guide", "93.184.216.34", None),
    ]


def test_deepseek_proxy_configuration_error_is_actionable(project, monkeypatch):
    bypass_proxies(monkeypatch)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "ftp://fixture-user@proxy.example")
    reply = httpx.Response(200, stream=httpx.ByteStream(b'{"title":"Guide","content":"Body"}'))
    monkeypatch.setattr("httpx._client.HTTPTransport", lambda **kw: httpx.MockTransport(lambda _: reply))
    tool = web_fetch.make_web_fetch({"mode": "builtin"}, resolve_backend=lambda _: "deepseek",
                                    resolve_api_key=lambda _: "fixture-key")
    result = tool.execute({"url": "https://example.com/guide"}, ToolContext("fetch", project, threading.Event()))
    assert result.is_error
    error = json.loads(result.as_text())["error"]
    assert "proxy" in error.lower() and "fixture-user" not in error and "proxy.example" not in error


@pytest.mark.parametrize(("seconds", "reader_failure", "page_failure"), [
    (19, 503, 429), (19, "timeout", "connect"), (20, "timeout", None),
], ids=["statuses", "transport-errors", "deadline-exhausted"])
def test_auto_fetch_failure_evidence_and_deadline(make_session, monkeypatch, http, seconds, reader_failure, page_failure):
    elapsed = 0
    monkeypatch.setattr(web_fetch, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setenv("WEB_TEST_KEY", "fixture-key")
    session = make_session(refresh_models=False, settings={"fetch": {"backend": "deepseek", "apiKeyEnv": "WEB_TEST_KEY"}})

    def reader(_request):
        nonlocal elapsed
        elapsed += seconds
        if reader_failure == "timeout":
            raise httpx.ReadTimeout("private reader diagnostic")
        return httpx.Response(reader_failure, headers={"Retry-After": "8"})

    def page(request):
        assert request.extensions["timeout"]["read"] == 20 - seconds
        if page_failure == "connect":
            raise httpx.ConnectError("private page diagnostic")
        return httpx.Response(page_failure, headers={"Retry-After": "4"})

    http.update(deepseek_handler=reader, http_handler=page)
    result, seen = fetch(session, monkeypatch, "https://example.com/guide?ticket=private")
    assert result.is_error
    evidence = json.loads(seen[1][1].messages[-1].text())
    assert "private" not in result.text() and "fixture-key" not in result.text()
    if page_failure is None:
        assert len(http["requests"]) == 1
        assert evidence == {"error": english("tools.fetch.timeout")}
    else:
        assert [r.method for r in http["requests"]] == ["POST", "GET"]
        if reader_failure == "timeout":
            assert "ReadTimeout" in evidence["deepseek_error"]
            assert "ConnectError" in evidence["error"] and "check network" in evidence["error"]
        else:
            assert "503" in evidence["deepseek_error"] and '"Retry-After": "8"' in evidence["deepseek_error"]
            assert "429" in evidence["error"] and '"Retry-After": "4"' in evidence["error"]


@pytest.mark.parametrize(("media_type", "body"), [
    ("application/atom+xml", "<feed><title>arXiv Query</title></feed>"),
    ("application/xml", "<OAI-PMH><record>ok</record></OAI-PMH>"),
    ("text/xml", "<root><item>42</item></root>"),
    ("application/json", '{"papers": [{"id": "2611.31105"}]}'),
    ("application/ld+json", '{"@type": "ScholarlyArticle"}'),
])
def test_http_fetch_accepts_structured_text_types(fetch_tool, http, media_type, body):
    http.update(body=body, headers={"content-type": f"{media_type}; charset=utf-8"})
    result = fetch_tool("https://export.arxiv.org/api/query?search_query=all:kv")
    assert not result.is_error, result.as_text()
    data = json.loads(result.as_text())
    assert data["backend"] == "http"
    assert data["content"] == body


@pytest.mark.parametrize("url", ["file:///etc/passwd", "https://user:password@example.com", "https://127.0.0.1/", "https://[::1]/", "https://169.254.169.254/", "https://example.com/" + "a" * 8192])
def test_unsafe_urls_never_connect(fetch_tool, http, url):
    result = fetch_tool(url)
    assert result.is_error
    assert not http["requests"]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8080/secret", "http://10.0.0.1/", "http://192.168.1.1/",
    "http://[::1]/", "http://198.18.2.29/", "http://localhost/admin",
    "http://app.localhost/", "http://app.localhost./",
])
def test_private_ip_or_localhost_rejected_before_dns(fetch_tool, monkeypatch, http, url):
    resolve = Mock(return_value=[])
    monkeypatch.setattr(web_fetch, "_addresses", resolve)
    result = fetch_tool(url)
    resolve.assert_not_called()
    assert not http["requests"]
    assert result.is_error and json.loads(result.as_text())["error"] == english("tools.fetch.public_only")


@pytest.mark.parametrize("addresses", [["198.18.2.29"], ["10.0.0.5"], ["93.184.216.34", "127.0.0.1"]])
def test_private_dns_answer_never_connects(fetch_tool, monkeypatch, http, addresses):
    monkeypatch.setattr(web_fetch, "_addresses", lambda *args: addresses)
    result = fetch_tool()
    assert result.is_error and not http["requests"]
    message = result.as_text()
    assert all(address not in message for address in addresses)
    assert "non-public address" in message and "DNS" in message and "/fetch deepseek" in message
    assert json.loads(message)["error"] == english("tools.fetch.dns_nonpublic")


def test_redirect_to_hostname_with_private_dns_answer_stops_at_first_request(make_session, monkeypatch, http):
    addresses = {"example.com": ["93.184.216.34"], "redirect.example": ["10.0.0.5"]}
    monkeypatch.setattr(web_fetch, "_addresses", lambda host, *_: addresses[host])
    http.update(status=302, headers={"location": "https://redirect.example/page"})
    session = make_session()
    result, _ = fetch(session, monkeypatch)
    assert [request.headers["host"] for request in http["requests"]] == ["example.com"]
    assert result.is_error and json.loads(result.text())["error"] == session.t("tools.fetch.dns_nonpublic")
    assert "10.0.0.5" not in result.text()


def test_read_only_web_fetch_needs_no_grant_and_keeps_shell_network_off(broker_session, http):
    """An ordinary web read needs zero grants and leaves Shell network disabled."""

    args = {"url": "https://example.com/article"}
    session = broker_session(("web_fetch", args), ("web_fetch", args),
                             "done", preset="read-only", first_prompt="Read the selected article twice")
    results = tool_results(session)
    assert len(results) == 2 and all(not result.is_error for result in results)
    assert len(http["requests"]) == 2
    assert not session.store.custom("permission_request") and not session.ui.questions
    assert not session.main.permission_snapshot.mode.network
    assert not session.main.execution_context.resources.network


def test_redirect_rechecks_permission(make_session, monkeypatch, http):
    s = make_session()
    from virgo.agent.types import Block
    s.bus.on("tool_call", lambda event, _: Block("blocked redirect") if event.args.get("url", "").startswith("https://blocked.example/") else None)
    http.update(status=302, headers={"location": "https://blocked.example/private"})
    result, _ = fetch(s, monkeypatch)
    assert result.is_error and len(http["requests"]) == 1


@pytest.mark.parametrize("kind", ["size", "binary", "empty", "loop"])
def test_invalid_page_cannot_be_reported_as_success(make_session, monkeypatch, http, kind):
    s = make_session(settings={"fetch": {"maxBytes": 1024}})
    if kind == "size":
        http["body"] = "x" * 2048
    elif kind == "binary":
        http["headers"] = {"content-type": "application/pdf"}
    elif kind == "empty":
        http["body"] = "<script>nothing</script>"
    else:
        http.update(status=302, headers={"location": "/article"})
    result, _ = fetch(s, monkeypatch)
    assert result.is_error


def test_large_text_is_saved_with_explicit_truncation(make_session, monkeypatch, http):
    http.update(body="界文🌎" * 12000, headers={"content-type": "text/plain; charset=utf-8"})
    s = make_session()
    with monkeypatch.context() as first_turn:
        result, _ = fetch(s, first_turn)
    assert not result.is_error
    data = json.loads(result.text())
    assert data["truncated"]
    record = s.main.execution_context.outputs.lookup(data["output_id"])
    assert record._path.read_text() == http["body"]
    offset = data["next_offset"]
    assert offset == len(data["content"].encode())
    run_turn(s, "continue reading", tool_reply("read_output", {"output_id": data["output_id"], "byte_offset": offset}), "done")
    remaining = tool_results(s)[-1].content[-1].text
    assert remaining and http["body"].startswith(data["content"] + remaining)


@pytest.mark.parametrize("backend", ["http", "deepseek"])
def test_fetch_reports_storage_failure_after_one_retrieval(make_session, monkeypatch, http, backend):
    session = make_session(settings={"compaction": {"enabled": False}})
    body = "retrieved text " * 4000
    if backend == "deepseek":
        session.main.model = Model("deepseek", "deepseek-flash", "openai", "https://api.deepseek.com")
        session.auth.set("deepseek", {"type": "api_key", "key": "official-test-key"})
        payload = json.dumps({"title": "Page", "content": body}).encode()
        http["deepseek_handler"] = lambda _: httpx.Response(200, stream=httpx.ByteStream(payload))
    else:
        http.update(body=body, headers={"content-type": "text/plain"})

    monkeypatch.setattr(OutputPipe, "write", Mock(side_effect=OSError(errno.ENOSPC, "disk full")))
    data, result, create = _bounded_fetch(session, monkeypatch)

    assert result.is_error and result.details["backend"] == backend
    assert "retrieved" in data["error"].lower() and "save the full" in data["error"].lower()
    assert "ENOSPC" in data["error"]
    assert "output_id" not in data and "next_offset" not in data and "output_id" not in result.details
    create.assert_called_once_with("web-fetch")
    assert not list(session.main.execution_context.outputs.directory.glob("*.log"))
    request, = http["requests"]
    assert request.method == ("POST" if backend == "deepseek" else "GET")


@pytest.mark.parametrize(("body", "truncated"), [
    pytest.param("A short page.\n你好。", False, id="short"),
    pytest.param("x" * (32 * 1024), False, id="exact-preview-target"),
    pytest.param('"' * 30000, True, id="json-escape-expansion"),
    pytest.param("界文🌎" * 12000, True, id="utf8-offset"),
    pytest.param("x\u2028y\u2029z\x85w\u2028" * 500, False, id="unicode-lines"),
    pytest.param("x\u2028" * 2001, False, id="unicode-lines-beyond-preview-line-limit"),
    pytest.param("x\u2028" * 8000, True, id="unicode-line-escape-expansion"),
])
def test_provider_fetch_json_fits_budget_and_reads_full_body(make_session, monkeypatch, http, body, truncated):
    http.update(body=body, headers={"content-type": "text/plain; charset=utf-8"})
    session = make_session(settings={"compaction": {"enabled": False}})
    data, result, create = _bounded_fetch(session, monkeypatch)
    assert not result.is_error
    assert data["truncated"] is truncated
    if truncated:
        _assert_resumable_fetch(session, monkeypatch, data, result.details, body)
        create.assert_called_once_with("web-fetch")
    else:
        assert data["content"] == body
        assert "output_id" not in data and "output_id" not in result.details
        create.assert_not_called()


@pytest.mark.parametrize("case", [
    "long-title", "body-reduced-before-title", "line-reduced-before-title", "fits-unescaped", "url-does-not-fit",
])
def test_provider_deepseek_fetch_handles_oversized_metadata(make_session, monkeypatch, http, case):
    session = make_session(settings={"compaction": {"enabled": False}})
    session.main.model = Model("deepseek", "deepseek-flash", "openai", "https://api.deepseek.com")
    session.auth.set("deepseek", {"type": "api_key", "key": "official-test-key"})
    url = "https://example.com/" + ("🌎" * 5000 if case == "url-does-not-fit" else "article")
    body = "x\u2028" * 1900 if case == "fits-unescaped" else "文🌎" * 1000
    title = '"界' * {"body-reduced-before-title": 9500, "fits-unescaped": 8500}.get(case, 40000)
    if case == "line-reduced-before-title":
        title = "x" * 42000 + "\u2028" * 1800
        body = "x\u2028" * 500
    payload = json.dumps({"title": title, "content": body}, ensure_ascii=False).encode()
    http["deepseek_handler"] = lambda _: httpx.Response(200, stream=httpx.ByteStream(payload))

    data, result, create = _bounded_fetch(session, monkeypatch, url)
    if case == "url-does-not-fit":
        assert result.is_error and data["error"]
        assert "url" not in data and "final_url" not in data
        assert data["next_offset"] == 0
        _assert_resumable_fetch(session, monkeypatch, data, result.details, body)
        create.assert_called_once_with("web-fetch")
    elif case in {"body-reduced-before-title", "line-reduced-before-title"}:
        assert not result.is_error and data["truncated"] and data["title"] == title
        assert "title_truncated" not in data
        _assert_resumable_fetch(session, monkeypatch, data, result.details, body)
        create.assert_called_once_with("web-fetch")
    elif case == "fits-unescaped":
        assert not result.is_error and data["url"] == url and data["title"] == title
        assert not data["truncated"] and data["content"] == body
        create.assert_not_called()
    else:
        assert not result.is_error and data["url"] == url
        assert data["title_truncated"] is True and title.startswith(data["title"])
        assert not data["truncated"] and data["content"] == body
        create.assert_not_called()


def test_provider_http_fetch_preserves_both_long_urls(make_session, monkeypatch, http):
    url = "https://example.com/" + "a" * 8000
    final_url = "https://redirect.example/" + "b" * 8000
    body = '"' * 30000

    def redirect(request):
        if request.headers["host"] == "example.com":
            return httpx.Response(302, headers={"location": final_url})
        return httpx.Response(200, stream=httpx.ByteStream(body.encode()), headers={"content-type": "text/plain"})

    http["http_handler"] = redirect
    session = make_session(settings={"compaction": {"enabled": False}})
    data, result, create = _bounded_fetch(session, monkeypatch, url)
    assert not result.is_error and data["truncated"]
    assert (data["url"], data["final_url"]) == (url, final_url)
    _assert_resumable_fetch(session, monkeypatch, data, result.details, body)
    create.assert_called_once_with("web-fetch")


def test_slow_fetch_keeps_bounded_json_and_duration_in_next_provider_request(make_session, monkeypatch, http):
    body = '"' * 30000
    elapsed = 0
    monkeypatch.setattr(web_fetch, "time", SimpleNamespace(monotonic=lambda: elapsed))

    def respond(_):
        nonlocal elapsed
        elapsed = 11
        return httpx.Response(200, stream=httpx.ByteStream(body.encode()), headers={"content-type": "text/plain"})

    http["http_handler"] = respond
    session = make_session(settings={"compaction": {"enabled": False}})
    run_turn(session, "Read the slow page", ("web_fetch", {"url": "https://example.com/article"}), "Done")
    wire = calls()[1]["messages"][-1]
    payload, duration = wire["content"]
    text = payload["text"]
    assert duration["text"] == "[Tool duration: 11s]"
    assert not wire["is_error"] and json.loads(text)["duration_seconds"] == 11
    assert len(text.encode()) <= 51200 and len(text.splitlines()) <= 2000


def _bounded_fetch(session, monkeypatch, url="https://example.com/article"):
    store = session.main.execution_context.outputs
    create = Mock(wraps=store.create)
    monkeypatch.setattr(store, "create", create)
    with monkeypatch.context() as first_turn:
        result, seen = fetch(session, first_turn, url)
    model, context = seen[1]
    prepared = normalize(context.messages, model)
    provider_result = prepared[-1]
    text = openai.convert_messages(context.system, prepared)[-1]["content"] if model.api == "openai" else provider_result.text()
    payload = result.text()
    suffix = "\n[Tool result: failed]" if result.is_error and model.api == "openai" else ""
    assert text == payload + suffix and provider_result.is_error is result.is_error
    assert len(payload.encode()) <= 51200 and len(payload.splitlines()) <= 2000
    return json.loads(payload), result, create


def _assert_resumable_fetch(session, monkeypatch, data, details, expected):
    output_id = data["output_id"]
    assert details["output_id"] == output_id
    offset = data["next_offset"]
    preview = data.get("content", "").encode()
    assert offset == len(preview)
    parts = [preview]
    while offset is not None:
        with monkeypatch.context() as next_turn:
            seen = install_responses(next_turn, AssistantMessage(
                content=[ToolCall(f"read-{offset}", "read_output", {"output_id": output_id, "byte_offset": offset})],
                stop_reason="tool_use",
            ), "Done")
            session.prompt("Continue reading")
        page = seen[1][1].messages[-1]
        assert not page.is_error and page.details["offset"] == offset
        parts.append(page.content[-1].text.encode())
        next_offset = page.details["next_offset"]
        assert next_offset is None or next_offset > offset
        offset = next_offset
    assert b"".join(parts) == expected.encode()



def test_read_only_web_spill_uses_private_workspace_output(broker_session, monkeypatch, http):
    http.update(body="Evidence " * 10000, headers={"content-type": "text/plain"})
    session = broker_session(preset="read-only")
    before = list(session.cwd.iterdir())
    result, _ = fetch(session, monkeypatch)
    assert not result.is_error, result.text()
    output_id = json.loads(result.text())["output_id"]
    record = session.main.execution_context.outputs.lookup(output_id)
    assert record._path.is_relative_to(session.paths.user)
    assert record._path.read_text() == http["body"]
    assert list(session.cwd.iterdir()) == before
    assert not session.ui.questions


def test_quota_applies_across_tool_rounds_and_resets_on_user_request(make_session, monkeypatch, http):
    s = make_session(settings={"fetch": {"maxUses": 1}, "compaction": {"enabled": False}})
    install_responses(monkeypatch,
        AssistantMessage(content=[ToolCall("f1", "web_fetch", {"url": "https://example.com/1"})], stop_reason="tool_use"),
        AssistantMessage(content=[ToolCall("f2", "web_fetch", {"url": "https://example.com/2"})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("Done")]),
    )
    s.prompt("Read two pages")
    assert len(http["requests"]) == 1
    assert tool_results(s)[-1].is_error and "maxUses" in tool_results(s)[-1].text()
    result, _ = fetch(s, monkeypatch)
    assert not result.is_error and len(http["requests"]) == 2


def test_proxy_key_is_never_sent_to_fetch_service(make_session, monkeypatch, http):
    s = make_session()
    s.main.model = Model("deepseek", "deepseek-flash", "openai", "https://proxy.example", options={"apiKey": "proxy-secret"})
    result, _ = fetch(s, monkeypatch)
    assert json.loads(result.text())["backend"] == "http"
    assert "authorization" not in http["requests"][0].headers


def test_fetch_key_setting_does_not_reuse_search_key(make_session, monkeypatch, http):
    monkeypatch.setenv("SEARCH_KEY", "search-only-secret")
    monkeypatch.setenv("FETCH_KEY", "fetch-only-secret")
    s = make_session(settings={"search": {"apiKeyEnv": "SEARCH_KEY"}, "fetch": {"mode": "builtin", "backend": "deepseek", "apiKeyEnv": "FETCH_KEY"}})
    result, _ = fetch(s, monkeypatch)
    assert not result.is_error
    assert http["requests"][0].headers["authorization"] == "Bearer fetch-only-secret"


def test_malformed_html_link_does_not_discard_readable_content(make_session, monkeypatch, http):
    http["body"] = '<title>Doc</title><main><p>Evidence 42.</p><a href="https://[invalid">broken</a></main>'
    result, _ = fetch(make_session(), monkeypatch)
    assert not result.is_error
    assert "42" in json.loads(result.text())["content"]


@pytest.mark.parametrize(("html", "lines"), [
    ('<a id="s1">Section <em>One</em></a> and <a href="#s1">jump</a>',
     ["Section One and [jump](https://example.com/article#s1)"]),
    ("<header>Site menu</header><main><header><h1>Guide</h1><p>By Ada</p></header>"
     "<article><header><h2>Chapter</h2></header></article></main><header>Site menu</header>",
     ["# Guide", "By Ada", "## Chapter"]),
    ("<main><nav>Menu<nav>Submenu</nav>More menu</nav><p>Body</p></main>", ["Body"]),
], ids=["named-anchor", "main-header", "nested-nav"])
def test_fetch_readable_html(fetch_tool, http, html, lines):
    http["body"] = html
    result = fetch_tool()
    assert not result.is_error
    content = json.loads(result.as_text())["content"]
    assert [line for line in content.splitlines() if line] == lines


def test_client_execution_uses_the_selected_offer_not_adapter_order(make_session, monkeypatch, http):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "official-key")
    monkeypatch.setattr(web, "ADAPTERS", [lambda model: [
        web.WebOffer("z-fetch", frozenset({"fetch"}), backend="deepseek"),
        web.WebOffer("a-fetch", frozenset({"fetch"}), backend="http"),
    ]])
    result, _ = fetch(make_session(refresh_models=False), monkeypatch)
    assert json.loads(result.text())["backend"] == "http"
    assert http["requests"][0].method == "GET"


def test_shared_web_budget_spans_search_and_fetch_and_resets_on_user_request(make_session, monkeypatch, http):
    """A shared cap must cover both client tools and cannot be bypassed by a hosted offer."""
    from virgo.tools import web as search_http

    requests = []

    def search_page(*args, **kwargs):
        requests.append(args[0])
        return '<a class="result__a" href="https://example.com/article">Evidence</a>'

    monkeypatch.setattr(search_http, "_fetch", search_page)
    session = make_session(settings={"extensions": {"web": {"maxCalls": 1}},
                                     "search": {"mode": "builtin"}, "fetch": {"mode": "builtin"},
                                     "compaction": {"enabled": False}})
    install_responses(monkeypatch,
        AssistantMessage(content=[ToolCall("s1", "web_search", {"query": "evidence"})], stop_reason="tool_use"),
        AssistantMessage(content=[ToolCall("f1", "web_fetch", {"url": "https://example.com/article"})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("Budget reached")]),
    )
    session.prompt("Search and read the page")
    assert len(requests) == 1 and not http["requests"]
    assert not tool_results(session)[0].is_error
    assert tool_results(session)[1].is_error and "maxCalls" in tool_results(session)[1].text()
    result, _ = fetch(session, monkeypatch)
    assert not result.is_error and len(http["requests"]) == 1
    session.settings.set("search.mode", "auto")
    session.settings.set("fetch.mode", "auto")
    session.main.model = Model("anthropic", "claude-sonnet-4-6", "anthropic")
    assert not session.main.request_context(session.main.messages).web_tools


@pytest.mark.parametrize(("backend", "status", "expected"), [
    ("deepseek", 404, "target page status is unknown"),
    ("http", 429, "rate-limited"),
])
def test_fetch_failure_identifies_evidence_in_next_model_request(make_session, monkeypatch, http, backend, status, expected):
    session = make_session(settings={"fetch": {"mode": "builtin", "backend": backend}})
    if backend == "deepseek":
        session.auth.set("deepseek", {"type": "api_key", "key": "official-test-key"})
        session.main.model = Model("deepseek", "deepseek-flash", "openai", "https://api.deepseek.com")
    http["status"] = status
    result, seen = fetch(session, monkeypatch)
    assert result.is_error
    assert expected in seen[1][1].messages[-1].text()
    assert len(http["requests"]) == 1


def test_timeout_distinguishes_incomplete_page_from_http_status(make_session, monkeypatch, http):
    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("private request context")

    monkeypatch.setattr(web_fetch, "_http", timeout)
    result, seen = fetch(make_session(), monkeypatch)
    evidence = seen[1][1].messages[-1].text()
    assert result.is_error and "timed out before a complete page" in evidence
    assert "private request context" not in evidence


def test_article_header_is_retained_and_url_character_errors_are_specific():
    from virgo.tools.web_fetch import FetchError, _Page, validate_url

    page = _Page("https://example.org/")
    page.feed("<header>site menu</header><article><header><h1>Primary title</h1></header><p>Body</p></article>")
    assert "Primary title" in "".join(page.parts) and "site menu" not in "".join(page.parts)
    with pytest.raises(FetchError, match="whitespace|space"):
        validate_url("https://example.org/a b")
