"""Exercise capability selection through real Session requests, independent of vendor names."""

from dataclasses import replace

import pytest

from virgo.ai import web
from virgo.ai.types import AssistantMessage, Model, TextContent, UserMessage
from virgo.extensions.web import GUIDANCE
from virgo.harness.session import Runtime

from tests.support.harness import install_responses, run_tool, run_turn


def _context(session, model):
    session.main.model = model
    session.main.messages.append(UserMessage("Read https://example.com/article and cite it."))
    return session.main.request_context(session.main.messages)


@pytest.mark.parametrize(("backend", "maximum"), [("duckduckgo", 2000), ("deepseek", 128)])
def test_client_search_advertises_and_enforces_query_and_result_limits(make_session, monkeypatch, backend, maximum):
    from virgo.ai.providers import faux

    searched = []

    def fetch(url, params, headers, timeout, ctx, *, json_body):
        searched.append((timeout, json_body or params))
        return '{"results": []}' if backend == "deepseek" else '<div class="no-results">No results found.</div>'

    monkeypatch.setenv("VIRGO_TEST_SEARCH_KEY", "test-key")
    monkeypatch.setattr("virgo.tools.web._fetch", fetch)
    session = make_session(settings={"search": {
        "mode": "builtin", "backend": backend, "apiKeyEnv": "VIRGO_TEST_SEARCH_KEY", "timeout": 90,
    }})
    sent = []
    run_turn(session, "Inspect search", lambda req: (
        sent.append(next(t.parameters for t in req.tools if t.name == "web_search")), faux.reply("done"),
    )[1])
    props = sent[0]["properties"]
    assert (props["query"]["minLength"], props["query"]["maxLength"]) == (1, maximum)
    assert (props["limit"]["minimum"], props["limit"]["maximum"]) == (1, 10)

    for query, limit in [("x", 1), ("界" * maximum, 10)]:
        res = run_tool(session, "Search", "web_search", {"query": query, "limit": limit})
        assert not res.is_error and searched[-1][0] == 90
    for query, limit in [("", 1), ("  ", 1), ("x" * (maximum + 1), 1), ("q", 0), ("q", 11)]:
        assert run_tool(session, "Search", "web_search", {"query": query, "limit": limit}).is_error
    assert len(searched) == 2


def test_bundled_hosted_offers_conflicts_and_subagent_isolation(make_session):
    # Bundled native search+fetch hides both client tools on OpenAI/Codex/xAI.
    for model in (
        Model("openai", "gpt-6-luna", "openai-responses"),
        Model("openai-codex", "gpt-6.1-terra", "openai-codex"),
        Model("xai", "grok-4.3", "openai-responses", "https://api.x.ai/v1"),
    ):
        ctx = _context(make_session(), model)
        assert [t["type"] for t in ctx.web_tools] == ["web_search"]
        assert not {"web_search", "web_fetch"} & {t.name for t in ctx.tools}

    # Any conflicting setting or nativeFetch=False removes the bundled offer cleanly.
    openai_model = Model("openai", "gpt-6-luna", "openai-responses")
    for settings, expect_fetch in (
        ({"search": {"mode": "off"}}, True),
        ({"fetch": {"mode": "off"}}, False),
        ({"fetch": {"mode": "builtin", "backend": "http"}}, True),
        ({"extensions": {"web": {"fetchEnabled": False}}}, False),
    ):
        ctx = _context(make_session(settings=settings), openai_model)
        assert ctx.web_tools == [] and ("web_fetch" in {t.name for t in ctx.tools}) is expect_fetch
    ctx_no_native = _context(make_session(), replace(openai_model, options={"nativeFetch": False}))
    assert not ctx_no_native.web_tools and {"web_search", "web_fetch"} <= {t.name for t in ctx_no_native.tools}

    # Explicit native mode fails closed on conflict; restricted subagent cannot inherit bundled search.
    s_conflict = make_session(settings={"search": {"mode": "off"}, "fetch": {"mode": "native"}})
    s_conflict.main.model = openai_model
    err = s_conflict.main.call_model([], s_conflict.main.agent.signal).result()
    assert err.stop_reason == "error" and "Native web fetch" in err.error_message

    s_sub = make_session()
    worker = Runtime(s_sub, "reader", "subagent", model=openai_model, tools=[s_sub.tool("web_fetch")], compaction=False)
    w_ctx = worker.request_context([UserMessage("Read a URL")])
    assert not w_ctx.web_tools and [t.name for t in w_ctx.tools] == ["web_fetch"]


@pytest.mark.parametrize("covers", [frozenset({"fetch"}), frozenset({"search", "fetch"}), frozenset({"search"})])
def test_unknown_vendor_adapts_without_planner_changes(make_session, monkeypatch, covers):
    offer = web.WebOffer("new-vendor-reader", covers, declaration={"type": "new_web_tool"})
    monkeypatch.setattr(web, "ADAPTERS", [lambda model: [offer]])
    ctx = _context(make_session(), Model("future-vendor", "future-model", "faux"))
    names = {t.name for t in ctx.tools}
    assert ctx.web_tools == [{"type": "new_web_tool"}]
    assert ("web_fetch" in names) is ("fetch" not in covers) and ("web_search" in names) is ("search" not in covers)


def test_combination_fallback_is_cached_and_invalidated_on_model_change(make_session, monkeypatch):
    s = make_session(settings={"compaction": {"enabled": False}})
    s.main.model = Model("openai", "gpt-6-luna", "openai-responses")
    seen = install_responses(
        monkeypatch,
        AssistantMessage(stop_reason="error", error_kind="search_unsupported", error_message="unsupported web_search"),
        AssistantMessage(content=[TextContent("Cannot read yet")]),
        AssistantMessage(content=[TextContent("Still available")]),
    )
    s.prompt("Read https://example.com")
    s.prompt("Continue")
    assert seen[0][1].web_tools
    assert all(not ctx.web_tools and {"web_fetch", "web_search"} <= {t.name for t in ctx.tools} for _, ctx in seen[1:])
    s.main.model = replace(s.main.model, id="gpt-6-astra")
    assert s.main.request_context([]).web_tools


def test_anthropic_independent_tools_fetch_command_and_web_guidance(make_session):
    # Anthropic exposes independent web_search/web_fetch declarations and respects per-capability off.
    s = make_session()
    ctx = _context(s, Model("anthropic", "claude-sonnet-4-6", "anthropic"))
    by_name = {d["name"]: d for d in ctx.web_tools}
    assert set(by_name) == {"web_search", "web_fetch"} and by_name["web_fetch"]["citations"] == {"enabled": True}
    assert GUIDANCE in ctx.system
    s.settings.set("fetch.mode", "off")
    assert [d["name"] for d in s.main.request_context([]).web_tools] == ["web_search"]

    # /fetch persists selection without adding chat history; guidance is omitted when both web tools are off.
    s_cmd = make_session(first_prompt="/fetch http")
    assert s_cmd.settings.get("fetch.mode") == "builtin" and s_cmd.settings.get("fetch.backend") == "http"
    assert not s_cmd.main.messages and GUIDANCE in s_cmd.main.request_context([]).system
    s_cmd.prompt("/fetch off")
    assert "web_fetch" not in {t.name for t in s_cmd.main.request_context([]).tools}
    s_cmd.settings.set("search.mode", "off")
    assert GUIDANCE not in s_cmd.main.request_context([]).system
    s_cmd.prompt("/fetch auto")
    assert "web_fetch" in {t.name for t in s_cmd.main.request_context([]).tools}


def test_explicit_max_uses_routing_fallback_toggle_and_native_fail_closed(make_session, monkeypatch):
    # 1. Unmapped maxUses falls back to client tools on bundled hosted models, toggles dynamically, and isolates gpt-4o search-only.
    codex = Model("openai-codex", "gpt-6.1-terra", "openai-codex")
    s = make_session()
    assert _context(s, codex).web_tools == [{"type": "web_search"}]
    s.settings.set("search.maxUses", 2)
    ctx_capped = s.main.request_context(s.main.messages)
    assert ctx_capped.web_tools == [] and {"web_search", "web_fetch"} <= {t.name for t in ctx_capped.tools}
    s.settings.set("search.maxUses", None)
    assert s.main.request_context(s.main.messages).web_tools == [{"type": "web_search"}]

    gpt4o = Model("openai", "gpt-4o", "openai-responses")
    ctx_fetch_cap = _context(make_session(settings={"fetch": {"maxUses": 1}}), gpt4o)
    assert ctx_fetch_cap.web_tools == [{"type": "web_search"}] and "web_fetch" in {t.name for t in ctx_fetch_cap.tools}
    ctx_search_cap = _context(make_session(settings={"search": {"maxUses": 2}}), gpt4o)
    assert ctx_search_cap.web_tools == [] and {"web_search", "web_fetch"} <= {t.name for t in ctx_search_cap.tools}

    # 2. Anthropic maps max_uses natively; explicit native mode on unmapped providers fails closed in English while /fetch localizes.
    s_anth = make_session(settings={"search": {"maxUses": 2}, "fetch": {"maxUses": 1}})
    by_name = {d["name"]: d for d in _context(s_anth, Model("anthropic", "claude-sonnet-4-6", "anthropic")).web_tools}
    assert by_name["web_search"]["max_uses"] == 2 and by_name["web_fetch"]["max_uses"] == 1

    # Single-capability native opt-out reports a non-combined reason.
    s_disabled = make_session(settings={"search": {"mode": "native"}})
    s_disabled.main.model = Model("anthropic", "claude-sonnet-4-6", "anthropic", options={"nativeSearch": False})
    err_single = s_disabled.main.call_model([], s_disabled.main.agent.signal).result()
    assert err_single.stop_reason == "error" and "combined" not in err_single.error_message.lower()

    s_err = make_session(settings={"fetch": {"maxUses": 1}})
    _context(s_err, Model("openai", "gpt-6-luna", "openai-responses"))
    s_err.set_language("zh-CN", persist=False)
    s_err.prompt("/fetch")
    assert "fetch.maxUses" in s_err.ui.text and "不支持" in s_err.ui.text
    s_err.settings.set("fetch.mode", "native")
    dispatched = install_responses(monkeypatch)
    err = s_err.main.call_model([], s_err.main.agent.signal).result()
    assert not dispatched and err.stop_reason == "error" and "fetch.maxUses" in err.error_message
