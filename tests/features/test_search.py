"""Search selection and fallback exercise the real session/tool loop without credentials."""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest

from virgo import ai
from virgo.agent.types import AgentTool, ToolResult
from virgo.ai.providers import openai, responses
from virgo.ai.providers._http import ProviderError
from virgo.ai.providers.web import native_tool
from virgo.ai.transform import normalize
from virgo.ai.types import (
    AssistantMessage,
    Context,
    Model,
    RawContent,
    StreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    UserMessage,
    message_from_dict,
    message_to_dict,
)
from virgo.ai.web import add_source_links, is_web_unsupported
from virgo.harness.session import Runtime

from tests.support.harness import install_responses, response_stream


def _selected_model(**overrides):
    return replace(Model("anthropic", "claude-sonnet-4-6", "anthropic"), **overrides)


def _select(session, model=None):
    session.main.model = model or _selected_model()
    session.main.messages.append(UserMessage("Search the public Python documentation."))
    return session.main


def _has_native_search(context: Context) -> bool:
    return any(d.get("name") == "web_search" or d.get("type") == "web_search" for d in context.web_tools)


@pytest.mark.parametrize("model,expected", [
    (_selected_model(), "web_search_20250305"),
    (Model("openai", "gpt-6-luna", "openai-responses"), "web_search"),
    (Model("openai", "gpt-6-luna", "openai"), None),
    (Model("openai-codex", "gpt-6.1-terra", "openai-codex"), "web_search"),
    (Model("xai", "grok-4.3", "openai-responses", "https://api.x.ai/v1"), "web_search"),
    (_selected_model(base_url="https://proxy.example/v1"), None),
    (_selected_model(base_url="https://api.anthropic.com.evil.example"), None),
    (_selected_model(base_url="http://api.anthropic.com"), None),
    (_selected_model(base_url="https://api.anthropic.com:8443"), None),
    (_selected_model(base_url="https://user@api.anthropic.com"), None),
    (Model("openai", "gpt-6-realtime", "openai-responses"), None),
    (Model("deepseek", "deepseek-flash", "openai", "https://api.deepseek.com"), None),
    (_selected_model(options={"nativeSearch": False}), None),
    (_selected_model(base_url="https://proxy.example", options={"nativeSearch": True}), "web_search_20250305"),
])
def test_native_selection_checks_protocol_host_env_and_model(model, expected, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    assert (native_tool(model) or {}).get("type") == expected

    if model.provider == "anthropic" and expected == "web_search_20250305" and not model.options:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.example/v1")
        assert native_tool(model) is None
    elif model.provider == "openai" and expected == "web_search":
        monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy.example/v1")
        assert native_tool(model) is None


def test_search_modes_subagent_scope_and_extension_ownership(make_session, broker_session):
    # Each search mode exposes at most one search path; explicit native fails closed on unsupported models.
    for mode, native, builtin in [("auto", True, False), ("native", True, False), ("builtin", False, True), ("off", False, False)]:
        runtime = _select(make_session(settings={"search": {"mode": mode}}))
        ctx = runtime.request_context(runtime.messages)
        assert _has_native_search(ctx) is native and any(t.name == "web_search" for t in ctx.tools) is builtin

    s_native = make_session(settings={"search": {"mode": "native"}})
    err = s_native.main.call_model([], s_native.main.agent.signal).result()
    assert err.stop_reason == "error" and "Native web search is unavailable" in err.error_message

    # Read-only mode allows hosted web search without asking user; shell network stays off.
    s_ro = broker_session(preset="read-only", settings={"fetch": {"mode": "off"}})
    rt_ro = _select(s_ro)
    ctx_ro = rt_ro.request_context(rt_ro.messages)
    assert ctx_ro.web_tools and "web_search" not in [t.name for t in ctx_ro.tools]
    assert not s_ro.ui.questions and not rt_ro.permission_snapshot.mode.network

    # Restricted subagents and extension-owned web_search tools never acquire hosted search.
    s = make_session()
    restricted = Runtime(s, "restricted", "subagent", model=_selected_model(), tools=[s.tool("read")], compaction=False)
    r_ctx = restricted.request_context([UserMessage("Search")])
    assert not r_ctx.web_tools and "web_search" not in [t.name for t in r_ctx.tools]

    custom = AgentTool("web_search", "Custom search", {"type": "object"}, lambda *a: "Custom result")
    custom_rt = Runtime(s, "custom", "subagent", model=_selected_model(), tools=[custom], compaction=False)
    c_ctx = custom_rt.request_context([UserMessage("Search")])
    assert not c_ctx.web_tools and c_ctx.tools[0].description == "Custom search"


def test_unsupported_fallback_executes_builtin_caches_and_invalidates(make_session, monkeypatch):
    # Explicit search_unsupported falls back once, executes builtin web_search, logs fallback call, and caches per model/endpoint/key.
    session = make_session(settings={"compaction": {"enabled": False}, "language": "zh-CN"})
    runtime = _select(session)
    calls = []
    monkeypatch.setattr(session.tool("web_search"), "execute", lambda args, ctx: calls.append(args) or ToolResult.text("https://docs.python.org/"))
    seen = install_responses(
        monkeypatch,
        AssistantMessage(stop_reason="error", error_kind="search_unsupported", error_message="unsupported web_search"),
        AssistantMessage(content=[ToolCall("search-1", "web_search", {"query": "Python docs"})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("See https://docs.python.org/")]),
        AssistantMessage(content=[TextContent("Follow-up")]),
    )
    runtime.agent.prompt("Find Python docs.")
    runtime.agent.prompt("Find again.")
    assert [_has_native_search(ctx) for _, ctx in seen] == [True, False, False, False]
    assert calls == [{"query": "Python docs"}] and session.ui.text.count("改用内置工具 web_search") == 1
    assert session.store.custom("model_call")[-1]["purpose"] == "search-fallback" and runtime.agent.last_text == "Follow-up"

    # Changing model id, endpoint, or credential invalidates the cached capability rejection.
    original = runtime.model
    for changed in (
        replace(original, id="claude-opus-5-5"),
        replace(original, base_url="https://proxy.example", options={"nativeSearch": True}),
        replace(original, options={"apiKey": "different-test-key"}),
    ):
        assert _has_native_search(runtime.request_context(runtime.messages, changed))

    # A second search_unsupported after falling back does not loop into a third request.
    s2 = make_session(settings={"compaction": {"enabled": False}})
    rt2 = _select(s2)
    fail = AssistantMessage(stop_reason="error", error_kind="search_unsupported", error_message="unsupported")
    seen2 = install_responses(monkeypatch, fail, copy.deepcopy(fail))
    assert rt2.call_model(rt2.messages, rt2.agent.signal).result().stop_reason == "error" and len(seen2) == 2


def test_transient_and_started_native_errors_do_not_downgrade_or_replay(make_session, monkeypatch):
    # Retryable native errors retry natively without downgrading; non-capability errors never poison cache.
    s = make_session(settings={"retry": {"maxRetries": 1}, "compaction": {"enabled": False}})
    rt = _select(s)
    monkeypatch.setattr(rt.agent.signal, "wait", lambda _d: False)
    seen = install_responses(
        monkeypatch,
        AssistantMessage(stop_reason="error", error_kind="retryable", error_message="429 rate limit"),
        AssistantMessage(content=[TextContent("Recovered")]),
        AssistantMessage(stop_reason="error", error_kind="fatal", error_message="401 invalid API key"),
        AssistantMessage(content=[TextContent("Next")]),
    )
    assert rt.call_model(rt.messages, rt.agent.signal).result().text() == "Recovered"
    rt.call_model(rt.messages, rt.agent.signal).result()
    rt.call_model(rt.messages, rt.agent.signal).result()
    assert len(seen) == 4 and all(ctx.web_tools for _, ctx in seen)

    # Once native_started=True, retryable/search_unsupported/overflow errors never replay or downgrade.
    for kind in ("retryable", "search_unsupported", "overflow"):
        s_started = make_session(settings={"retry": {"maxRetries": 3}, "compaction": {"enabled": False}})
        rt_s = _select(s_started)
        failure = AssistantMessage(
            content=[RawContent("anthropic", {"type": "server_tool_use", "name": "web_search", "input": {"query": "Python"}})],
            stop_reason="error", error_kind=kind, error_message="interrupted", native_started=True,
        )
        seen_s = install_responses(monkeypatch, failure)
        assert rt_s.call_model(rt_s.messages, rt_s.agent.signal).result() is failure and len(seen_s) == 1
        assert rt_s.request_context(rt_s.messages).web_tools


@pytest.mark.parametrize("event", ["tool_call", "tool_result"])
def test_custom_tool_hooks_route_search_through_client_execution(make_session, monkeypatch, event):
    session = make_session(settings={"compaction": {"enabled": False}})
    runtime = _select(session)
    assert runtime.request_context(runtime.messages).web_tools
    observed = []
    monkeypatch.setattr(session.tool("web_search"), "execute", lambda *a: ToolResult.text("Search source"))
    remove = session.bus.on(event, lambda *a: observed.append(a), owner="host")
    seen = install_responses(
        monkeypatch,
        AssistantMessage(content=[ToolCall("s", "web_search", {"query": "Python docs"})], stop_reason="tool_use"),
        AssistantMessage(content=[TextContent("Answer")]),
    )
    runtime.agent.prompt("Search Python docs")
    assert all(not ctx.web_tools for _, ctx in seen) and len(observed) == 1
    remove()
    assert runtime.request_context(runtime.messages).web_tools

    # Tool-scoped command hooks and extension hooks leave unrelated native web tools intact.
    s_scoped = make_session(settings={"hooks": {
        "PreToolUse": [{"matcher": "bash", "command": "true"}],
        "PostToolUse": [{"matcher": "edit|write", "command": "true"}],
    }})
    ctx_scoped = _select(s_scoped).request_context([UserMessage("Search")])
    assert {d["name"] for d in ctx_scoped.web_tools} == {"web_search", "web_fetch"}

    # A hook matching only web_fetch degrades native fetch while preserving native search on Anthropic.
    s_fetch_hook = make_session(settings={"hooks": {
        "PreToolUse": [{"matcher": "web_fetch", "command": "true"}],
    }})
    ctx_fetch_hook = _select(s_fetch_hook).request_context([UserMessage("Search")])
    assert [d["name"] for d in ctx_fetch_hook.web_tools] == ["web_search"]
    assert "web_fetch" in {t.name for t in ctx_fetch_hook.tools}

    # Wildcard command hooks stay fail-closed and route all web tools through client execution.
    s_wild = make_session(settings={"hooks": {"PreToolUse": [{"matcher": "*", "command": "true"}]}})
    assert not _select(s_wild).request_context([UserMessage("Search")]).web_tools


@pytest.mark.parametrize("status,body,text,expected", [
    (400, {"error": {"message": "web_search is not supported"}}, "Bad request", True),
    (422, {"message": "Unknown tool web_search"}, "Bad request", True),
    (400, {"code": "invalid_value", "message": "Invalid value: 'web_search'. Supported values are: 'function'."}, "Bad enum", True),
    (401, {"message": "web_search is not allowed"}, "Invalid credential", False),
    (429, {"message": "web_search not available for now"}, "Rate limit", False),
    (500, {"message": "web_search is not supported"}, "Internal error", False),
    (400, {"message": "Parameter max_uses is not supported for web_search"}, "Bad schema", False),
    (400, {"message": "This model is unsupported"}, "Unknown model", False),
    (None, None, "web_search timeout", False),
])
def test_only_explicit_search_capability_rejections_trigger_fallback(status, body, text, expected):
    assert is_web_unsupported(ProviderError(text, status_code=status, body=body), "search") is expected


def test_server_pause_continues_with_native_history_up_to_three_times(make_session, monkeypatch):
    s = make_session(settings={"compaction": {"enabled": False}})
    rt = _select(s)
    paused = AssistantMessage(api="anthropic", native_started=True, stop_reason="pause_turn", content=[
        RawContent("anthropic", {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": []}),
    ])
    seen = install_responses(monkeypatch, paused, AssistantMessage(content=[TextContent("Finished research")]))
    rt.agent.prompt("Search Python docs")
    assert len(seen) == 2 and paused in seen[1][1].messages and all(ctx.web_tools for _, ctx in seen)
    assert rt.agent.last_text == "Finished research"

    s_cap = make_session(settings={"compaction": {"enabled": False}})
    rt_cap = _select(s_cap)
    seen_cap = install_responses(monkeypatch, *[
        AssistantMessage(api="anthropic", native_started=True, stop_reason="pause_turn") for _ in range(4)
    ])
    rt_cap.agent.prompt("Long research")
    assert len(seen_cap) == 4 and "three continuations" in rt_cap.agent.last_text


def test_unified_stream_routes_openai_responses_and_emits_portable_citations(make_session, monkeypatch):
    model = ai.resolve_model("openai/gpt-6-luna")
    assert model.api == "openai-responses"
    session = make_session(settings={"language": "zh-CN"})
    context = session.main.request_context([UserMessage("Python docs")], model)
    authenticated, requests, chat_requests = [], [], []

    def respond(selected, ctx, opts):
        tools = responses.build_params(selected, ctx, opts)["tools"]
        requests.append((selected.api, [t for t in tools if t.get("type") == "web_search"]))
        return response_stream(AssistantMessage(api=selected.api, content=[TextContent(
            "Python docs", citations=[{"type": "url_citation", "url": "https://docs.python.org", "title": "Python"}],
        )]))

    def chat_respond(selected, _ctx, _opts):
        chat_requests.append(selected.api)
        return response_stream(AssistantMessage(api=selected.api, content=[TextContent("Chat reply")]))

    monkeypatch.setattr("virgo.ai.auth.authenticated_model", lambda m, _s=None: authenticated.append(m.api) or m)
    monkeypatch.setattr("virgo.ai.providers.responses.stream", respond)
    monkeypatch.setattr("virgo.ai.providers.openai.stream", chat_respond)
    stream = ai.stream(model, context, StreamOptions())
    events = list(stream)
    result = stream.result()
    assert authenticated == ["openai-responses"] and requests == [("openai-responses", [{"type": "web_search"}])]
    assert "[Python](<https://docs.python.org>)" in result.text() and events[-1].type == "done"

    # Disabling web tools keeps the same Responses API; explicit Chat Completions never switches mid-stream.
    session.settings.set("search.mode", "off")
    off_ctx = session.main.request_context([UserMessage("Python docs")], model)
    assert not off_ctx.web_tools
    ai.stream(model, off_ctx, StreamOptions()).result()
    assert requests[-1] == ("openai-responses", [])
    explicit_chat = Model("openai", "gpt-6-luna", "openai")
    ai.stream(explicit_chat, Context("", [UserMessage("Hi")], web_tools=[{"type": "web_search"}]), StreamOptions()).result()
    assert chat_requests == ["openai"]


def test_citations_and_interrupted_native_searches_normalize_across_providers():
    # 1. Citations persist idempotently and strip opaque native payloads on cross-provider switch (even same API).
    anth_cit = {"type": "web_search_result_location", "url": "https://docs.python.org/", "title": "Python docs", "encrypted_index": "secret"}
    msg = AssistantMessage(
        api="anthropic", provider="anthropic", model="claude-sonnet-4-6", native_started=True,
        content=[RawContent("anthropic", {"type": "web_search_tool_result", "encrypted_content": "opaque"}),
                 TextContent("Python docs", citations=[anth_cit])],
    )
    add_source_links(msg)
    add_source_links(msg)
    restored = message_from_dict(message_to_dict(msg))
    assert restored == msg and restored.text().count("[Python docs]") == 1
    converted = openai.convert_messages("", normalize([restored], Model("openai", "gpt-6-luna", "openai")))
    assert "https://docs.python.org/" in converted[0]["content"] and "opaque" not in str(converted) and "secret" not in str(converted)

    resp_cit = {"type": "url_citation", "url": "https://docs.python.org", "title": "Python"}
    same_api = AssistantMessage(api="openai-responses", provider="openai", native_started=True, content=[
        ThinkingContent("Research", signature="encrypted"),
        RawContent("openai-responses", {"type": "web_search_call", "id": "ws_1", "status": "completed"}),
        TextContent("Docs", citations=[resp_cit], native={"type": "message", "id": "msg_1"}),
    ])
    add_source_links(same_api)
    switched = normalize([same_api], Model("xai", "grok-4.3", "openai-responses", "https://api.x.ai/v1"))
    assert "[Python](<https://docs.python.org>)" in switched[0].text()
    assert not any(isinstance(b, (RawContent, ThinkingContent)) for b in switched[0].content)
    assert all(not b.citations and b.native is None for b in switched[0].content if isinstance(b, TextContent))

    # 2. Interrupted Anthropic/Responses searches drop unpaired raw calls while keeping partial evidence/query text.
    interrupted_anth = AssistantMessage(
        api="anthropic", provider="anthropic", model="claude-sonnet-4-6", native_started=True,
        stop_reason="error", error_kind="retryable", content=[
            RawContent("anthropic", {"type": "server_tool_use", "id": "srv_done", "name": "web_search", "input": {"query": "Python"}}),
            RawContent("anthropic", {"type": "web_search_tool_result", "tool_use_id": "srv_done", "content": [
                {"type": "web_search_result", "url": "https://docs.python.org", "title": "Python", "encrypted_content": "opaque"},
            ]}),
            RawContent("anthropic", {"type": "server_tool_use", "id": "srv_partial", "name": "web_search", "input": {"query": "latest release"}}),
        ],
    )
    cleaned_anth = normalize([interrupted_anth], _selected_model())
    raw_ids = [b.data.get("id") for b in cleaned_anth[0].content if isinstance(b, RawContent)]
    assert "https://docs.python.org" in cleaned_anth[0].text() and "latest release" in cleaned_anth[0].text()
    assert "srv_done" in raw_ids and "srv_partial" not in raw_ids

    interrupted_resp = AssistantMessage(
        api="openai-responses", provider="openai", native_started=True, stop_reason="aborted",
        content=[RawContent("openai-responses", {
            "type": "web_search_call", "id": "ws_partial", "status": "in_progress", "action": {"type": "search", "queries": ["Python docs"]},
        })],
    )
    cleaned_resp = normalize([interrupted_resp], Model("openai", "gpt-6-luna", "openai-responses"))
    assert "Python docs" in cleaned_resp[0].text() and "interrupted" in cleaned_resp[0].text()
    assert not any(isinstance(b, RawContent) for b in cleaned_resp[0].content)
