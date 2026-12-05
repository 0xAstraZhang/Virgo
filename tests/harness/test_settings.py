"""Settings locations, environment overrides, and explicit approval migration."""

from __future__ import annotations

import copy
import json
import multiprocessing
from pathlib import Path
from unittest.mock import patch

import pytest

from virgo.harness.session import AgentSession
from virgo.harness.settings import Paths, Settings, UserSettingsPatch


def test_default_user_and_project_directories(project, tmp_path, monkeypatch):
    monkeypatch.delenv("VIRGO_HOME")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    paths = Paths(project)
    assert paths.user == tmp_path / ".virgo"
    assert paths.project == project / ".virgo"


def test_home_and_model_overrides(project, tmp_path, monkeypatch):
    user = tmp_path / "custom-user"
    user.mkdir()
    (user / "private").mkdir(parents=True, exist_ok=True)
    (user / "private" / "settings.json").write_text(json.dumps({"model": "faux/user", "effort": "low"}))
    state = project / ".virgo"
    state.mkdir()
    (state / "settings.json").write_text(json.dumps({"model": "faux/project"}))
    monkeypatch.setenv("VIRGO_HOME", str(user))
    paths = Paths(project)
    assert paths.user == user
    assert Settings.load(paths).get("model") == "faux/project"
    monkeypatch.setenv("VIRGO_MODEL", "faux/environment")
    settings = Settings.load(paths)
    assert settings.get("model") == "faux/environment"
    assert settings.get("effort") == "low"
    assert Settings.load(paths, {"model": "faux/explicit"}).get("model") == "faux/explicit"


@pytest.mark.parametrize("trusted", [False, True])
@pytest.mark.parametrize("local_model", [None, "faux/project"])
def test_subagent_model_belongs_to_user_settings(project, trusted, local_model):
    paths = Paths(project)
    paths.project.mkdir()
    (paths.project / "settings.json").write_text(json.dumps({
        "subagents": {"model": local_model, "maxTurns": 7},
    }))
    settings = Settings.load(paths, trust_project_extensions=trusted)
    assert settings.get("subagents.model") is None
    assert settings.sources["subagents.model"] == "default"
    settings.save_user({"subagents": {"model": "faux/owner/child"}})
    overrides = {"subagents": {"model": "faux/startup", "effort": "high"}}
    settings = Settings.load(paths, overrides, trust_project_extensions=trusted)
    assert settings.get("subagents") == {
        "model": "faux/owner/child", "effort": "high",
    }
    assert settings.sources["subagents.model"] == "user"
    assert "subagents.model" in " ".join(settings.migration_warnings)
    assert overrides["subagents"]["model"] == "faux/startup"
    settings.save_user({"subagents": {"model": "deepseek-chat"}})
    assert Settings.load(paths).get("subagents.model") == "deepseek-chat"
    settings.save_user({"subagents": {"model": None}})
    assert Settings.load(paths).get("subagents.model") is None


@pytest.mark.parametrize("key", ["maxTurns", "maxTotalTurns"])
def test_retired_subagent_turn_settings_are_ignored_on_load_and_rejected_on_write(project, key):
    paths = Paths(project)
    user_settings = paths.private / "settings.json"
    user_settings.write_text(json.dumps({"subagents": {key: 1}}))
    settings = Settings.load(paths)
    assert key not in settings.get("subagents")
    assert any(f"subagents.{key}" in notice for notice in settings.migration_warnings)
    with pytest.raises(ValueError, match=key):
        settings.set(f"subagents.{key}", 3)
    with pytest.raises(ValueError, match=key):
        settings.save_user({"subagents": {key: 3}})
    assert json.loads(user_settings.read_text()) == {"subagents": {key: 1}}


@pytest.mark.parametrize("model", [False, 4, {}, "", "   ", "/child", "faux/", " faux/child", "faux/ch ild"])
def test_subagent_model_rejects_invalid_setting_without_saving(project, model):
    paths = Paths(project)
    settings = Settings.load(paths)
    with pytest.raises(ValueError, match=r"subagents\.model"):
        settings.save_user({"subagents": {"model": model}})
    assert not (paths.private / "settings.json").exists()


def test_save_user_removes_provider_keys_and_prunes_only_newly_empty_parents(project):
    paths = Paths(project)
    path = paths.private / "settings.json"
    path.write_text(json.dumps({"effort": "low", "providers": {
        "deepseek": {"baseUrl": "https://old.invalid", "apiKeyEnv": "MY_API_KEY"}, "xai": {"api": "openai"},
    }}))
    settings = Settings.load(paths)
    settings.save_user(UserSettingsPatch({"model": "xai/grok-4.3"}, {"xai": ("api",), "deepseek": ("baseUrl",)}))
    saved = {"effort": "low", "model": "xai/grok-4.3", "providers": {"deepseek": {"apiKeyEnv": "MY_API_KEY"}}}
    assert json.loads(path.read_text()) == saved
    assert settings.data == Settings.load(paths).data

    settings.save_user(UserSettingsPatch({}, {"deepseek": ("apiKeyEnv",)}))
    del saved["providers"]
    assert json.loads(path.read_text()) == saved
    assert settings.data == Settings.load(paths).data


def test_save_user_removal_preserves_trusted_project_and_startup_values(project):
    paths = Paths(project)
    path = paths.private / "settings.json"
    path.write_text(json.dumps({"providers": {"deepseek": {"baseUrl": "https://old.invalid", "api": "anthropic"}}}))
    paths.project.mkdir()
    (paths.project / "settings.json").write_text(json.dumps({"providers": {"deepseek": {
        "baseUrl": "https://api.deepseek.com", "headers": {"X-Project": "keep"},
    }}}))
    overrides = {"providers": {"deepseek": {"api": "openai"}}}
    settings = Settings.load(paths, overrides, trust_project_extensions=True)
    settings.save_user(UserSettingsPatch({}, {"deepseek": ("api", "baseUrl")}))
    assert json.loads(path.read_text()) == {}
    assert settings.data == Settings.load(paths, overrides, trust_project_extensions=True).data


def test_save_user_failed_validation_keeps_keys_on_disk_and_in_session(project):
    paths = Paths(project)
    path = paths.private / "settings.json"
    path.write_text(json.dumps({"providers": {"deepseek": {"baseUrl": "https://old.invalid"}}}))
    settings = Settings.load(paths)
    previous_disk = path.read_bytes()
    previous_data = copy.deepcopy(settings.data)
    with pytest.raises(ValueError, match="budget.maxModelCalls"):
        settings.save_user(UserSettingsPatch({"budget": {"maxModelCalls": 0}}, {"deepseek": ("baseUrl",)}))
    assert path.read_bytes() == previous_disk
    assert settings.data == previous_data


@pytest.mark.parametrize(
    "configured",
    [pytest.param(None, id="none"), "default", "accept-edits", "yolo"],
)
def test_permission_defaults_and_saved_mode_migration(project, configured):
    """Default execution mode uses ask approval, and retired permissions.mode values fail loudly."""
    if configured is not None:
        with pytest.raises(ValueError, match="(?i)retired|execution\\.mode"):
            AgentSession(project, model="faux/test", session=None, refresh_models=False, extensions=False,
                         settings={"permissions": {"mode": configured}})
        return
    session = AgentSession(project, model="faux/test", session=None, refresh_models=False, extensions=False)
    try:
        from virgo.execution import default_execution_mode

        expected_mode = default_execution_mode()
        assert session.approval_policy == "ask"
        assert session.services["execution"].name == ("host" if expected_mode == "no-limit" else "sandbox")
        assert session.services["execution"].selected_mode_id == expected_mode
    finally:
        session.shutdown()


def test_legacy_permission_keys_read_through_the_canonical_spelling(project, tmp_path, monkeypatch):
    """Retired permissions.mode/modes keys fail clearly instead of silently migrating."""
    user = tmp_path / "legacy-user"
    user.mkdir()
    (user / "private").mkdir(parents=True, exist_ok=True)
    (user / "private" / "settings.json").write_text(json.dumps({
        "workMode": "plan",
        "permissions": {"mode": "workspace-edit", "modes": {"offline": {
            "name": "Offline", "readOnly": True, "workspaceOnly": True, "networkAllowed": False}}}}))
    monkeypatch.setenv("VIRGO_HOME", str(user))
    with pytest.raises(ValueError, match="Retired permissions setting.*execution\\.mode"):
        Settings.load(Paths(project))


def test_home_directory_is_not_reread_as_project_settings(tmp_path, monkeypatch):
    """Launching from the Virgo home must not reject the user's own settings."""
    home = tmp_path / "home"
    monkeypatch.delenv("VIRGO_HOME")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    state = home / ".virgo"
    (state / "private").mkdir(parents=True)
    (state / "private" / "settings.json").write_text(json.dumps({
        "model": "faux/user",
        "execution": {"mode": "workspace-edit"},
    }))
    paths = Paths(home)
    assert paths.user == paths.project
    settings = Settings.load(paths)
    assert settings.get("model") == "faux/user"
    assert settings.get("execution.mode") == "workspace-edit"
    assert not settings.migration_warnings


def test_project_layer_still_rejects_grants_when_the_paths_differ(project, tmp_path):
    home = tmp_path / "home"
    (home / "private").mkdir(parents=True, exist_ok=True)
    (home / "private" / "settings.json").write_text(json.dumps({"execution": {"mode": "workspace-edit"}}))
    (project / ".virgo").mkdir()
    (project / ".virgo/settings.json").write_text(json.dumps({"permissions": {"approval": "never"}}))
    with pytest.raises(ValueError, match="Project permissions"):
        Settings.load(Paths(project))


_OFFLINE_PERMISSIONS = {"readOnly": True, "workspaceOnly": True, "networkAllowed": False}


@pytest.mark.parametrize("permissions", [
    {"modes": "nope", "presets": {}},
    {"preset": "ask", "presets": {"ask": {"name": "Ask", **_OFFLINE_PERMISSIONS}}},
    {"modes": {"offline": {"name": "Offline", **_OFFLINE_PERMISSIONS}}, "presets": "nope"},
], ids=["invalid-modes", "reserved-preset", "invalid-presets"])
def test_retired_permission_presets_fail_at_load(project, permissions):
    with pytest.raises(ValueError, match=r"Retired permissions setting.*execution\.mode"):
        Settings.load(Paths(project), {"permissions": permissions})


def test_retired_task_configuration_is_ignored_with_a_notice(project, tmp_path, monkeypatch):
    user = tmp_path / "retired-user"
    user.mkdir()
    (user / "private").mkdir(parents=True, exist_ok=True)
    (user / "private" / "settings.json").write_text(json.dumps({
        "plan": True,
        "profile": "minimal",
        "workMode": "plan",
    }))
    monkeypatch.setenv("VIRGO_HOME", str(user))
    settings = Settings.load(Paths(project))
    assert settings.get("plan") is None
    assert settings.get("profile") is None
    notices = "\n".join(settings.migration_warnings)
    for name in ("plan", "profile", "workMode"):
        assert name in notices


@pytest.mark.parametrize(("selection", "expected"), [(True, True), (False, False)])
def test_network_boolean_setting_parsed(selection, expected):
    from virgo.execution_policy import parse_network

    assert parse_network(selection) is expected


@pytest.mark.parametrize("invalid", [["public"], ["egress"], ["ingress", True], 1, "egress", None])
def test_invalid_network_values_rejected(invalid):
    from virgo.execution_policy import parse_network

    with pytest.raises(ValueError, match="boolean"):
        parse_network(invalid)


def test_unselected_legacy_presets_cannot_widen_to_no_limit(project):
    config = {"permissions": {"presets": {"workspace-edit": {"networkAllowed": False}}}}
    with pytest.raises(ValueError, match="execution\\.mode"):
        Settings.load(Paths(project), config)


@pytest.mark.parametrize(("saved", "override"), [("no-limit", "workspace-edit"), ("read-only", "read-only")])
def test_explicit_sandbox_override_keeps_its_boundary_with_a_saved_mode(project, saved, override):
    paths = Paths(project)
    (paths.private / "settings.json").write_text(json.dumps({"execution": {"mode": saved}}))
    with pytest.raises(ValueError, match="Unsupported execution setting.*provider"):
        Settings.load(paths, {"execution": {"provider": "sandbox"}})
    settings = Settings.load(paths, {"execution": {"mode": override}})
    assert settings.get("execution.mode") == override


@pytest.mark.parametrize(("config", "explicit"), [
    ({"permissions": {"presets": {"offline": {"name": "Offline", "readOnly": True,
                                              "workspaceOnly": True, "networkAllowed": False}}}},
     None),
    ({"sandbox": {"mode": "disabled"}, "permissions": {"preset": "read-only"}}, None),
    ({"sandbox": {"mode": "workspace-write"}}, "read-only"),
])
def test_native_settings_migrate_from_the_effective_main_policy(project, config, explicit):
    """Legacy sandbox/permissions.preset configs fail loudly instead of silently migrating."""
    paths = Paths(project)
    (paths.private / "settings.json").write_text(json.dumps(config))
    overrides = {"execution": {"mode": explicit}} if explicit else None
    with pytest.raises(ValueError, match="execution\\.mode"):
        Settings.load(paths, overrides)


@pytest.mark.parametrize("previous", [{}, {"language": "zh-CN", "model": "faux/old"}])
def test_upgraded_user_keeps_previous_implicit_workspace_boundary(project, previous):
    from virgo.execution import default_execution_mode

    expected = default_execution_mode()
    paths = Paths(project)
    path = paths.private / "settings.json"
    original = json.dumps(previous)
    path.write_text(original)
    assert Settings.load(paths).get("execution.mode") == expected
    assert Settings.load(paths, {"execution": {"mode": "no-limit"}}).get("execution.mode") == "no-limit"
    assert path.read_text() == original


def test_first_user_save_preserves_fresh_default_across_projects_and_cli_overrides(project, tmp_path):
    from virgo.execution import default_execution_mode

    expected = default_execution_mode()
    paths = Paths(project)
    paths.project.mkdir()
    (paths.project / "settings.json").write_text(json.dumps({"effort": "low"}))
    assert Settings.load(paths).get("execution.mode") == expected
    path = paths.private / "settings.json"
    assert not path.exists()
    settings = Settings.load(paths, {"execution": {"mode": "read-only"}})
    settings.save_user({"language": "zh-CN"})
    assert settings.get("execution.mode") == "read-only"
    assert json.loads(path.read_text())["execution"]["mode"] == expected
    assert Settings.load(Paths(tmp_path / "other-project")).get("execution.mode") == expected


def test_extension_settings_validate_ids_and_switches(project):
    settings = Settings.load(Paths(project), {"extensions": {"my.addon": {"enabled": False}}})
    assert not settings.extension_enabled("my.addon")
    assert settings.extension_enabled("todo")

    for invalid in (
        {"extensions": "bad"},
        {"extensions": {"todo": True}},
        {"extensions": {"todo": {"enabled": "false"}}},
        {"extensions": {"custom": {"enabled": None}}},
        {"extensions": {"web": {"searchEnabled": 1}}},
        {"extensions": {" ../todo": {}}},
        {"extensions": {"sub\\todo": {}}},
        {"extensions": {" ": {}}},
        {"extensions": {"disabled": ["todo"]}},
        {"plugins": {"plan": {"enabled": True}, "code_review": {"enabled": True}}},
    ):
        with pytest.raises(ValueError):
            Settings.load(Paths(project), invalid)


def test_tui_session_grouping_defaults_validation_and_sibling_preservation(project):
    paths = Paths(project)
    default_settings = Settings.load(paths)
    assert default_settings.get("tui.sessionGrouping") == "workspace"

    for grouping in ("workspace", "none"):
        loaded = Settings.load(paths, {"tui": {"sessionGrouping": grouping, "other": "keep"}})
        assert loaded.get("tui.sessionGrouping") == grouping
        assert loaded.get("tui.other") == "keep"

    loaded.save_user({"tui": {"sessionGrouping": "workspace", "other": "keep"}})
    saved = json.loads((paths.private / "settings.json").read_text())
    assert saved["tui"] == {"sessionGrouping": "workspace", "other": "keep"}

    loaded.set("tui.sessionGrouping", "none")
    assert loaded.get("tui.sessionGrouping") == "none"
    assert loaded.get("tui.other") == "keep"

    with pytest.raises(ValueError, match="tui\\.sessionGrouping"):
        loaded.set("tui.sessionGrouping", "invalid")
    assert loaded.get("tui.sessionGrouping") == "none"

    with pytest.raises(ValueError, match="tui must be an object"):
        loaded.set("tui", "bad")
    assert loaded.get("tui.sessionGrouping") == "none"

    for invalid in (
        {"tui": "bad"},
        {"tui": {"sessionGrouping": None}},
        {"tui": {"sessionGrouping": "invalid"}},
    ):
        with pytest.raises(ValueError):
            Settings.load(paths, invalid)


@pytest.mark.parametrize("legacy_features", [
    {"ask_user": False},
    {"diagnostics": False},
    {"fetch": False},
    {"permission": "ask"},
    {"auto_review": True},
    {"mcp": True},
])
def test_legacy_features_settings_are_retired_with_error(project, legacy_features):
    with pytest.raises(ValueError, match="Legacy 'features' settings are retired"):
        Settings.load(Paths(project), {"features": legacy_features})


@pytest.mark.parametrize("retired_config", [
    {"sandbox": {"mode": "disabled"}},
    {"sandbox": {"mode": "read-only"}},
    {"sandbox": {"mode": "workspace-write"}},
    {"execution": {"provider": "sandbox"}},
    {"execution": {"provider": "host"}},
    {"permissions": {"preset": "workspace-edit"}},
    {"permissions": {"presets": {"custom": {}}}},
    {"permissions": {"mode": "workspace-edit"}},
    {"permissions": {"modes": {"custom": {}}}},
    {"permissions": {"allow": ["bash"]}},
    {"permissions": {"deny": ["bash"]}},
    {"permissions": {"readOnlyCommands": ["ls"]}},
])
def test_retired_execution_and_permission_settings_rejected(project, retired_config):
    with pytest.raises(ValueError, match="execution\\.mode"):
        Settings.load(Paths(project), retired_config)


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
    first = ctx.Process(target=_save_settings_patch,
                        args=(project, "language", "zh-CN", None, first_read, release))
    second = ctx.Process(target=_save_settings_patch,
                         args=(project, "effort", "high", second_started, second_read, None))
    first.start()
    try:
        assert first_read.wait(10)
        second.start()
        assert second_started.wait(10)
        # An unlocked writer would now read the same snapshot and lose a patch.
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


def test_saving_user_defaults_respects_loaded_layers(project, monkeypatch):
    paths = Paths(project)
    user_file = paths.private / "settings.json"
    user_file.write_text(json.dumps({"effort": "low", "custom": {"keep": True}}))
    paths.project.mkdir()
    (paths.project / "settings.json").write_text(json.dumps({"providers": {"demo": {"api": "openai"}}}))
    monkeypatch.setenv("VIRGO_MODEL", "faux/environment")
    overrides = {"language": "en"}
    settings = Settings.load(paths, overrides, trust_project_extensions=True)
    settings.save_user({"language": "zh-CN", "model": "faux/user", "providers": {"demo": {"api": "anthropic"}}})

    assert json.loads(user_file.read_text()) == {
        "language": "zh-CN", "model": "faux/user", "effort": "low", "custom": {"keep": True},
        "providers": {"demo": {"api": "anthropic"}},
    }
    reloaded = Settings.load(paths, overrides, trust_project_extensions=True)
    assert settings.data == reloaded.data
    assert settings.sources == reloaded.sources
    assert settings.get("language") == "en"
    assert settings.get("providers.demo.api") == "openai"
    assert settings.get("model") == "faux/environment"
    assert Settings.load(paths).get("language") == "zh-CN"


def test_language_command_changes_active_session_despite_startup_default(make_session):
    session = make_session(settings={"language": "en"})
    session.prompt("/language zh-CN")
    session.settings.save_user({"custom": {"keep": True}})
    assert session.translator.language == session.settings.get("language") == "zh-CN"
    assert Settings.load(session.paths, {"language": "en"}).get("language") == "en"
    assert Settings.load(session.paths).get("language") == "zh-CN"


def test_saving_user_default_keeps_startup_execution_mode_and_untrusted_provider_filter(project):
    paths = Paths(project)
    paths.project.mkdir()
    (paths.project / "settings.json").write_text(json.dumps({"providers": {"from-project": {"api": "openai"}}}))
    settings = Settings.load(paths, {"execution": {"mode": "read-only"}})
    settings.save_user({"execution": {"mode": "no-limit"}, "providers": {"from-user": {"api": "openai"}}})
    assert settings.get("execution.mode") == "read-only"
    assert settings.get("providers") == {"from-user": {"api": "openai"}}
    assert Settings.load(paths).get("execution.mode") == "no-limit"


def test_explicit_session_setting_survives_user_layer_shape_change(project):
    paths = Paths(project)
    settings = Settings.load(paths)
    settings.set("custom.display.compact", True)
    settings.save_user({"custom": "saved default"})
    assert settings.get("custom") == {"display": {"compact": True}}
    assert Settings.load(paths).get("custom") == "saved default"


def test_saving_with_implicit_platform_mode_uses_loaded_platform_default(project, monkeypatch):
    paths = Paths(project)
    (paths.private / "settings.json").write_text("{}")
    monkeypatch.setattr("virgo.harness.settings.default_execution_mode", lambda: "no-limit")
    settings = Settings.load(paths)
    settings.save_user({"effort": "high"})
    assert settings.get("execution.mode") == "no-limit"
    assert json.loads((paths.private / "settings.json").read_text()) == {"effort": "high"}


def test_session_replacement_preserves_constructor_defaults_and_tracks_sources(project):
    from virgo.harness.settings import DEFAULTS, deep_merge

    paths = Paths(project)
    defaults = deep_merge(DEFAULTS, {"custom": {"first": 1, "second": 2}})
    settings = Settings(defaults, paths)
    settings.set("custom", {"active": 3})
    settings.set("custom.active", 4)
    settings.save_user({"effort": "high"})
    assert defaults["custom"] == {"first": 1, "second": 2}
    assert settings.get("custom") == {"active": 4}
    assert {k: v for k, v in settings.sources.items() if k.startswith("custom")} == {
        "custom": "session", "custom.active": "session"
    }
    settings.set("custom", {"last": 5})
    assert {k: v for k, v in settings.sources.items() if k.startswith("custom")} == {
        "custom": "session", "custom.last": "session"
    }
