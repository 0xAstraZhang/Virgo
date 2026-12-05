"""Preference pickers change runtime state or explicit defaults, never model input."""

from __future__ import annotations

import copy
import json
import time
from types import SimpleNamespace

import pytest

from virgo.ai.catalog import CatalogError, CatalogModel
from virgo.ai.providers import faux
from virgo.execution import default_execution_mode
from virgo.harness import preferences
from virgo.harness.preferences import PreferenceChoice, configure_preference, model_choices
from virgo.harness.settings import Settings

from tests.support.harness import PickerUI


@pytest.fixture(autouse=True)
def clean_provider_environment(monkeypatch):
    for name in (
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
        "XAI_API_KEY", "KIMI_API_KEY", "MOONSHOT_API_KEY", "ZAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def provider_catalogs(monkeypatch):
    responses = {
        "deepseek": [CatalogModel("deepseek-flash", {"context_window": 1000000})],
        "openai-codex": [CatalogModel("gpt-6.1-terra", {"context_window": 500000})],
        "openai": [CatalogModel("chat")],
        "local": [CatalogModel("custom", {"context_window": 64000})],
    }
    monkeypatch.setattr("virgo.harness.preferences.fetch_model_catalog", lambda model, signal=None: responses[model.provider])
    return responses


@pytest.fixture
def make_session(make_session):
    def ready(*args, **kwargs):
        session = make_session(*args, **kwargs)
        assert session.models.refresh_done.wait(3)
        return session
    return ready


@pytest.fixture
def deepseek_key(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")


@pytest.fixture
def make_picker_session(make_session):
    return lambda answer=None, **options: make_session(ui=PickerUI(answer), **options)


def offered_specs(session):
    return {item.spec for item in model_choices(session)}


def test_catalog_eligibility_release_order_and_live_id_precedence(make_session, deepseek_key, provider_catalogs):
    session = make_session(settings={
        "model": "deepseek/deepseek-flash",
        "providers": {
            "local": {"api": "openai", "baseUrl": "http://localhost:8000/v1",
                      "models": {"custom": {"contextWindow": 64000}, "broken": {"contextWindow": "invalid"}}},
            "deepseek": {"models": {"deepseek-flash": {"contextWindow": 1000000}}},
        },
    })
    choices = model_choices(session)
    by_spec = {choice.spec: choice for choice in choices}
    assert "faux/test" in by_spec and len(by_spec) == len(choices) and "deepseek/deepseek-flash" in by_spec
    assert "anthropic/claude-opus-5-5" not in by_spec and "openai-codex/gpt-6.1-terra" not in by_spec
    assert (by_spec["local/custom"].label, by_spec["local/custom"].description) == ("custom", "local · 64,000 context")
    assert "local/broken" not in by_spec

    provider_catalogs["deepseek"] = [
        CatalogModel("a-old", released_at=100), CatalogModel("z-new", released_at=300),
        CatalogModel("x-same-release", released_at=300), CatalogModel("current", released_at=200),
        CatalogModel("z-undated"), CatalogModel("b-undated"),
    ]
    ordered = make_session(settings={"providers": {"deepseek": {"models": {"allowed": {}}}}})
    ordered.set_model("deepseek/unlisted")
    ds_choices = [item for item in model_choices(ordered) if item.spec.startswith("deepseek/")]
    assert [item.label for item in ds_choices] == ["z-new", "x-same-release", "current", "a-old", "z-undated", "b-undated"]
    assert not ({"deepseek/allowed", "deepseek/unlisted"} & {item.spec for item in ds_choices})


def test_oauth_catalog_requires_valid_endpoint_expiry_and_metadata(make_session):
    session = make_session()
    credential = {
        "type": "oauth", "access": "test-access", "refresh": "test-refresh",
        "expires": 0, "accountId": "test-account",
        "connection": {"api": "openai-codex", "baseUrl": "https://chatgpt.com/backend-api/codex"},
    }
    session.remember_model_metadata(session.resolve("openai-codex/_catalog"), [CatalogModel("gpt-6.1-terra")])
    session.auth.set("openai-codex", credential)
    assert "openai-codex/gpt-6.1-terra" in offered_specs(session)
    for patch in ({"refresh": ""}, {"accountId": ""},
                  {"connection": {"api": "openai-codex", "baseUrl": "https://other.example"}}):
        session.auth.set("openai-codex", {**credential, **patch})
        assert "openai-codex/gpt-6.1-terra" not in offered_specs(session)
    session.auth.set("openai-codex", {**credential, "refresh": "", "expires": time.time() + 3600})
    assert "openai-codex/gpt-6.1-terra" in offered_specs(session)


@pytest.mark.parametrize(("env", "providers", "auth", "target"), [
    ({"DEEPSEEK_API_KEY": "test-key"}, {}, ("deepseek", {"type": "api_key", "key": ""}), "deepseek/"),
    ({"OPENAI_API_KEY": "test-key"}, {"custom": {"api": "openai", "baseUrl": "https://custom.example/v1", "models": {"chat": {}}}}, None, "custom/"),
    ({}, {"custom": {"api": "unknown", "apiKey": "test-key", "baseUrl": "https://custom.example", "models": {"chat": {}}}}, None, "custom/"),
    ({}, {"custom": {"api": "openai", "apiKey": "test-key", "models": {"chat": {}}}}, None, "custom/"),
    ({}, {"openai-codex": {"api": "openai"}}, ("openai-codex", {"type": "oauth", "access": "t", "expires": 9e12, "accountId": "a"}), "openai-codex/"),
    ({"TEST_CODEX_KEY": "test-key"}, {"openai-codex": {"apiKeyEnv": "TEST_CODEX_KEY", "authMetadata": {"accountId": "a"}}}, None, "openai-codex/"),
    ({}, {"openai-codex": {"apiKey": "test-key", "authMetadata": "invalid"}}, None, "openai-codex/"),
])
def test_catalog_credential_and_endpoint_isolation(make_session, monkeypatch, env, providers, auth, target):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    session = make_session(settings={"providers": providers})
    if auth is not None:
        session.auth.set(*auth)
    assert not any(spec.startswith(target) for spec in offered_specs(session))


def test_catalog_refreshes_on_restart_and_keeps_cache_after_failure(
    make_session, deepseek_key, monkeypatch, provider_catalogs,
):
    settings = {"providers": {"deepseek": {"models": {"new-model": {"contextWindow": 123456}}}}}
    session = make_session(settings=settings)
    first = offered_specs(session)
    assert "deepseek/deepseek-flash" in first
    provider_catalogs["deepseek"] = [CatalogModel("new-model", {"context_window": 234567, "reasoning": True})]
    assert offered_specs(session) == first

    session = make_session(settings=settings)
    assert "deepseek/new-model" in offered_specs(session) and "deepseek/deepseek-flash" not in offered_specs(session)
    assert (session.resolve("deepseek/new-model").context_window, session.resolve("deepseek/new-model").reasoning) == (123456, True)

    monkeypatch.setattr("virgo.harness.preferences.fetch_model_catalog",
                        lambda *_: (_ for _ in ()).throw(CatalogError("Model directory returned HTTP 503.")))
    cached = make_session(settings=settings)
    assert "deepseek/new-model" in offered_specs(cached) and cached.resolve("deepseek/new-model").context_window == 123456
    assert cached.discovered_models["deepseek/new-model"]["context_window"] == 234567 and "HTTP 503" in cached.ui.text


def test_provider_catalog_failure_or_empty_directory_is_isolated(make_session, deepseek_key, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(
        "virgo.harness.preferences.fetch_model_catalog",
        lambda model, signal=None: (_ for _ in ()).throw(CatalogError("HTTP 401"))
        if model.provider == "deepseek" else ([] if model.provider == "openai" else [CatalogModel("live-chat")]),
    )
    session = make_session()
    offered = offered_specs(session)
    assert "anthropic/live-chat" in offered and not any(s.startswith(("deepseek/", "openai/")) for s in offered)
    assert "OpenAI: the live directory returned no selectable models." in session.ui.text


def test_unavailable_current_model_offers_login_and_effort_remains_editable(make_picker_session):
    session = make_picker_session()
    session.set_model("anthropic/claude-opus-5-5")
    session.small_model = session.model
    session.prompt("/model")
    assert not session.ui.requests and "/login" in session.ui.lines[-1]
    session.ui.answer = PreferenceChoice(session.model.spec, "high", False)
    session.prompt("/effort")
    assert session.effort == "high"


@pytest.mark.parametrize("case", ["warm-cache", "partial-cache", "catalog-ready", "deadline"])
def test_model_picker_waits_for_uncached_refresh_within_deadline(make_picker_session, monkeypatch, case):
    if case in {"warm-cache", "partial-cache"}:
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    session = make_picker_session()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    if case in {"catalog-ready", "deadline"}:
        session.set_model("deepseek-chat")
        session.small_model = session.model
    connection = session.resolve("deepseek/_catalog")
    if case == "warm-cache":
        session.remember_model_metadata(connection, [CatalogModel("cached")])
    refresh = session.models.refresh_done
    refresh.clear()
    elapsed, waits = 0.0, []

    def wait(seconds):
        nonlocal elapsed
        assert case != "warm-cache" and 0 < seconds <= 0.05
        waits.append(seconds)
        elapsed += seconds
        if case == "partial-cache" or (case == "catalog-ready" and len(waits) == 2):
            session.remember_model_metadata(connection, [CatalogModel("fresh")])
            refresh.set()
        return refresh.is_set()

    monkeypatch.setattr(refresh, "wait", wait)
    monkeypatch.setattr(preferences, "time", SimpleNamespace(monotonic=lambda: elapsed, time=time.time))
    configure_preference(session, "model")
    if case == "deadline":
        assert elapsed == pytest.approx(5.0) and not session.ui.requests
        assert "/login" in session.ui.lines[-1] and not session.models.stop_event.is_set()
    else:
        assert ("deepseek/cached" if case == "warm-cache" else "deepseek/fresh") in {m.spec for m in session.ui.requests[0].models}
        assert refresh.is_set() == (case != "warm-cache")
        if case == "catalog-ready":
            assert elapsed == pytest.approx(0.1)


@pytest.mark.parametrize(("kind", "initial_effort", "expected_req_effort"), [
    ("model", None, None), ("effort", None, None), ("effort", "future-level", "high"),
])
def test_cancelling_picker_preserves_session_settings_and_history(
    make_picker_session, kind, initial_effort, expected_req_effort,
):
    session = make_picker_session(settings={"effort": initial_effort} if initial_effort else None)
    settings_before, branch_before = copy.deepcopy(session.settings.data), copy.deepcopy(session.store.branch())
    session.prompt(f"/{kind}")
    assert session.ui.requests[0].kind == kind and session.ui.requests[0].model == "faux/test"
    if expected_req_effort is not None:
        assert session.ui.requests[0].effort == expected_req_effort
    assert session.model.spec == "faux/test" and session.effort == initial_effort
    assert session.settings.data == settings_before and session.store.branch() == branch_before
    assert not (session.paths.private / "settings.json").exists()
    assert session.ui.lines[-1].startswith(f"Kept {kind} as ") and not faux.CALLS["test"]


@pytest.mark.parametrize(("kind", "persist"), [("model", False), ("model", True), ("effort", False), ("effort", True)])
def test_picker_choice_applies_session_only_or_persists(make_picker_session, deepseek_key, kind, persist):
    settings = ({"providers": {"local": {"api": "openai", "baseUrl": "http://localhost:8000/v1",
                                        "models": {"custom": {"contextWindow": 64000}}}}}
                if (kind, persist) == ("model", False) else ({"effort": "low"} if (kind, persist) == ("effort", True) else None))
    choice = (PreferenceChoice("deepseek/deepseek-flash", "max", True) if (kind, persist) == ("model", True)
              else PreferenceChoice("local/custom", "high", False) if kind == "model"
              else PreferenceChoice("faux/test", "xhigh", persist))
    session = make_picker_session(choice, settings=settings)
    if (kind, persist) == ("model", True):
        session.settings.save_user({"workMode": "plan", "permissions": {"approval": "never"}, "custom": {"keep": True}})
    before, original_model = copy.deepcopy(session.settings.data), session.model
    session.prompt(f"/{kind}")

    path = session.paths.private / "settings.json"
    if kind == "model" and persist:
        assert json.loads(path.read_text()) == {
            "workMode": "plan", "permissions": {"approval": "never"}, "custom": {"keep": True},
            "model": "deepseek/deepseek-flash", "effort": "max", "execution": {"mode": default_execution_mode()},
        }
        loaded = Settings.load(session.paths)
        assert loaded.get("model") == session.model.spec == "deepseek/deepseek-flash" and loaded.get("effort") == session.effort == "max"
        assert session.small_model is session.model and "saved as default" in session.ui.lines[-1]
    elif kind == "model":
        assert session.model.spec == session.main.model.spec == "local/custom" and session.small_model is session.model
        assert session.model.context_window == 64000 and session.effort == "high" and session.settings.data == before
        assert not path.exists() and "this session only" in session.ui.lines[-1]
    elif persist:
        assert session.effort == "xhigh" and session.model is original_model and session.settings.get("effort") == "low"
        assert json.loads(path.read_text()) == {"effort": "xhigh", "execution": {"mode": default_execution_mode()}}
        assert Settings.load(session.paths).get("effort") == "xhigh"
    else:
        assert session.effort == "xhigh" and session.model is original_model and not path.exists() and session.settings.get("effort") is None
    assert not session.main.messages


@pytest.mark.parametrize(("kind", "choice", "current_spec", "initial_effort"), [
    ("model", PreferenceChoice("faux/not-offered", "high", True), None, None),
    ("model", PreferenceChoice("faux/test", "ultracode", True), None, None),
    ("effort", PreferenceChoice("deepseek/deepseek-flash", "high", True), None, None),
    ("model", PreferenceChoice("deepseek/deepseek-flash", "medium", True), None, "medium"),
    ("effort", PreferenceChoice("deepseek/deepseek-flash", "medium", True), "deepseek/deepseek-flash", "medium"),
])
def test_invalid_picker_choice_cannot_change_settings(
    make_picker_session, deepseek_key, kind, choice, current_spec, initial_effort,
):
    session = make_picker_session(choice, settings={"effort": initial_effort} if initial_effort else None)
    if current_spec is not None:
        session.set_model(current_spec)
    original = session.model
    with pytest.raises(ValueError):
        configure_preference(session, kind)
    assert session.model is original and session.effort == initial_effort and not (session.paths.private / "settings.json").exists()


def test_failed_default_write_leaves_runtime_unchanged(make_picker_session, deepseek_key, monkeypatch):
    session = make_picker_session(PreferenceChoice("deepseek/deepseek-flash", "high", True))
    monkeypatch.setattr(session.settings, "save_user", lambda _patch: (_ for _ in ()).throw(OSError("read-only settings")))
    with pytest.raises(OSError, match="read-only"):
        configure_preference(session, "model")
    assert session.model.spec == "faux/test" and session.effort is None


def test_command_arguments_and_nonpicker_effort_resolution(make_picker_session, make_session):
    session = make_picker_session()
    session.prompt("/model faux/other")
    session.prompt("/effort high")
    assert session.model.spec == "faux/other" and session.effort == "high"
    assert not session.ui.requests and not (session.paths.private / "settings.json").exists()

    session.ui.supports_preferences = False
    session.prompt("/model")
    session.prompt("/effort")
    assert not session.ui.requests and session.ui.lines[-1] == "effort: high→off" and session.ui.lines[-2].startswith("model: faux/other")

    session.set_model("deepseek/deepseek-flash")
    session.prompt("/effort medium")
    assert session.effort == "high" and "low, high, max" in session.ui.lines[-1]
    session.set_model("openai/gpt-6-luna")
    session.prompt("/effort none")
    assert session.effort == "none"

    for spec, label in (("deepseek/deepseek-flash", "medium→high"), ("kimi/kimi-k3.1-pro", "medium→default"),
                        ("deepseek/deepseek-chat", "medium→off")):
        s = make_session(settings={"effort": "medium"})
        s.set_model(spec)
        for command in ("/status", "/model", "/effort"):
            s.prompt(command)
            assert label in s.ui.lines[-1]
        assert s.effort == "medium"


def test_explicitly_empty_effort_map_allows_model_selection_only(make_picker_session, deepseek_key):
    session = make_picker_session(settings={"providers": {"deepseek": {"reasoningEffortMap": {}}}})
    session.ui.answer = PreferenceChoice("deepseek/deepseek-flash", "high", False)
    with pytest.raises(ValueError):
        configure_preference(session, "model")
    session.ui.answer = PreferenceChoice("deepseek/deepseek-flash", session.effort, False)
    configure_preference(session, "model")
    assert session.model.spec == "deepseek/deepseek-flash"
    session.ui.requests.clear()
    configure_preference(session, "effort")
    assert not session.ui.requests and session.effort is None
