"""Settings precedence with user-owned authorization and untrusted-project stripping."""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..execution import default_execution_mode
from ..execution_policy import DEFAULT_MODES, normalize_approval_policy
from ..file_access import same_directory
from ..i18n import DEFAULT_LANGUAGE
from ..paths import Paths, atomic_text_writer, read_settings, sidecar_lock, startup_language

REMOVED_FEATURES = frozenset({
    "schedule", "workflow", "team", "tasks", "memory", "goal", "plan", "code_review", "workMode", "profile",
})
FORBIDDEN_PROJECT_KEYS = ("sandbox", "execution", "permissions")
UNTRUSTED_PROJECT_KEYS = ("hooks", "mcpServers", "providers", "plugins", "extensions", "shell", "search", "fetch")
SAFE_UNTRUSTED_PROJECT_KEYS = (
    "language", "model", "effort", "maxTokens", "budget", "compaction", "retry", "anthropic", "subagents", "tui",
)

DEFAULTS: dict[str, Any] = {
    "language": DEFAULT_LANGUAGE,
    "execution": {"mode": "workspace-edit"},
    "model": "anthropic/claude-opus-5-5",
    "effort": None,
    "maxTokens": None,
    "providers": {},
    "permissions": {"approval": "ask", "confirmHighRisk": False},
    "hooks": {},
    "shell": {"executable": "auto"},
    "extensions": {},
    "budget": {"maxModelCalls": None},
    "compaction": {"enabled": True, "pruneRatio": 0.6, "triggerRatio": 0.8, "keepRecentTokens": 20000, "triggerTokens": None},
    "retry": {"maxRetries": 3, "fallbackModel": None, "maxWaitSeconds": 120},
    "anthropic": {"fallbacks": True, "thinkingDisplay": "summarized", "thinkingBinding": True},
    "fetch": {"mode": "auto", "backend": "http", "timeout": 20, "maxBytes": 2097152, "maxUses": None, "maxContentTokens": 8000},
    "search": {"mode": "auto", "backend": "duckduckgo", "timeout": 15, "maxUses": None},
    "subagents": {"model": None, "effort": None},
    "tui": {"sessionGrouping": "workspace"},
}


def deep_merge(base: dict, over: dict, *layers: dict) -> dict:
    """Apply layers in precedence order, detaching nested values from their sources."""
    out = copy.deepcopy(base)
    for layer in (over, *layers):
        for key, value in (layer or {}).items():
            if isinstance(value, dict) and isinstance(out.get(key), dict):
                out[key] = deep_merge(out[key], value)
            else:
                out[key] = copy.deepcopy(value)
    return out


@dataclass
class UserSettingsPatch:
    """User-layer writes and removals to apply in one settings file replacement."""

    values: dict
    remove_provider_keys: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _remove_provider_keys(data: dict, provider: str, keys: tuple[str, ...]) -> None:
    providers = data.get("providers")
    config = providers.get(provider) if isinstance(providers, dict) else None
    if not isinstance(config, dict) or config.keys().isdisjoint(keys):
        return
    for key in keys:
        config.pop(key, None)
    if not config:
        del providers[provider]
        if not providers:
            del data["providers"]


def _reject_retired_execution(layer: dict) -> None:
    """Fail loudly on retired execution/sandbox/permission keys (no silent migration)."""
    if "sandbox" in layer:
        raise ValueError(
            "Legacy 'sandbox' settings are retired. Configure execution.mode "
            "('workspace-edit', 'read-only', or 'no-limit') instead."
        )
    execution = layer.get("execution")
    if execution is not None:
        if not isinstance(execution, dict):
            raise ValueError("execution must be an object with 'mode' ('workspace-edit', 'read-only', or 'no-limit')")
        unknown = set(execution) - {"mode"}
        if unknown:
            raise ValueError(
                f"Unsupported execution setting(s): {', '.join(sorted(unknown))}. "
                "Use execution.mode ('workspace-edit', 'read-only', or 'no-limit') instead."
            )
    permissions = layer.get("permissions")
    if permissions is not None:
        _validate_permissions(permissions)


def _retired_subagent_limits(subagents: object, notices: list[str] | None = None) -> None:
    """Ignore old settings during load; reject new writes through the settings API."""
    if not isinstance(subagents, dict):
        return
    for key in ("maxTurns", "maxTotalTurns"):
        if key in subagents:
            message = f"subagents.{key} is retired. Subagents run without a turn limit."
            if notices is None:
                raise ValueError(message)
            notices.append(message)
            del subagents[key]


def _normalize_layer(layer: dict, notices: list[str]) -> dict:
    """Validate and normalize non-execution settings for one configuration source."""
    if not isinstance(layer, dict):
        raise ValueError("settings must be a JSON object")
    out = copy.deepcopy(layer)
    _reject_retired_execution(out)
    _retired_subagent_limits(out.get("subagents"), notices)
    if "plugins" in out or "features" in out:
        key = "plugins" if "plugins" in out else "features"
        raise ValueError(f"Legacy '{key}' settings are retired. Configure extensions.<id>.enabled instead.")
    for name in sorted(REMOVED_FEATURES.intersection(out)):
        out.pop(name)
        notices.append(f"The retired {name} configuration is ignored; existing data is preserved.")
    return out


def _validate_permissions(value: object) -> None:
    if not isinstance(value, dict):
        raise ValueError("permissions must be an object")
    retired = {"mode", "modes", "preset", "presets", "readOnlyCommands", "allow", "deny"}
    hit = sorted(retired.intersection(value))
    if hit:
        names = ", ".join(f"permissions.{key}" for key in hit)
        verb = "is" if len(hit) == 1 else "are"
        raise ValueError(
            f"Retired permissions setting(s): {names} {verb} retired. "
            "Configure execution.mode ('workspace-edit', 'read-only', or 'no-limit') and "
            "permissions.approval ('ask' or 'never') instead."
        )
    unknown = set(value) - {"approval", "confirmHighRisk"}
    if unknown:
        raise ValueError(f"Unknown permissions setting(s): {', '.join(sorted(unknown))}")
    if "approval" in value:
        normalize_approval_policy(value["approval"])
    if "confirmHighRisk" in value and not isinstance(value["confirmHighRisk"], bool):
        raise ValueError("permissions.confirmHighRisk must be a boolean")


def _validate_extensions(value: object) -> None:
    if not isinstance(value, dict):
        raise ValueError("extensions must be an object")
    for name, config in value.items():
        if name == "trustedProjects":
            continue
        if name == "disabled" and isinstance(config, list):
            raise ValueError("extensions.disabled is retired. Set extensions.<id>.enabled to false instead.")
        if not name.strip() or "/" in name or "\\" in name:
            raise ValueError(f"Invalid extension ID: {name!r}")
        if not isinstance(config, dict):
            raise ValueError(f"extensions.{name} must be an object")
        boolean_keys = ("enabled", "searchEnabled", "fetchEnabled") if name == "web" else ("enabled",)
        for key in boolean_keys:
            if key in config and not isinstance(config[key], bool):
                raise ValueError(f"extensions.{name}.{key} must be a boolean")


def _validate(data: dict) -> None:
    _reject_retired_execution(data)
    execution = data.get("execution")
    if (not isinstance(execution, dict) or set(execution) != {"mode"}
            or not isinstance(execution["mode"], str) or execution["mode"] not in DEFAULT_MODES):
        raise ValueError("execution.mode must be read-only, workspace-edit or no-limit")
    if "extensions" in data:
        _validate_extensions(data["extensions"])
    budget = data.get("budget", {})
    if not isinstance(budget, dict):
        raise ValueError("budget must be an object")
    calls = budget.get("maxModelCalls")
    if calls is not None and (type(calls) is not int or calls < 1):
        raise ValueError("budget.maxModelCalls must be null or a positive integer")
    subagents = data["subagents"]
    if not isinstance(subagents, dict):
        raise ValueError("subagents must be an object")
    _retired_subagent_limits(subagents)
    model = subagents.get("model")
    if model is not None and (not isinstance(model, str) or not re.fullmatch(r"[^/\s]+(?:/[^/\s]+)*", model)):
        raise ValueError("subagents.model must be null or a model ID, optionally prefixed by a provider")
    effort = subagents.get("effort")
    if effort is not None and (not isinstance(effort, str) or not effort.strip()):
        raise ValueError("subagents.effort must be null or a reasoning level")
    tui = data.get("tui", {})
    if not isinstance(tui, dict):
        raise ValueError("tui must be an object")
    grouping = tui.get("sessionGrouping")
    if not isinstance(grouping, str) or grouping not in {"workspace", "none"}:
        raise ValueError("tui.sessionGrouping must be 'workspace' or 'none'")


def _trusted_projects(user: dict) -> set[Path]:
    extensions = user.get("extensions", {})
    if not isinstance(extensions, dict):
        raise ValueError("extensions must be an object")
    paths = extensions.get("trustedProjects", [])
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        raise ValueError("extensions.trustedProjects must be a list of absolute project paths in user settings")
    resolved = set()
    for path in paths:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            raise ValueError("extensions.trustedProjects entries must be absolute project paths")
        resolved.add(candidate.resolve())
    return resolved


def _set_path(data: dict, dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    for part in parts[:-1]:
        if not isinstance(data.get(part), dict):
            data[part] = {}
        data = data[part]
    data[parts[-1]] = value


def _setting_paths(value: Any, prefix: str = ""):
    if isinstance(value, dict):
        for key, child in value.items():
            dotted = f"{prefix}.{key}" if prefix else key
            yield dotted
            yield from _setting_paths(child, dotted)


def _record_session_source(sources: dict[str, str], dotted: str, value: Any) -> None:
    # A set replaces its whole subtree. Its ancestors now include a session value.
    for key in tuple(sources):
        if key.startswith(dotted + "."):
            del sources[key]
    sources.update(dict.fromkeys(_setting_paths(value, dotted), "session"))
    while dotted:
        sources[dotted] = "session"
        dotted = dotted.rpartition(".")[0]


class Settings:
    def __init__(self, data: dict, paths: Paths):
        self.data = copy.deepcopy(data)
        self.paths = paths
        self._defaults = data
        self._project: dict = {}
        self._environment: dict = {}
        self._session_values: dict[str, Any] = {}
        self.overrides: dict = {}
        self.sources: dict[str, str] = {}
        self.migration_warnings: list[str] = []
        self.project_extensions_trusted = False

    startup_language = staticmethod(startup_language)

    @classmethod
    def load(cls, paths: Paths, overrides: dict | None = None, *,
             trust_project_extensions: bool = False) -> Settings:
        notices: list[str] = []
        user = read_settings(paths.private / "settings.json") or {}
        shared_settings = same_directory(paths.project, paths.user) or same_directory(paths.project, paths.private)
        project = {} if shared_settings else (read_settings(paths.project / "settings.json") or {})
        trusted = _trusted_projects(user)
        project_trusted = bool(trust_project_extensions or (paths.cwd in trusted))
        for key in FORBIDDEN_PROJECT_KEYS:
            if project.get(key):
                raise ValueError(f"Project {key} configuration is not permitted; execution authority belongs in user settings or startup overrides")
            project.pop(key, None)
        # R5: Strip untrusted project hooks, mcpServers, providers, extensions,
        # shell, search, and fetch BEFORE merging onto user settings so an
        # untrusted repo cannot wipe user config, hijack shell.executable or
        # providers.baseUrl, exfiltrate env vars via apiKeyEnv, or override web caps.
        if project and not project_trusted:
            stripped = [key for key in UNTRUSTED_PROJECT_KEYS if key in project]
            for key in stripped:
                project.pop(key, None)
            if stripped:
                notices.append(
                    f"Ignored untrusted project settings ({', '.join(stripped)}); "
                    "add this directory to extensions.trustedProjects or pass --trust-project-extensions to enable them."
                )
        user = _normalize_layer(user, notices)
        project = _normalize_layer(project, notices)
        normalized_overrides = _normalize_layer(overrides or {}, notices)
        for layer in (project, normalized_overrides):
            subagents = layer.get("subagents", {})
            if not isinstance(subagents, dict):
                raise ValueError("subagents must be an object")
            if "model" in subagents:
                subagents.pop("model")
                notices.append("Ignored project/runtime subagents.model. Set subagents.model in user settings.")
            extension_config = layer.get("extensions", {})
            if isinstance(extension_config, dict) and "trustedProjects" in extension_config:
                extension_config.pop("trustedProjects", None)
                notices.append("Project/runtime extensions.trustedProjects is ignored. Trust must come from user settings or --trust-project-extensions.")
        explicit_mode = any(isinstance(layer.get("execution"), dict) and "mode" in layer["execution"]
                            for layer in (user, normalized_overrides))
        platform_defaults = {} if explicit_mode else {"execution": {"mode": default_execution_mode()}}
        env_model = os.environ.get("VIRGO_MODEL")
        settings = cls(deep_merge(DEFAULTS, platform_defaults), paths)
        settings._project = project
        settings._environment = {"model": env_model} if env_model else {}
        settings.overrides = normalized_overrides
        settings.data, settings.sources = settings._resolve(user)
        settings.migration_warnings = list(dict.fromkeys(notices))
        settings.project_extensions_trusted = project_trusted
        return settings

    def _resolve(self, user: dict) -> tuple[dict, dict[str, str]]:
        layers = (
            ("default", self._defaults), ("user", user), ("project", self._project),
            ("environment", self._environment), ("startup", self.overrides),
        )
        data = deep_merge(*(layer for _, layer in layers))
        sources = {}

        for source, layer in layers:
            sources.update(dict.fromkeys(_setting_paths(layer), source))
        sources = {key: sources[key] for key in _setting_paths(data)}
        for dotted, value in self._session_values.items():
            _set_path(data, dotted, copy.deepcopy(value))
            _record_session_source(sources, dotted, value)
        _validate(data)
        return data, sources

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur if cur is not None else default

    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        checked = parts[0] in {"permissions", "execution", "sandbox", "extensions", "subagents", "tui"}
        data = copy.deepcopy(self.data) if checked else self.data
        _set_path(data, dotted, value)
        if checked:
            _validate(data)
        self.data = data
        for key in tuple(self._session_values):
            if key.startswith(dotted + "."):
                del self._session_values[key]
        self._session_values[dotted] = copy.deepcopy(value)
        _record_session_source(self.sources, dotted, value)

    def extension_enabled(self, name: str) -> bool:
        # A filename stem can itself contain dots. Look it up as one extension ID.
        config = self.data["extensions"].get(name, {})
        if name == "web" and not (config.get("searchEnabled", True) or config.get("fetchEnabled", True)):
            return False
        return config.get("enabled", True)

    def save_user(self, patch: dict | UserSettingsPatch) -> None:
        """Persist only explicit changes, preserving unrelated user configuration."""
        path = self.paths.private / "settings.json"
        with sidecar_lock(path.with_suffix(".lock")):
            self._save_user(path, patch)

    def _save_user(self, path: Path, patch: dict | UserSettingsPatch) -> None:
        if not isinstance(patch, UserSettingsPatch):
            patch = UserSettingsPatch(patch)
        notices: list[str] = []
        _retired_subagent_limits(patch.values.get("subagents"))
        normalized = _normalize_layer(patch.values, notices)
        _validate(deep_merge(self.data, normalized))
        saved = read_settings(path)
        if saved is None:
            saved = {"execution": {"mode": default_execution_mode()}}
        data = deep_merge(saved, patch.values)
        for provider, keys in patch.remove_provider_keys.items():
            _remove_provider_keys(data, provider, keys)
        user = _normalize_layer(data, notices)
        candidate, sources = self._resolve(user)
        with atomic_text_writer(path, prefix=".settings-") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        self.data = candidate
        self.sources = sources
        self.migration_warnings = list(dict.fromkeys([*self.migration_warnings, *notices]))

    def _provider_overrides(self, provider: str) -> dict:
        effective = {}
        if self.project_extensions_trusted and not same_directory(self.paths.project, self.paths.user):
            project = read_settings(self.paths.project / "settings.json") or {}
            project_providers = project.get("providers")
            if isinstance(project_providers, dict):
                effective = deep_merge(effective, project_providers.get(provider, {}))
        override_providers = self.overrides.get("providers")
        if isinstance(override_providers, dict):
            effective = deep_merge(effective, override_providers.get(provider, {}))
        return effective

    def check_provider_update(self, provider: str, config: dict) -> None:
        """Reject a login that would use a different endpoint on the next startup."""
        effective = deep_merge(config, self._provider_overrides(provider))
        for key in ("api", "baseUrl", "apiKeyEnv"):
            if effective.get(key) != config.get(key):
                raise ValueError(
                    f"Project or runtime settings override {provider}.{key}. "
                    "Use that configured value, update the override, or choose a custom Provider ID."
                )
