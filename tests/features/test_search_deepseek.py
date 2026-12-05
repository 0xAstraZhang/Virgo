"""Provider search routing exercises client tools with real session credentials."""

from __future__ import annotations

import json
import threading
from dataclasses import replace

import httpx
import pytest

from virgo.agent.types import ToolContext
from virgo.ai.types import AssistantMessage, Model, TextContent, ToolCall, ToolResultMessage, UserMessage
from virgo.harness.session import Runtime

from tests.support.harness import install_responses


@pytest.fixture(autouse=True)
def no_real_search_key(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)


@pytest.fixture
def search_http(monkeypatch):
    state = {"requests": [], "catalog_requests": [], "status": 200}
    original = httpx.Client

    def handler(request):
        if request.method == "GET" and request.url.path.endswith("/models"):
            state["catalog_requests"].append(request)
            return httpx.Response(200, json={"data": [{"id": "deepseek-flash", "context_window": 123456}]})
        state["requests"].append(request)
        if request.url.host == "api.deepseek.com":
            return httpx.Response(state["status"], json={"results": [
                {"title": "Python docs", "url": "https://docs.python.org/", "summary": "Documentation"},
            ]})
        assert request.url.host == "html.duckduckgo.com" and "authorization" not in request.headers
        return httpx.Response(200, text='<a class="result__a" href="https://python.org/">Python</a>')

    monkeypatch.setattr("httpx.Client", lambda **kw: original(**kw, transport=httpx.MockTransport(handler)))
    return state


def _execute_search(session, runtime=None):
    rt = runtime or session.main
    return session.tool("web_search").execute(
        {"query": "Python docs"}, ToolContext("search", rt.cwd, rt.agent.signal, rt.name, origin=rt.origin),
    )


def test_deepseek_official_alias_auth_and_key_rotation(make_session, search_http):
    # Official DeepSeek connection uses saved login and exposes 128-char client schema (not hosted web_tools).
    for mode in ("auto", "native"):
        search_http["requests"].clear()
        s = make_session(settings={"search": {"mode": mode}})
        s.set_model("deepseek/deepseek-flash")
        s.auth.set("deepseek", {"type": "api_key", "key": "saved-ds-key",
                                "connection": {"api": "openai", "baseUrl": "https://api.deepseek.com"}})
        ctx = s.main.request_context([])
        assert not ctx.web_tools and next(t for t in ctx.tools if t.name == "web_search").parameters["properties"]["query"]["maxLength"] == 128
        res = _execute_search(s)
        assert not res.is_error and json.loads(res.as_text())["backend"] == "deepseek"
        assert search_http["requests"][0].headers["authorization"] == "Bearer saved-ds-key" and "saved-ds-key" not in res.as_text()

    # Official alias reuses its own key and picks up key rotation dynamically.
    search_http["requests"].clear()
    s_alias = make_session(settings={"providers": {"ds-alias": {"api": "openai", "baseUrl": "https://api.deepseek.com/v1"}}})
    s_alias.set_model("ds-alias/deepseek-flash")
    s_alias.auth.set("ds-alias", {"type": "api_key", "key": "first-key"})
    s_alias.main.request_context([])
    assert not _execute_search(s_alias).is_error
    s_alias.auth.set("ds-alias", {"type": "api_key", "key": "second-key"})
    assert not _execute_search(s_alias).is_error
    assert [r.headers["authorization"] for r in search_http["requests"]] == ["Bearer first-key", "Bearer second-key"]


def test_deepseek_rejects_proxy_or_missing_credentials_and_honors_explicit_search_key(make_session, search_http, monkeypatch):
    # Proxy baseUrls fall back to DuckDuckGo in auto mode and reject explicit deepseek selection.
    for base_url in ("https://proxy.example/v1", "https://api.deepseek.com.evil.example",
                     "http://api.deepseek.com", "https://api.deepseek.com:8443", "https://api.deepseek.com/proxy"):
        s = make_session(settings={"providers": {"deepseek": {"baseUrl": base_url, "apiKey": "proxy-secret"}}})
        s.set_model("deepseek/deepseek-flash")
        assert not s.main.request_context([]).web_tools
        assert json.loads(_execute_search(s).as_text())["backend"] == "duckduckgo"
        with pytest.raises(ValueError, match="/login api deepseek"):
            s.services["search"].set_selection("deepseek")
    assert all(r.url.host == "html.duckduckgo.com" for r in search_http["requests"])

    # Missing credentials fall back in auto mode, fail in native mode; saved proxy auth never counts as official.
    s_missing = make_session()
    s_missing.set_model("deepseek/deepseek-flash")
    s_missing.main.request_context([])
    assert json.loads(_execute_search(s_missing).as_text())["backend"] == "duckduckgo"
    s_missing.settings.set("search.mode", "native")
    with pytest.raises(ValueError, match="/login api deepseek"):
        s_missing.main.request_context([])

    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key")
    s_saved_proxy = make_session()
    s_saved_proxy.auth.set("deepseek", {"type": "api_key", "key": "proxy-key",
                                        "connection": {"api": "openai", "baseUrl": "https://proxy.example"}})
    with pytest.raises(ValueError, match="/login api deepseek"):
        s_saved_proxy.services["search"].set_selection("deepseek")

    # nativeSearch=False disables DeepSeek search; explicit search.apiKeyEnv stays separate from proxy credentials.
    s_opt = make_session()
    s_opt.set_model("deepseek/deepseek-flash")
    s_opt.main.model.options["nativeSearch"] = False
    s_opt.main.request_context([])
    assert json.loads(_execute_search(s_opt).as_text())["backend"] == "duckduckgo"

    search_http["requests"].clear()
    monkeypatch.setenv("SEARCH_KEY", "official-search-key")
    s_key = make_session(settings={"search": {"apiKeyEnv": "SEARCH_KEY"},
                                   "providers": {"deepseek": {"baseUrl": "https://proxy.example", "apiKey": "proxy-key"}}})
    s_key.set_model("deepseek/deepseek-flash")
    s_key.services["search"].set_selection("deepseek")
    s_key.main.request_context([])
    assert not _execute_search(s_key).is_error
    assert search_http["requests"][0].headers["authorization"] == "Bearer official-search-key"


def test_explicit_backend_override_and_legacy_brave_key_isolation(make_session, search_http, monkeypatch):
    # Explicit search backend selection overrides hosted Anthropic search and switches back cleanly on auto.
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    s = make_session()
    s.model = s.main.model = Model("anthropic", "claude-sonnet-4-6", "anthropic")
    assert s.main.request_context([]).web_tools
    for selection in ("deepseek", "duckduckgo"):
        s.services["search"].set_selection(selection)
        assert not any(d.get("name") == "web_search" for d in s.main.request_context([]).web_tools)
        assert json.loads(_execute_search(s).as_text())["backend"] == selection
    s.services["search"].set_selection("auto")
    assert s.main.request_context([]).web_tools

    # Legacy brave apiKeyEnv is never reused for DeepSeek; /search ds requires official DeepSeek credentials.
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("OLD_SEARCH_KEY", "brave-secret")
    s_leg = make_session(settings={"search": {"mode": "builtin", "backend": "brave", "apiKeyEnv": "OLD_SEARCH_KEY"}})
    assert s_leg.services["search"].selection == "duckduckgo"
    s_leg.prompt("/search ds")
    assert s_leg.services["search"].selection == "duckduckgo" and "/login api deepseek" in s_leg.ui.text
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    s_leg.prompt("/search ds")
    assert s_leg.services["search"].selection == "deepseek" and not _execute_search(s_leg).is_error
    assert search_http["requests"][-1].headers["authorization"] == "Bearer ds-key"
    assert json.loads((s_leg.paths.private / "settings.json").read_text())["search"]["apiKeyEnv"] is None
    assert "brave-secret" not in s_leg.ui.text


@pytest.mark.parametrize("denied", [False, True], ids=["workspace-edit", "read-only"])
def test_startup_catalog_separation_and_read_only_deepseek_search(broker_session, search_http, monkeypatch, denied):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    session = broker_session(preset="read-only" if denied else "workspace-edit", settings={"compaction": {"enabled": False}})
    session.set_model("deepseek/deepseek-flash")
    assert session.models.refresh_done.wait(3)
    assert not search_http["requests"] and session.model.context_window == 123456
    install_responses(
        monkeypatch,
        AssistantMessage(content=[ToolCall("s", "web_search", {"query": "Python docs"})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("Handled")]),
    )
    session.prompt("Search for documentation")
    assert [str(r.url) for r in search_http["catalog_requests"]] == ["https://api.deepseek.com/models"]
    assert [str(r.url) for r in search_http["requests"]] == ["https://api.deepseek.com/v1/tools/search"]
    assert bool(session.main.permission_snapshot.mode.network) is (not denied) and not session.ui.questions
    assert not next(m for m in session.main.messages if isinstance(m, ToolResultMessage)).is_error


@pytest.mark.parametrize("status", [200, 401, 429, 503])
def test_deepseek_tool_loop_keeps_results_or_error_without_fallback(make_session, search_http, monkeypatch, status):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    session = make_session(settings={"compaction": {"enabled": False}})
    session.set_model("deepseek/deepseek-flash")
    search_http["status"] = status
    seen = install_responses(
        monkeypatch,
        AssistantMessage(content=[ToolCall("s", "web_search", {"query": "Python docs"})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("Handled")]),
    )
    session.prompt("Find Python docs")
    assert all(not ctx.web_tools for _, ctx in seen) and len(search_http["requests"]) == 1
    result = next(m for m in session.main.messages if isinstance(m, ToolResultMessage))
    assert result.is_error is (status != 200) and (status != 200 or "https://docs.python.org/" in result.text())


def test_interleaved_subagents_and_restricted_scopes_keep_independent_search_binding(make_session, search_http, monkeypatch):
    from virgo.harness import preferences

    catalog_ready, release_catalog = threading.Event(), threading.Event()
    orig_fetch = preferences.fetch_model_catalog
    monkeypatch.setattr(preferences, "fetch_model_catalog",
                        lambda m, s: (catalog_ready.set(), release_catalog.wait(3), orig_fetch(m, s))[2])
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    session = make_session()
    try:
        assert catalog_ready.wait(3)
        ds = session.resolve("deepseek/deepseek-flash")
        worker = Runtime(session, "researcher", "subagent", model=ds, compaction=False)
        worker.request_context([])
        session.main.request_context([])
        assert json.loads(_execute_search(session, worker).as_text())["backend"] == "deepseek"
        assert json.loads(_execute_search(session).as_text())["backend"] == "duckduckgo"
        session.main.request_context([], ds)
        release_catalog.set()
        assert session.models.refresh_done.wait(3)
        assert json.loads(_execute_search(session).as_text())["backend"] == "deepseek"
        session.set_model("faux/other")
        assert json.loads(_execute_search(session).as_text())["backend"] == "duckduckgo"
        assert next(t for t in worker.request_context([]).tools if t.name == "web_search").parameters["properties"]["query"]["maxLength"] == 128
        assert next(t for t in session.main.request_context([]).tools if t.name == "web_search").parameters["properties"]["query"]["maxLength"] == 2000

        # Restricted and custom-tool subagents keep their own scope.
        restricted = Runtime(session, "restricted", "subagent", model=ds, tools=[session.tool("read")], compaction=False)
        assert not restricted.request_context([UserMessage("Search")]).web_tools
        assert not any(t.name == "web_search" for t in restricted.request_context([UserMessage("Search")]).tools)
        custom = replace(session.tool("web_search"), description="Extension search", parameters={"type": "object"})
        custom_rt = Runtime(session, "custom", "subagent", model=ds, tools=[custom], compaction=False)
        assert custom_rt.request_context([]).tools[0].description == "Extension search"
    finally:
        release_catalog.set()
        assert session.models.refresh_done.wait(3)
