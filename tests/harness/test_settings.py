"""Settings locations, environment overrides, persistence, and explicit validation."""

from __future__ import annotations

import copy
import json
import multiprocessing
from pathlib import Path
from unittest.mock import patch

import pytest

from virgo.execution import default_execution_mode
from virgo.execution_policy import parse_network
from virgo.harness.session import AgentSession
from virgo.harness.settings import DEFAULTS, Paths, Settings, UserSettingsPatch, deep_merge


def test_paths_and_layer_precedence(project, tmp_path, monkeypatch):
    monkeypatch.delenv("VIRGO_HOME")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert (Paths(project).user, Paths(project).project) == (tmp_path / ".virgo", project / ".virgo")

    user = tmp_path / "custom-user"
    (user / "private").mkdir(parents=True, exist_ok=True)
    (user / "private" / "settings.json").write_text(json.dumps({"model": "faux/user", "effort": "low"}))
    (project / ".virgo").mkdir()
    (project / ".virgo" / "settings.json").write_text(json.dumps({"model": "faux/project"}))
    monkeypatch.setenv("VIRGO_HOME", str(user))
    paths = Paths(project)
    assert paths.user == user and Settings.load(paths).get("model") == "faux/project"
    monkeypatch.setenv("VIRGO_MODEL", "faux/environment")
    settings = Settings.load(paths)
    assert settings.get("model") == "faux/environment" and settings.get("effort") == "low"
    assert Settings.load(paths, {"model": "faux/explicit"}).get("model") == "faux/explicit"


def test_home_directory_project_isolation(project, tmp_path, monkeypatch):
    """Launching from VIRGO_HOME must not treat user settings as project settings, while distinct projects reject grants."""
    home = tmp_path / "home"
    monkeypatch.delenv("VIRGO_HOME")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    (home / ".virgo" / "private").mkdir(parents=True)
    (home / ".virgo" / "private" / "settings.json").write_text(json.dumps({
        "model": "faux/user", "execution": {"mode": "workspace-edit"},
    }))
    paths = Paths(home)
    assert paths.user == paths.project
    settings = Settings.load(paths)
    assert settings.get("model") == "faux/user" and settings.get("execution.mode") == "workspace-edit"
    assert not settings.migration_warnings

    (project / ".virgo").mkdir()
    (project / ".virgo" / "settings.json").write_text(json.dumps({"permissions": {"approval": "never"}}))
    with pytest.raises(ValueError, match="Project permissions"):
        Settings.load(Paths(project))


@pytest.mark.parametrize("trusted", [False, True])
@pytest.mark.parametrize("local_model", [None, "faux/project"])
def test_subagent_settings_scope_and_validation(project, trusted, local_model):
    paths = Paths(project)
    paths.project.mkdir()
    (paths.project / "settings.json").write_text(json.dumps({"subagents": {"model": local_model, "maxTurns": 7}}))
    settings = Settings.load(paths, trust_project_extensions=trusted)
    assert settings.get("subagents.model") is None and settings.sources["subagents.model"] == "default"

    settings.save_user({"subagents": {"model": "faux/owner/child"}})
    overrides = {"subagents": {"model": "faux/startup", "effort": "high"}}
    settings = Settings.load(paths, overrides, trust_project_extensions=trusted)
    assert settings.get("subagents") == {"model": "faux/owner/child", "effort": "high"}
    assert settings.sources["subagents.model"] == "user" and overrides["subagents"]["model"] == "faux/startup"
    assert "subagents.model" in " ".join(settings.migration_warnings)

    for value in ("deepseek-chat", None):
        settings.save_user({"subagents": {"model": value}})
        assert Settings.load(paths).get("subagents.model") == value

    user_settings = paths.private / "settings.json"
    for invalid_model in (False, 4, {}, "", "   ", "/child", "faux/", " faux/child", "faux/ch ild"):
        before = user_settings.read_bytes()
        with pytest.raises(ValueError, match=r"subagents\.model"):
            settings.save_user({"subagents": {"model": invalid_model}})
        assert user_settings.read_bytes() == before

    for retired_key in ("maxTurns", "maxTotalTurns"):
        user_settings.write_text(json.dumps({"subagents": {retired_key: 1}}))
        loaded = Settings.load(paths)
        assert retired_key not in loaded.get("subagents")
        assert any(f"subagents.{retired_key}" in notice for notice in loaded.migration_warnings)
        with pytest.raises(ValueError, match=retired_key):
            loaded.set(f"subagents.{retired_key}", 3)
        with pytest.raises(ValueError, match=retired_key):
            loaded.save_user({"subagents": {retired_key: 3}})
        assert json.loads(user_settings.read_text()) == {"subagents": {retired_key: 1}}

    # Retired task keys (plan, profile, workMode) are ignored with migration notices.
    user_settings.write_text(json.dumps({"plan": True, "profile": "minimal", "workMode": "plan"}))
    retired_loaded = Settings.load(paths)
    assert retired_loaded.get("plan") is None and retired_loaded.get("profile") is None
    notices = "\n".join(retired_loaded.migration_warnings)
    assert all(name in notices for name in ("plan", "profile", "workMode"))


def test_save_user_patch_pruning_fallback_and_validation_rollback(project):
    paths = Paths(project)
    path = paths.private / "settings.json"
    path.write_text(json.dumps({"effort": "low", "providers": {
        "deepseek": {"baseUrl": "https://old.invalid", "apiKeyEnv": "MY_API_KEY"}, "xai": {"api": "openai"},
    }}))
    settings = Settings.load(paths)
    settings.save_user(UserSettingsPatch({"model": "xai/grok-4.3"}, {"xai": ("api",), "deepseek": ("baseUrl",)}))
    saved = {"effort": "low", "model": "xai/grok-4.3", "providers": {"deepseek": {"apiKeyEnv": "MY_API_KEY"}}}
    assert json.loads(path.read_text()) == saved and settings.data == Settings.load(paths).data

    settings.save_user(UserSettingsPatch({}, {"deepseek": ("apiKeyEnv",)}))
    del saved["providers"]
    assert json.loads(path.read_text()) == saved and settings.data == Settings.load(paths).data

    path.write_text(json.dumps({"providers": {"deepseek": {"baseUrl": "https://old.invalid", "api": "anthropic"}}}))
    paths.project.mkdir()
    (paths.project / "settings.json").write_text(json.dumps({"providers": {"deepseek": {
        "baseUrl": "https://api.deepseek.com", "headers": {"X-Project": "keep"},
    }}}))
    overrides = {"providers": {"deepseek": {"api": "openai"}}}
    settings = Settings.load(paths, overrides, trust_project_extensions=True)
    settings.save_user(UserSettingsPatch({}, {"deepseek": ("api", "baseUrl")}))
    assert json.loads(path.read_text()) == {} and settings.data == Settings.load(paths, overrides, trust_project_extensions=True).data

    previous_disk, previous_data = path.read_bytes(), copy.deepcopy(settings.data)
    with pytest.raises(ValueError, match="budget.maxModelCalls"):
        settings.save_user(UserSettingsPatch({"budget": {"maxModelCalls": 0}}, {"deepseek": ("baseUrl",)}))
    assert path.read_bytes() == previous_disk and settings.data == previous_data


def test_execution_mode_defaults_upgrades_and_first_save(project, tmp_path, monkeypatch):
    expected = default_execution_mode()
    session = AgentSession(project, model="faux/test", session=None, refresh_models=False, extensions=False)
    try:
        assert session.approval_policy == "ask"
        assert session.services["execution"].name == ("host" if expected == "no-limit" else "sandbox")
        assert session.services["execution"].selected_mode_id == expected
    finally:
        session.shutdown()

    paths = Paths(project)
    paths.project.mkdir()
    (paths.project / "settings.json").write_text(json.dumps({"effort": "low"}))
    path = paths.private / "settings.json"
    assert not path.exists()

    settings = Settings.load(paths, {"execution": {"mode": "read-only"}})
    settings.save_user({"language": "zh-CN"})
    assert settings.get("execution.mode") == "read-only"
    assert json.loads(path.read_text())["execution"]["mode"] == expected
    assert Settings.load(Paths(tmp_path / "other-project")).get("execution.mode") == expected

    for previous in ({}, {"language": "zh-CN", "model": "faux/old"}):
        original = json.dumps(previous)
        path.write_text(original)
        assert Settings.load(paths).get("execution.mode") == expected
        assert Settings.load(paths, {"execution": {"mode": "no-limit"}}).get("execution.mode") == "no-limit"
        assert path.read_text() == original

    path.write_text("{}")
    monkeypatch.setattr("virgo.harness.settings.default_execution_mode", lambda: "no-limit")
    implicit = Settings.load(paths)
    implicit.save_user({"effort": "high"})
    assert implicit.get("execution.mode") == "no-limit" and json.loads(path.read_text()) == {"effort": "high"}


_OFFLINE_PERMISSIONS = {"readOnly": True, "workspaceOnly": True, "networkAllowed": False}


@pytest.mark.parametrize(("source", "config"), [
    ("override", {"sandbox": {"mode": "disabled"}}), ("override", {"sandbox": {"mode": "read-only"}}),
    ("override", {"sandbox": {"mode": "workspace-write"}}), ("user_file", {"sandbox": {"mode": "workspace-write"}}),
    ("user_file", {"sandbox": {"mode": "disabled"}, "permissions": {"preset": "read-only"}}),
    ("override", {"execution": {"provider": "sandbox"}}), ("override", {"execution": {"provider": "host"}}),
    ("override", {"permissions": {"preset": "workspace-edit"}}),
    ("override", {"permissions": {"presets": {"workspace-edit": {"networkAllowed": False}}}}),
    ("override", {"permissions": {"mode": "workspace-edit"}}), ("override", {"permissions": {"modes": {"custom": {}}}}),
    ("override", {"permissions": {"modes": "nope", "presets": {}}}),
    ("override", {"permissions": {"preset": "ask", "presets": {"ask": {"name": "Ask", **_OFFLINE_PERMISSIONS}}}}),
    ("override", {"permissions": {"modes": {"offline": {"name": "Offline", **_OFFLINE_PERMISSIONS}}, "presets": "nope"}}),
    ("user_file", {"workMode": "plan", "permissions": {"mode": "workspace-edit", "modes": {"offline": {"name": "Offline", **_OFFLINE_PERMISSIONS}}}}),
    ("override", {"permissions": {"allow": ["bash"]}}), ("override", {"permissions": {"deny": ["bash"]}}),
    ("override", {"permissions": {"readOnlyCommands": ["ls"]}}), ("override", {"permissions": {"approval": "yolo"}}),
    ("override", {"features": {"ask_user": False}}), ("override", {"features": {"permission": "ask"}}),
    ("override", {"plugins": {"plan": {"enabled": True}, "code_review": {"enabled": True}}}),
    ("override", {"extensions": "bad"}), ("override", {"extensions": {"mcp": True}}),
    ("override", {"extensions": {"mcp": {"enabled": "false"}}}), ("override", {"extensions": {"web": {"searchEnabled": 1}}}),
    ("override", {"extensions": {" ../mcp": {}}}), ("override", {"extensions": {"sub\\mcp": {}}}),
    ("override", {"extensions": {" ": {}}}), ("override", {"extensions": {"disabled": ["mcp"]}}),
    ("override", {"tui": "bad"}), ("override", {"tui": {"sessionGrouping": None}}), ("override", {"tui": {"sessionGrouping": "invalid"}}),
])
def test_retired_and_invalid_settings_rejected(project, source, config):
    paths = Paths(project)
    overrides = config
    if source == "user_file":
        (paths.private / "settings.json").write_text(json.dumps(config))
        overrides = None
    with pytest.raises(ValueError):
        Settings.load(paths, overrides)


@pytest.mark.parametrize("target", ["user", "project"])
@pytest.mark.parametrize("payload", ["{broken", "[]", '"string"'])
def test_corrupt_settings_files_rejected(project, target, payload):
    paths = Paths(project)
    path = (paths.private / "settings.json") if target == "user" else (paths.project / "settings.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError):
        Settings.load(paths)


def test_extension_tui_and_network_validation_and_persistence(project):
    assert parse_network(True) is True and parse_network(False) is False
    for invalid in (["public"], 1, "egress", None):
        with pytest.raises(ValueError, match="boolean"):
            parse_network(invalid)

    paths = Paths(project)
    assert Settings.load(paths).get("tui.sessionGrouping") == "workspace"
    loaded = Settings.load(paths, {
        "extensions": {"my.addon": {"enabled": False}},
        "tui": {"sessionGrouping": "none", "other": "keep"},
    })
    assert not loaded.extension_enabled("my.addon") and loaded.extension_enabled("mcp")
    assert loaded.get("tui.sessionGrouping") == "none" and loaded.get("tui.other") == "keep"

    loaded.save_user({"tui": {"sessionGrouping": "workspace", "other": "keep"}})
    assert json.loads((paths.private / "settings.json").read_text())["tui"] == {"sessionGrouping": "workspace", "other": "keep"}
    loaded.set("tui.sessionGrouping", "none")
    assert loaded.get("tui.sessionGrouping") == "none" and loaded.get("tui.other") == "keep"
    with pytest.raises(ValueError, match="tui\\.sessionGrouping"):
        loaded.set("tui.sessionGrouping", "invalid")
    with pytest.raises(ValueError, match="tui must be an object"):
        loaded.set("tui", "bad")
    assert loaded.get("tui.sessionGrouping") == "none"


def _save_settings_patch(cwd, key, value, started, read, release):
    from virgo.harness import settings as settings_module

    settings = Settings.load(Paths(cwd))
    original = settings_module.read_settings

    def read_then_wait(path):
        data = original(path)
        read.set()
        if release is not None and not release.wait(10):
            raise TimeoutError("test did not release settings writer")
        return data

    with patch.object(settings_module, "read_settings", read_then_wait):
        if started is not None:
            started.set()
        settings.save_user({key: value})


def test_concurrent_save_user_preserves_both_patches(project):
    ctx = multiprocessing.get_context("spawn")
    release = ctx.Event()
    first_read, second_started, second_read = ctx.Event(), ctx.Event(), ctx.Event()
    first = ctx.Process(target=_save_settings_patch, args=(project, "language", "zh-CN", None, first_read, release))
    second = ctx.Process(target=_save_settings_patch, args=(project, "effort", "high", second_started, second_read, None))
    first.start()
    try:
        assert first_read.wait(10)
        second.start()
        assert second_started.wait(10)
        assert not second_read.wait(0.3)
    finally:
        release.set()
        for worker in (first, second):
            if worker.pid is not None:
                worker.join(10)
                if worker.is_alive():
                    worker.kill()
                    worker.join()
    assert first.exitcode == second.exitcode == 0
    saved = json.loads((Paths(project).private / "settings.json").read_text())
    assert (saved["language"], saved["effort"]) == ("zh-CN", "high")


def test_save_user_and_language_respect_layer_precedence_and_untrusted_project(project, make_session, monkeypatch):
    paths = Paths(project)
    user_file = paths.private / "settings.json"
    user_file.write_text(json.dumps({"effort": "low", "custom": {"keep": True}}))
    paths.project.mkdir()
    (paths.project / "settings.json").write_text(json.dumps({"providers": {"demo": {"api": "openai"}}}))
    monkeypatch.setenv("VIRGO_MODEL", "faux/environment")

    overrides = {"language": "en", "execution": {"mode": "read-only"}}
    trusted = Settings.load(paths, overrides, trust_project_extensions=True)
    trusted.save_user({"language": "zh-CN", "model": "faux/user", "providers": {"demo": {"api": "anthropic"}}})
    assert json.loads(user_file.read_text()) == {
        "language": "zh-CN", "model": "faux/user", "effort": "low", "custom": {"keep": True},
        "providers": {"demo": {"api": "anthropic"}},
    }
    reloaded = Settings.load(paths, overrides, trust_project_extensions=True)
    assert trusted.data == reloaded.data and trusted.sources == reloaded.sources
    assert (trusted.get("language"), trusted.get("providers.demo.api"), trusted.get("model")) == (
        "en", "openai", "faux/environment",
    )

    untrusted = Settings.load(paths, {"execution": {"mode": "read-only"}}, trust_project_extensions=False)
    untrusted.save_user({"execution": {"mode": "no-limit"}, "providers": {"from-user": {"api": "openai"}}})
    assert untrusted.get("execution.mode") == "read-only"
    assert untrusted.get("providers") == {"demo": {"api": "anthropic"}, "from-user": {"api": "openai"}}
    assert Settings.load(paths).get("execution.mode") == "no-limit"

    session = make_session(settings={"language": "en"})
    session.prompt("/language zh-CN")
    session.settings.save_user({"custom": {"keep": True}})
    assert session.translator.language == session.settings.get("language") == "zh-CN"
    assert Settings.load(session.paths, {"language": "en"}).get("language") == "en"
    assert Settings.load(session.paths).get("language") == "zh-CN"


def test_session_set_preserves_defaults_tracks_sources_and_survives_user_shape_change(project):
    paths = Paths(project)
    defaults = deep_merge(DEFAULTS, {"custom": {"first": 1, "second": 2}})
    settings = Settings(defaults, paths)
    settings.set("custom.display.compact", True)
    settings.save_user({"custom": "saved default"})
    assert settings.get("custom") == {"display": {"compact": True}} and Settings.load(paths).get("custom") == "saved default"

    settings.set("custom", {"active": 3})
    settings.set("custom.active", 4)
    settings.save_user({"effort": "high"})
    assert defaults["custom"] == {"first": 1, "second": 2} and settings.get("custom") == {"active": 4}
    assert {k: v for k, v in settings.sources.items() if k.startswith("custom")} == {
        "custom": "session", "custom.active": "session",
    }
    settings.set("custom", {"last": 5})
    assert {k: v for k, v in settings.sources.items() if k.startswith("custom")} == {
        "custom": "session", "custom.last": "session",
    }
