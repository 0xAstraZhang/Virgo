"""Model resolution, cached directories, and live capability metadata for AgentSession."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from .. import ai
from ..ai.auth_presets import DEEPSEEK_FLASH_ALIASES
from ..ai.model_metadata import cache_path, clean_metadata, read_catalog, write_metadata
from ..ai.models import base_url
from .ui import effort_levels

_MODEL_FIELDS = {
    "context_window": "contextWindow",
    "max_tokens": "maxTokens",
    "reasoning": "reasoning",
    "vision": "vision",
    "supported_reasoning_levels": "supportedReasoningLevels",
    "default_reasoning_level": "defaultReasoningLevel",
}


def subagent_effort(model: ai.Model, configured: str | None, inherited: str | None) -> str | None:
    """Choose a level the child adapter can actually send without remapping."""
    levels = effort_levels(model) if model.reasoning else ()
    supported = {level for level in levels if ai.resolved_effort(model, level).wire == level}
    if configured is not None:
        if configured not in supported:
            raise ValueError(f"Unsupported subagents.effort {configured!r} for {model.spec}")
        return configured
    candidates = (inherited, model.default_reasoning_level, model.automatic_effort)
    return next((level for level in candidates if level in supported), None)


def small_model_effort(model: ai.Model) -> tuple[str | None, str | None]:
    """Select a reasoning level and explain any fallback from the preferred low level."""
    if not model.reasoning:
        return None, "model does not support reasoning controls"
    levels, default = model.supported_reasoning_levels, model.default_reasoning_level
    if "low" in (levels or ()) or (levels is None and default == "low"):
        return "low", None
    if default is not None and (levels is None or default in levels):
        return default, "low is unavailable; using the declared model default"
    if levels is None:
        return None, "reasoning capabilities are unknown; using the server default"
    return None, "low is unavailable and no valid model default is declared; using the server default"


def small_model_effort_for(model: ai.Model) -> str | None:
    return small_model_effort(model)[0]


def small_model_effort_fallback_reason_for(model: ai.Model) -> str | None:
    return small_model_effort(model)[1]


class ModelRegistry:
    """Owns provider model resolution, cached catalogs, and live metadata refresh state."""

    def __init__(self, *, lock: threading.RLock, user_dir: Path, get_auth_path, settings, on_save_error):
        self._lock = lock
        self._user_dir = user_dir
        self._get_auth_path = get_auth_path
        self._settings = settings
        self._on_save_error = on_save_error
        self.discovered_models: dict[str, dict] = {}
        self._metadata_paths: dict[str, Path] = {}
        self._catalogs: dict[Path, list] = {}
        self._revisions: dict[str, int] = {}
        self.stop_event = threading.Event()
        self.refresh_done = threading.Event()
        self.pending_catalogs: set[str] = set()
        self._catalog_ready = threading.Condition(lock)
        self._wait_generation = 0
        self._metadata_pending = False

    def finish_startup_catalog(self, provider: str) -> None:
        with self._catalog_ready:
            self.pending_catalogs.discard(provider)
            self._catalog_ready.notify_all()

    def cancel_catalog_wait(self) -> None:
        with self._catalog_ready:
            self._wait_generation += 1
            self._catalog_ready.notify_all()

    def wait_for_catalog(self, current: Callable[[], ai.Model]) -> bool:
        # A model switch or directory publication can occur while the lock is released.
        with self._catalog_ready:
            generation = self._wait_generation
            self._catalog_ready.wait_for(lambda: (
                current().provider not in self.pending_catalogs
                or generation != self._wait_generation
                or self.stop_event.is_set()
            ))
            return generation == self._wait_generation and not self.stop_event.is_set()

    def resolve(self, spec: str) -> ai.Model:
        with self._lock:
            return self._resolve(spec)

    def _resolve(self, spec: str) -> ai.Model:
        providers = self._settings.get("providers", {})
        model = ai.resolve_model(spec, providers)
        path = cache_path(self._user_dir, model)
        if self._metadata_paths.get(model.provider) != path:
            self._replace_metadata(model.provider, {item.id: item.metadata for item in self.cached_catalog(model)})
            self._metadata_paths[model.provider] = path
        metadata = self.discovered_models.get(model.spec, {})
        if model.provider == "deepseek" and model.id in DEEPSEEK_FLASH_ALIASES:
            metadata = {**self.discovered_models.get("deepseek/deepseek-flash", {}), **metadata}
        if metadata:
            defaults = {name: metadata[key] for key, name in _MODEL_FIELDS.items() if key in metadata}
            model = ai.resolve_model(spec, providers, catalog_defaults=defaults)
        model.auth_path = str(self._get_auth_path())
        if model.api == "anthropic":
            for key in ("fallbacks", "thinkingDisplay", "thinkingBinding"):
                model.options.setdefault(key, self._settings.get(f"anthropic.{key}"))
        return model

    def _replace_metadata(self, provider: str, models: dict) -> None:
        self.discovered_models = {
            spec: meta for spec, meta in self.discovered_models.items() if not spec.startswith(provider + "/")
        }
        self.discovered_models.update({f"{provider}/{key}": clean_metadata(value) for key, value in models.items()})

    def cached_catalog(self, connection: ai.Model) -> list:
        with self._lock:
            path = cache_path(self._user_dir, connection)
            if path not in self._catalogs:
                self._catalogs[path] = read_catalog(path)
            return list(self._catalogs[path])

    def catalog_revision(self, provider: str) -> int:
        with self._lock:
            return self._revisions.get(provider, 0)

    def remember_metadata(self, connection: ai.Model, models: list, *, diagnostic_store=None) -> None:
        with self._lock:
            path = cache_path(self._user_dir, connection)
            # Directories may return model IDs without both capacity fields.
            # Carry forward known limits only for IDs still listed on this endpoint.
            previous = {item.id: item.metadata for item in self.cached_catalog(connection)}
            snapshot = []
            for item in models:
                capacity = {key: value for key, value in previous.get(item.id, {}).items()
                            if key in ("context_window", "max_tokens")}
                snapshot.append(replace(item, metadata={**capacity, **item.metadata}))
            self._catalogs[path] = snapshot
            provider = connection.provider
            self._revisions[provider] = self._revisions.get(provider, 0) + 1
            self._replace_metadata(provider, {item.id: item.metadata for item in snapshot})
            self._metadata_paths[provider] = path
            try:
                write_metadata(path, snapshot)
            except OSError as error:
                self._on_save_error(error, path, diagnostic_store)
            self._metadata_pending = True

    def apply_pending(self, current_model: ai.Model, current_small: ai.Model) -> tuple[ai.Model, ai.Model] | None:
        with self._lock:
            if not self._metadata_pending:
                return None

            def refreshed(current: ai.Model) -> ai.Model:
                resolved = self._resolve(current.spec)
                # A directory refresh owns capacity/capability metadata, not the
                # runtime's transport, credentials or explicit provider options.
                fields = {name: getattr(resolved, name) for name in _MODEL_FIELDS}
                model = replace(current, **fields, automatic_effort=resolved.automatic_effort)
                return current if model == current else model

            shared_model = current_small is current_model
            model = refreshed(current_model)
            small = model if shared_model else refreshed(current_small)
            self._metadata_pending = False
            return model, small

    def small_model_for(self, model: ai.Model) -> ai.Model:
        host = urlsplit(base_url(model)).hostname
        if model.api == "anthropic" and (model.provider == "anthropic" or host == "api.anthropic.com"):
            return self.resolve(f"{model.provider}/claude-haiku-5-5")
        is_openai = model.provider in {"openai", "openai-codex"} or model.api == "openai-codex"
        if model.api in {"openai", "openai-responses", "openai-codex"} and (
            is_openai or host == "api.openai.com"
        ):
            return self.resolve(f"{model.provider}/gpt-6-luna")
        return model
