"""Automatic auxiliary-model selection and model-specific reasoning defaults."""

from __future__ import annotations

import json

import pytest

from virgo import ai
from virgo.ai.providers import anthropic, codex, faux, openai, responses
from virgo.ai.types import AssistantMessage, Context, Model, StreamOptions, TextContent, UserMessage
from virgo.harness.model_registry import small_model_effort_fallback_reason_for, small_model_effort_for
from virgo.harness.preferences import PreferenceChoice
from virgo.harness.session import AgentSession

from tests.support.harness import PickerUI
from tests.support.http import bypass_proxies, fake_api
from tests.support.sdk_streams import text_reply


@pytest.mark.parametrize(("main", "small"), [
    ("openai/gpt-6-sol", "gpt-6-luna"),
    ("openai-codex/gpt-6.1-terra", "gpt-6-luna"),
    ("anthropic/claude-opus-5-5", "claude-haiku-5-5"),
    ("anthropic/claude-haiku-5-5", "claude-haiku-5-5"),
])
def test_auxiliary_model_uses_the_same_connection(project, main, small):
    session = AgentSession(project, model=main, session=None, extensions=False)
    try:
        assert session.small_model.spec == f"{session.model.provider}/{small}"
        assert session.small_model.api == session.model.api
        assert session.small_model.auth_path == session.model.auth_path
        assert session.small_model.base_url == session.model.base_url
        assert session.small_model_effort == "low"
    finally:
        session.shutdown()


@pytest.mark.parametrize("main", [
    "deepseek/deepseek-flash", "kimi/kimi-k3.1-pro",
    "xai/grok-4.3", "faux/test",
])
def test_other_providers_reuse_main_model(project, main):
    session = AgentSession(
        project, model=main, session=None, extensions=False,
        settings={"smallModel": "unconfigured/legacy-reviewer"},
    )
    try:
        assert session.small_model is session.model
    finally:
        session.shutdown()


@pytest.mark.parametrize(("api", "endpoint", "expected"), [
    ("openai", "https://api.openai.com/v1", "gpt-6-luna"),
    ("openai", "https://api.example.com/v1", "vendor-chat"),
    ("openai", "https://api.openai.com.example.com/v1", "vendor-chat"),
    ("anthropic", "https://api.anthropic.com", "claude-haiku-5-5"),
    ("anthropic", "https://api.example.com", "vendor-chat"),
    ("anthropic", "https://api.anthropic.com.example.com", "vendor-chat"),
])
def test_custom_connection_identity_not_compatible_protocol(make_session, api, endpoint, expected):
    session = make_session(settings={"providers": {"custom": {
        "api": api, "baseUrl": endpoint, "apiKeyEnv": "CUSTOM_KEY", "headers": {"X-Project": "test"},
    }}})
    session.set_model("custom/vendor-chat")
    assert session.small_model.spec == f"custom/{expected}"
    assert session.small_model.base_url == endpoint
    assert session.small_model.api_key_env == "CUSTOM_KEY"
    assert session.small_model.options["headers"] == {"X-Project": "test"}


def test_direct_model_command_updates_small_model_and_keeps_main_effort(make_session):
    session = make_session(first_prompt="/effort max")
    session.prompt("/model openai-codex/gpt-6.1-terra")
    assert session.small_model.spec == "openai-codex/gpt-6-luna"
    assert session.small_model_effort == "low"
    session.prompt("/model anthropic/claude-opus-5-5")
    assert session.small_model.spec == "anthropic/claude-haiku-5-5"
    assert session.small_model_effort == "low"
    session.prompt("/model deepseek/deepseek-flash")
    assert session.small_model is session.model
    assert session.small_model_effort == "low"
    assert session.effort == "max"


@pytest.mark.parametrize("spec,default", [
    ("deepseek/deepseek-flash", "high"), ("kimi/kimi-k3.1-pro", None), ("glm/glm-5.3", None),
])
def test_compatible_provider_uses_low_for_auxiliary_requests(make_session, spec, default):
    session = make_session()
    session.set_model(spec)
    assert session.small_model.supported_reasoning_levels == ("low", "high", "max")
    assert session.small_model.default_reasoning_level == default
    assert session.small_model_effort == "low"
    assert session.small_model_effort_fallback_reason is None


@pytest.mark.parametrize("reasoning,levels,default,expected", [
    (False, ("low", "high"), "high", None),
    (True, ("high",), "high", "high"),
    (True, ("high",), "low", None),
    (True, ("high",), None, None),
    (True, None, None, None),
    (True, None, "low", "low"),
])
def test_low_default_respects_declared_capabilities(reasoning, levels, default, expected):
    model = Model("faux", "test", "faux", reasoning=reasoning,
                  supported_reasoning_levels=levels, default_reasoning_level=default)
    assert small_model_effort_for(model) == expected
    assert bool(small_model_effort_fallback_reason_for(model)) == (expected != "low")


@pytest.mark.parametrize("default", ["max", None])
def test_configured_luna_reasoning_metadata_overrides_live_defaults(make_session, default):
    session = make_session(settings={"providers": {"openai": {"models": {"gpt-6-luna": {
        "supportedReasoningLevels": ["low", "medium"], "defaultReasoningLevel": "medium",
    }}}}})
    session.resolve("openai/_catalog")
    session.discovered_models["openai/gpt-6-luna"] = {
        "supported_reasoning_levels": ("high", "max"),
    }
    if default is not None:
        session.discovered_models["openai/gpt-6-luna"]["default_reasoning_level"] = default
    session.set_model("openai/gpt-6-sol")
    assert session.small_model.supported_reasoning_levels == ("low", "medium")
    assert session.small_model_effort == "low"


def test_auxiliary_call_keeps_original_accounting_store_after_switch(make_session):
    session = make_session()
    original = session.store
    session.new_session()
    faux.script("test", faux.reply("ok"))
    session.complete("compaction", "", "", max_tokens=1024, accounting_store=original)
    assert session.store.custom("model_call") == []
    record = original.custom("model_call")[0]
    assert record["purpose"] == "compaction"
    assert record["max_tokens"] >= 1024
    assert original.total_usage()["input"] > 0


def test_auxiliary_effort_defaults_to_low_and_preserves_explicit_none_on_wire(make_session, monkeypatch):
    bypass_proxies(monkeypatch)
    reply = b"".join(text_reply("openai", "ok"))
    with fake_api(replies=[{"body": reply}, {"body": reply}]) as server:
        session = make_session(refresh_models=False, settings={
            "providers": {"local": {
                "api": "openai",
                "baseUrl": server["url"],
                "apiKey": "local-key",
                "models": {"small": {
                    "reasoning": True,
                    "supportedReasoningLevels": ["low", "high"],
                    "defaultReasoningLevel": "high",
                }},
            }},
        })
        session.small_model = session.resolve("local/small")
        session.complete("compaction", "", "first")
        session.complete("compaction", "", "second", effort=None)

    assert [req["json"].get("reasoning_effort") for req in server["requests"]] == ["low", None]
    records = session.store.custom("model_call")
    assert [row["effort"] for row in records] == ["low", None]
    assert [row["requested_effort"] for row in records] == ["low", None]


@pytest.mark.parametrize("levels,default,expected", [
    pytest.param(("low", "medium", "high"), "high", "low", id="supports-low"),
    pytest.param(("low", "high", "max"), None, "low", id="compatible-low-without-default"),
    pytest.param(("high", "max"), "high", "high", id="model-default"),
    pytest.param(None, None, None, id="server-default"),
])
def test_small_model_compaction_uses_model_effort_without_tools(make_session, monkeypatch, levels, default, expected):
    bypass_proxies(monkeypatch)
    summary = "## Goal & Constraints\nFinish the current request."
    with fake_api(body=b"".join(text_reply("openai", summary))) as server:
        model_cfg = {"reasoning": True}
        if levels is not None:
            model_cfg["supportedReasoningLevels"] = list(levels)
        if default is not None:
            model_cfg["defaultReasoningLevel"] = default
        session = make_session(refresh_models=False, settings={
            "compaction": {"keepRecentTokens": 1},
            "providers": {"local": {
                "api": "openai", "baseUrl": server["url"], "apiKey": "local-key",
                "models": {"small": model_cfg},
            }},
        })
        session.effort = "max"
        session.small_model = session.resolve("local/small")
        session.main.messages.extend([
            UserMessage("Earlier request"),
            AssistantMessage([TextContent("Earlier work. " * 1000)]),
            UserMessage("Current request"),
            AssistantMessage([TextContent("Current work. " * 100)]),
        ])
        assert session.main.compact(reason="overflow") is not None
        assert session.main.messages[0].kind == "summary"

    [wire] = server["requests"]
    assert "tools" not in wire["json"]
    assert wire["json"].get("reasoning_effort") == expected
    assert session.effort == "max"
    records = session.store.custom("model_call")
    assert len(records) == 1
    assert records[0]["purpose"] == "compaction"
    assert records[0]["model"] == "local/small"
    assert records[0]["effort"] == expected
    assert records[0]["usage"]["input"] > 0


@pytest.mark.parametrize("limit,model_max,expected", [
    pytest.param(512, 32_768, 512 + ai.REASONING_HEADROOM, id="headroom-for-hidden-reasoning"),
    pytest.param(8000, 10_000, 10_000, id="capped-by-model-maximum"),
    pytest.param(8000, 4096, 8000, id="never-below-the-request"),
    pytest.param(None, 32_768, 32_768, id="no-limit-requested"),
])
def test_one_shot_completion_reserves_reasoning_headroom_on_wire(monkeypatch, limit, model_max, expected):
    bypass_proxies(monkeypatch)
    with fake_api(body=b"".join(text_reply("openai", "ok"))) as server:
        model = Model("local", "small", "openai", base_url=server["url"], options={"apiKey": "k"}, max_tokens=model_max)
        result = ai.complete(model, "", "hi", max_tokens=limit)
    assert result.text() == "ok"
    assert server["requests"][0]["json"]["max_tokens"] == expected
    assert result.request_metadata["requested_max_tokens"] == (None if limit is None else expected)
    assert result.request_metadata["max_tokens"] == expected


def test_account_adapter_audit_omits_unsent_token_limit():
    model = ai.resolve_model("openai-codex/gpt-6-luna")
    sent = codex.build_params(model, Context("", []), StreamOptions(effort="low", max_tokens=4096))
    assert "max_tokens" not in sent and "max_output_tokens" not in sent
    metadata = ai.completion_request_metadata(model, "low", 4096)
    assert metadata["requested_max_tokens"] == 4096
    assert metadata["max_tokens"] is None
    assert metadata["token_limit_supported"] is False
    assert metadata["token_limit_omission_reason"]


@pytest.mark.parametrize("requested,options,expected", [
    ("low", {}, "low"),
    ("max", {}, "high"),
    ("medium", {"reasoningEffortMap": {"medium": None}}, None),
    ("low", {"reasoningEffortMap": {"low": "low"}}, "low"),
])
def test_compatible_effort_metadata_matches_adapter(requested, options, expected):
    model = Model("custom", "small", "openai", reasoning=True, options=options)
    params = openai.build_params(model, Context("", []), StreamOptions(effort=requested, max_tokens=4096))
    metadata = ai.completion_request_metadata(model, requested, 4096)
    assert params.get("reasoning_effort") == metadata["effective_effort"] == expected


@pytest.mark.parametrize("spec,requested,builder,field,wire,effective", [
    ("deepseek/deepseek-flash", "medium", openai.build_params, "reasoning_effort", None, "high"),
    ("kimi/kimi-k3.1-pro", "medium", openai.build_params, "reasoning_effort", None, None),
    ("deepseek/deepseek-flash", None, openai.build_params, "reasoning_effort", None, None),
    ("deepseek/deepseek-chat", "high", openai.build_params, "reasoning_effort", None, None),
    ("openai-codex/gpt-6.1-terra", "max", codex.build_params, "reasoning", "xhigh", "xhigh"),
    ("xai/grok-4.3", "max", responses.build_params, "reasoning", "xhigh", "xhigh"),
    ("anthropic/claude-opus-5-5", "max", anthropic.build_params, "output_config", "max", "max"),
])
def test_resolved_effort_matches_wire_and_request_metadata(spec, requested, builder, field, wire, effective):
    model = ai.resolve_model(spec)
    params = builder(model, Context("", []), StreamOptions(effort=requested))
    sent = params.get(field)
    assert (sent.get("effort") if isinstance(sent, dict) else sent) == wire
    assert ai.completion_request_metadata(model, requested, None)["effective_effort"] == wire
    result = ai.resolved_effort(model, requested)
    assert result.wire == wire and result.effective == effective


def test_selecting_current_model_refreshes_small_model_metadata_via_catalog(make_session, monkeypatch):
    bypass_proxies(monkeypatch)
    catalog = {"data": [{"id": "test", "reasoning": ["high", "max"], "default_reasoning_level": "high"}]}
    with fake_api(body=json.dumps(catalog).encode(), content_type="application/json") as server:
        ui = PickerUI(PreferenceChoice("local/test", "max", False))
        session = make_session(ui=ui, refresh_models=False, settings={
            "providers": {"local": {"api": "openai", "baseUrl": server["url"], "apiKey": "k", "models": {"test": {}}}},
        })
        session.set_model("local/test")
        from virgo.harness.preferences import refresh_provider_catalog

        refresh_provider_catalog(session, "local")
        session.prompt("/model")
    assert session.small_model is session.model
    assert session.small_model_effort == "high"
    assert session.effort == "max"
