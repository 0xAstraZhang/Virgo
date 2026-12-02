"""AgentSession: wires the LLM layer, the agent loop, the session store and extensions together.

This is the "integrated harness": every feature plugs into one loop through extension events.
Per model call, in order:
  1. steering messages and notifications are appended by the loop
  2. auto-compaction check (at a turn boundary)
  3. `context` handlers and request sections build the request view without changing tool availability
  4. stream with retries (backoff, optional fallback model) and reactive pruning or summarization on overflow
Per tool call: ordered extensions and explicit permission preflight -> execution recheck -> tool -> results.
When the agent would stop: queued follow-ups, then `agent_stop` extension handlers.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING

from .. import ai
from ..agent import AgentTool, Block, ToolCallEvent, ToolContext, ToolResult
from ..ai.auth import AuthStore
from ..ai.models import base_url
from ..ai.types import (
    TextContent,
    Usage,
    UserMessage,
)
from ..diagnostics import capture_error, emergency_write, error_summary, safe_text
from ..execution import is_windows_sandbox_supported
from ..execution_policy import is_native_windows, normalize_approval_policy
from ..i18n import Translator, english, normalize_language
from ..output_store import OutputStore
from ..tools.output import add_output_records, budget_with_record
from ..tools.shell import Shell
from . import preferences
from .commands import Commands, expand_template, load_templates, parse_frontmatter, register_builtins
from .core_tools import install_core_tools
from .diagnostics import DiagnosticLog
from .execution import install_execution
from .extensions import (
    EventBus,
    Handled,
    install_command_hooks,
    load_extensions,
)
from .jobs import JobManager
from .model_registry import ModelRegistry, small_model_effort
from .origin_context import ExecutionOrigin, source_for
from .resource_rules import ResourceRules
from .runtime import Runtime
from .runtime_limits import ChildCancellation
from .settings import Paths, Settings
from .shell_commands import ShellSelection
from .store import SessionSaveError, SessionStore, session_journal, session_journals
from .subagents import SubagentStore
from .telemetry import record_call
from .tool_registry import ToolRegistry
from .ui import UI

if TYPE_CHECKING:
    from ..ai.providers._http import AsyncSDKBridge

_DEFAULT_EFFORT = object()


class UnansweredAgentQuestions(RuntimeError):
    """The parent stopped after receiving a question required to finish its task."""


class AgentSession:
    def __init__(
        self,
        cwd: str | Path = ".",
        *,
        ui: UI | None = None,
        model: str | None = None,
        session: str | Path | None = "new",  # "new" | "continue" | path | None (in memory)
        approval_policy: str | None = None,
        settings: dict | None = None,
        extensions: bool = True,
        trust_project_extensions: bool = False,
        home: str | Path | None = None,
        refresh_models: bool = True,
        shell_catalog: tuple[Shell, ...] | None = None,
        run_telemetry=None,
        eval_artifacts: Path | None = None,
    ):
        self.session_options = {
            "model": model,
            "approval_policy": approval_policy,
            "settings": settings,
            "extensions": extensions,
            "trust_project_extensions": trust_project_extensions,
            "home": home,
            "refresh_models": False,
            "eval_artifacts": eval_artifacts,
        }
        self.paths = Paths(Path(cwd), Path(home) if home else None, eval_artifacts)
        self.retain_eval_outputs = eval_artifacts is not None
        if self.retain_eval_outputs and self.paths.cwd.is_relative_to(self.paths.state):
            raise ValueError("Evaluation artifact directory must not contain the workspace")
        if self.retain_eval_outputs:
            self.paths.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.cwd = self.paths.cwd
        self.ui = ui or UI()
        self.run_telemetry = run_telemetry
        self.diagnostics = DiagnosticLog(self.paths.user / "logs")
        self._diagnostic_lock = threading.RLock()
        self._notified_errors: set[str] = set()
        self.settings = Settings.load(
            self.paths, settings, trust_project_extensions=trust_project_extensions
        )
        self.trust_project_extensions = trust_project_extensions
        self.translator = Translator(self.settings.get("language", "en"))
        self.ui.set_translator(self.translator)
        self.auth = AuthStore(self.paths.user / "auth.json")
        self.bus = EventBus(on_error=lambda m: self.ui.print(m, "error"), on_diagnostic=self._extension_error)
        self.templates: dict = {}
        self._template_paths: dict[str, Path] = {}
        self.commands = Commands(self.translator)
        self.services: dict = {}
        self.sections: list = []
        self.runtime_sections: list = []
        self.request_sections: list = []
        self.request_preparers: list = []
        self.request_fallbacks: list = []
        self._diagnostic_query_tools: list[tuple[str, str]] = []
        self._permission_boundary = None
        self._reported_save_errors: set[int] = set()
        self._failed_stores: list = []
        self._retained_sessions: dict[Path, tuple[Runtime, deque]] = {}
        self._main_runtimes: dict[str, Runtime] = {}
        self._writing_attempts: dict[str, str] = {}
        self._output_stores: dict[str, OutputStore] = {}
        self._subagent_stores: dict[str, SubagentStore] = {}
        self._pending_child_work: dict[str, tuple[Runtime, int]] = {}
        self._lock = threading.RLock()
        self._tools = ToolRegistry(self._lock)
        self._extension_cleanups: list[tuple[str, object]] = []
        self.loaded_extensions: list[str] = []
        self._child_runtimes: dict[tuple[str, str], Runtime] = {}
        self._notification_depth = 0
        self.approval_revision = 0
        self.approval_policy = approval_policy or self.settings.get("permissions.approval", "ask")
        self.effort_override: str | None = self.settings.get("effort")
        self._io_bridge: AsyncSDKBridge | None = None
        self._shutdown_started = False
        self._wakeup = threading.Event()
        self.busy = False
        self.command_exit_code = 0
        self.wakeups: deque = deque()
        self.models = ModelRegistry(
            lock=self._lock,
            user_dir=self.paths.user,
            get_auth_path=lambda: self.auth.path,
            settings=self.settings,
            on_save_error=self._on_catalog_save_error,
        )
        self.model = self.resolve(model or self.settings.get("model"))
        self.small_model = self._small_model(self.model)

        install_core_tools(self)
        install_execution(self)
        shell_service = ShellSelection(self, shell_catalog)
        self.services["shell"] = shell_service
        # Core owns background supervision with unidirectional wiring:
        # ShellSelection receives an optional launcher pushed from JobManager,
        # while JobManager resolves a default shell only via injected callback.
        jobs = JobManager(
            self,
            background_enabled=False,
            default_shell=lambda: shell_service.current,
            on_background_changed=lambda enabled: shell_service.set_background_launcher(jobs if enabled else None),
        )
        self.services["jobs"] = jobs
        self.session_options["shell_catalog"] = shell_service.catalog
        shell_service.install_tools()
        register_builtins(self)
        self.store = self._open_store(session)
        self._visited_stores = [self.store]
        try:
            if extensions:
                load_extensions(self)
            # An extension that failed setup is not loaded. Background supervision
            # must not outlive the capability that exposes its tools.
            jobs = self.services["jobs"]
            if jobs.background_enabled and "builtin:background" not in self.loaded_extensions:
                jobs.set_background_enabled(False)
            install_command_hooks(self)
            def warn(message: str) -> None:
                self.ui.print(message, "warn")
            self.templates.update(load_templates([self.paths.user / "prompts"], on_warning=warn))
            self.main = self._new_main(self.store)
            self.templates.update(load_templates([self.paths.project / "prompts"],
                                  access=self.main.execution_context, source_paths=self._template_paths,
                                  on_warning=warn))
        except BaseException:
            self.cleanup_extensions()
            raise
        self.main.wakeups = self.wakeups
        for record in self.diagnostics.initial_records():
            context = record.get("context", {})
            if context.get("session_id") == self.store.id and context.get("agent") in (None, "main"):
                self.main.recovery.safely("queue", record)
        self.bus.emit("session_start", self)
        if ResourceRules.purge_legacy(self.paths.user):
            self.ui.print(
                "Removed legacy saved resource grants (resource-grants.sqlite3); "
                "previously saved approvals must be granted again.",
                "warn",
            )
        self._warn_windows_sandbox()
        for warning in self.settings.migration_warnings:
            self.ui.print(warning, "warn")
        self._warn_retired_data()
        if refresh_models:
            preferences.start_model_refresh(self)
        else:
            self.models.refresh_done.set()

    # -- diagnostics -----------------------------------------------------------
    def _warn_windows_sandbox(self) -> None:
        """Show guidance once when native Windows defaults to No-Limit on an unsupported OS build."""
        if not is_native_windows():
            return
        if self.settings.sources.get("execution.mode") != "default":
            return
        if self.settings.get("execution.mode") != "no-limit":
            return
        if is_windows_sandbox_supported():
            return
        marker = self.paths.user / "migrations" / "windows-sandbox-unsupported-notice"
        if marker.exists():
            return
        self.ui.print(
            "Native Windows sandboxing is disabled by default on this Windows version because "
            "\\Device\\Null does not grant ALL APPLICATION PACKAGES access (requires Windows 11 "
            "with updated null.sys / Feature 60692039). Running in No-Limit mode. Options:\n"
            "  1. WSL2: run Virgo inside WSL2 for full Linux sandbox isolation (recommended).\n"
            "  2. No-Limit: continue with No-Limit (--permission no-limit / /permissions no-limit).\n"
            "  3. Update Windows: update to Windows 11 with the null.sys AppContainer update (Feature 60692039).",
            "warn",
        )
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch(exist_ok=True)
        except OSError as error:
            self.report_error(error, phase="windows.notice", notify=False)
    def _warn_retired_data(self):
        """Only inspect existence; old files are neither parsed nor migrated."""
        retired = ("schedules.json", "tasks", "runs", "workflows", "memory", "MEMORY.md", "worktrees")
        if not any(path.exists() for part in retired for path in self.paths.both(part)):
            return
        marker = self.paths.user / "migrations" / "core-plugins-v1-notice"
        if marker.exists():
            return
        self.ui.print(self.t("harness.migration.retired_data"), "warn")
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch(exist_ok=True)
        except OSError as error:
            self.report_error(error, phase="migration.notice", notify=False)

    def register_cleanup(self, owner: str, callback) -> None:
        with self._lock:
            if self._shutdown_started:
                raise RuntimeError("Cannot register cleanup after shutdown")
            self._extension_cleanups.append((owner, callback))

    def cleanup_extensions(self, *, owner: str | None = None) -> None:
        with self._lock:
            callbacks = [entry for entry in self._extension_cleanups if owner is None or entry[0] == owner]
            self._extension_cleanups = [entry for entry in self._extension_cleanups if owner is not None and entry[0] != owner]
        for owner, callback in reversed(callbacks):
            try:
                callback()
            except Exception as error:
                self.report_error(error, phase="extension.cleanup", code="EXTENSION_CLEANUP_FAILED",
                                  context={"owner": owner})

    def report_error(self, error, *, phase: str, context=None, store=None,
                     notify=True, kind="fatal", code=None) -> dict:
        """Record a failure independently of session writes, then show its reference.

        Re-reporting an exception at a CLI boundary keeps its original ID and
        stack. Explicit owners prevent background work following a session switch.
        """
        details = None
        try:
            if isinstance(error, dict):
                details = error
            else:
                try:
                    details = getattr(error, "_virgo_error_details", None)
                except Exception:
                    pass
            details = dict(details) if isinstance(details, dict) else capture_error(
                error, phase=phase, kind=kind, code=code,
            )
            owner = store if store is not None else getattr(self, "store", None)
            base = {"cwd": str(self.cwd)}
            if owner is not None:
                base.update(session_id=owner.id, session_file=str(owner.path) if owner.path else None)
            details["context"] = {**base, **(details.get("context") or {}), **(context or {})}
            details = self.diagnostics.record(details)
            if isinstance(error, BaseException):
                try:
                    error._virgo_error_details = details
                except Exception:
                    pass
            if notify:
                with self._diagnostic_lock:
                    fresh = details["error_id"] not in self._notified_errors
                    self._notified_errors.add(details["error_id"])
                if fresh:
                    try:
                        self.ui.print(error_summary(details, t=self.t), "error")
                    except Exception as reporting_error:
                        emergency_write(details, reporting_error)
            return details
        except Exception as reporting_error:
            # Do not rely on the failing session store, UI or logger to report
            # their own failures. Preserve an already captured original error.
            if not isinstance(details, dict):
                details = capture_error(error, phase=phase, kind=kind, context=context, code=code)
            details = {**details, "logging_error": safe_text(reporting_error)}
            emergency_write(details, reporting_error)
            return details

    def _extension_error(self, details: dict, args: tuple) -> None:
        runtime = None
        for value in args:
            if isinstance(value, Runtime):
                runtime = value
                break
            if isinstance(value, ToolCallEvent) and value.origin is not None:
                runtime = value.origin.runtime
                break
        if runtime is not None:
            runtime.report_error(details, phase="extension.handler")
        elif any(value is self for value in args) and getattr(self, "main", None) is not None:
            # Session lifecycle events carry their owning session, not a child
            # accounting store. The currently active main owns this dispatch.
            self.main.report_error(details, phase="extension.handler")
        else:
            self.report_error(details, phase="extension.handler")

    # -- setup helpers ---------------------------------------------------------
    @property
    def state_lock(self) -> threading.RLock:
        """Reentrant lock synchronizing core harness state transitions."""
        return self._lock

    @property
    def discovered_models(self) -> dict[str, dict]:
        return self.models.discovered_models

    @discovered_models.setter
    def discovered_models(self, value: dict[str, dict]) -> None:
        self.models.discovered_models = value

    def _on_catalog_save_error(self, error: OSError, path: Path, diagnostic_store) -> None:
        self.report_error(error, phase="catalog.save", store=diagnostic_store, context={"path": str(path)})
        self.ui.print(self.t("harness.models.save_failed"), "warn")

    @property
    def approval_policy(self) -> str:
        return self._approval_policy

    @approval_policy.setter
    def approval_policy(self, mode: str) -> None:
        with self._lock:
            self.assert_state_change_allowed()
            self._approval_policy = normalize_approval_policy(mode)
            self.approval_revision += 1

    def resolve(self, spec: str) -> ai.Model:
        return self.models.resolve(spec)

    def cached_model_catalog(self, connection: ai.Model) -> list:
        return self.models.cached_catalog(connection)

    def remember_model_metadata(self, connection: ai.Model, models: list, *, diagnostic_store=None) -> None:
        with self._lock:
            self.models.remember_metadata(connection, models, diagnostic_store=diagnostic_store)
            if not self.busy:
                self._apply_model_metadata()

    def publish_model_catalog(
        self, connection: ai.Model, models: list, owner, *, revision: int | None = None
    ) -> int | None:
        """Publish one provider catalog atomically if stop/revision/endpoint still match."""
        with self._lock:
            if self.models.stop_event.is_set():
                return None
            # A login on the same endpoint may have already published the new account's models.
            if revision is not None and self.models.catalog_revision(connection.provider) != revision:
                return None
            # A settings/login change during the request must not publish into a different endpoint.
            current = self.resolve(f"{connection.provider}/_catalog")
            if current.api != connection.api or base_url(current) != base_url(connection):
                return None
            self.remember_model_metadata(connection, models, diagnostic_store=owner)
            return len(models)

    def _apply_model_metadata(self) -> None:
        updated = self.models.apply_pending(self.model, self.small_model)
        if updated is None:
            return
        model, small = updated
        # An unrelated catalog refresh must not invalidate prepared request
        # bindings by replacing an otherwise unchanged runtime model object.
        if model is not self.model:
            self.model = self.main.model = model
        self.small_model = small

    def effort_for(self, model: ai.Model) -> str | None:
        return self.effort_override if self.effort_override is not None else model.automatic_effort

    @property
    def effort(self) -> str | None:
        return self.effort_for(self.model)

    @effort.setter
    def effort(self, level: str | None) -> None:
        self.effort_override = level

    def _small_model(self, model: ai.Model) -> ai.Model:
        return self.models.small_model_for(model)

    @property
    def small_model_effort(self) -> str | None:
        return small_model_effort(self.small_model)[0]

    @property
    def small_model_effort_fallback_reason(self) -> str | None:
        return small_model_effort(self.small_model)[1]

    def attempt_options(self, store, purpose, agent, *, model_call_id, attempt):
        """Bind capture and observations to the originating conversation before dispatch."""
        telemetry = (self.run_telemetry.observer(purpose, agent, model_call_id=model_call_id, attempt=attempt)
                     if self.run_telemetry is not None else None)
        response_dir = store.artifact_path("responses")
        if response_dir is None:
            return {"attempt_observer": telemetry}
        context = {"purpose": purpose, "agent": agent, "model_call_id": model_call_id, "attempt": attempt}

        def observe(event):
            phase = event["phase"]
            identifier = event["id"]
            if phase in ("attempt_start", "attempt_end", "end"):
                with self._lock:
                    if phase == "attempt_start":
                        if store.artifact_path("responses") != response_dir:
                            raise ValueError("Cannot start a request for a deleted session")
                        if store.path is not None:
                            store.append("custom", kind="model_attempt_start", data={
                                **context, "attempt_id": identifier, "model": event["model"],
                                "provider": event["provider"], "api": event["api"],
                            })
                        self._writing_attempts[identifier] = store.id
                    else:
                        self._writing_attempts.pop(identifier, None)
                        if store.path is not None:
                            store.append("custom", kind="model_attempt_end", data={
                                **context, "attempt_id": identifier, "stop_reason": event["stop_reason"],
                                "error_kind": event["error_kind"],
                            })
            if telemetry is not None:
                telemetry(event)

        return {"attempt_observer": observe, "response_dir": response_dir}

    def complete(self, purpose: str, system: str, prompt: str, *, model=None,
                 effort=_DEFAULT_EFFORT, max_tokens=None, signal=None, agent="main", tool_call_id=None,
                 accounting_store=None):
        """Account for a tool-free request separately from the conversation context."""
        default, reason = small_model_effort(self.small_model) if model is None else (None, None)
        if effort is _DEFAULT_EFFORT:
            effort = default
        uses_small_default = model is None and effort == default
        requested_effort = "low" if uses_small_default else effort
        fallback_reason = reason if uses_small_default else None
        model = model or self.small_model
        # A caller may bind a background request to its original conversation before a session switch.
        store = accounting_store if accounting_store is not None else self.store
        if store.save_error is not None:
            self.report_save_error(store.save_error)
            raise store.save_error
        runtime = self._child_runtimes.get((store.id, agent)) or self.runtime_for_store(store)
        if runtime is not None:
            runtime.request_budget.consume()
        started = time.monotonic()
        diagnostic_context = {
            "agent": agent, "purpose": purpose, "tool_call_id": tool_call_id,
            "model": model.spec, "api": model.api, "model_call_id": uuid.uuid4().hex, "attempt": 1,
        }
        try:
            observation = self.attempt_options(store, purpose, agent,
                                               model_call_id=diagnostic_context["model_call_id"], attempt=1)
            message = ai.complete(model, system, prompt, max_tokens=max_tokens, effort=effort, signal=signal,
                                  io_bridge=self.io_bridge, **observation)
        except Exception as error:
            self.report_error(error, phase="model.auxiliary", store=store, context=diagnostic_context)
            raise
        if message.stop_reason == "error":
            details = message.error_details or capture_error(
                message.error_message or "The auxiliary model request failed.", phase="model.auxiliary",
                kind=message.error_kind or "fatal", code="MODEL_REQUEST_FAILED",
            )
            message.error_message = safe_text(message.error_message or details["message"])
            message.error_details = self.report_error(
                details, phase="model.auxiliary", store=store,
                context={**diagnostic_context, "duration": round(time.monotonic() - started, 6)},
            )
        metadata = getattr(message, "request_metadata", None) or ai.completion_request_metadata(
            model, effort, ai.completion_token_limit(model, max_tokens)
        )
        metadata = {**metadata, "requested_effort": requested_effort, "effort_fallback_reason": fallback_reason}
        if effort is not None and metadata["effective_effort"] != effort:
            metadata["effort_fallback_reason"] = (
                f"adapter maps {effort!r} to {metadata['effective_effort']!r}"
            )
        record_call(store, model, message, purpose=purpose, started=started, effort=effort,
                    agent=agent, tool_call_id=tool_call_id, request_metadata=metadata)
        return message

    def _artifact_store(self, cache, kind, store, *, retain_ephemeral=False):
        if store.id not in cache:
            directory = store.artifact_path(kind.category) or self.paths.state / "temporary" / store.id / kind.category
            cache[store.id] = kind(directory, persist=store.path is not None or retain_ephemeral)
        return cache[store.id]

    def output_store_for(self, store) -> OutputStore:
        """Return the per-session OutputStore for ``store``."""
        with self._lock:
            return self._artifact_store(self._output_stores, OutputStore, store,
                                        retain_ephemeral=self.retain_eval_outputs)

    def subagent_store_for(self, store=None) -> SubagentStore:
        """Return the per-session SubagentStore for ``store`` (defaulting to the active store)."""
        with self._lock:
            target = store if store is not None else self.store
            return self._artifact_store(self._subagent_stores, SubagentStore, target)

    def _discard_artifacts(self, session_id, *, recycled=False, keep_outputs=False):
        for cache, keep in ((self._output_stores, keep_outputs), (self._subagent_stores, False)):
            handle = cache.pop(session_id, None)
            if handle is not None and not keep:
                if recycled:
                    handle.detach()
                else:
                    handle.delete_all()

    def _memory_store(self):
        store = SessionStore(None, self.cwd)
        if self.retain_eval_outputs:
            store.artifact_root = self.paths.state / "runs" / store.id
            store.artifact_root.mkdir(mode=0o700, parents=True)
        return store

    def _open_store(self, session) -> SessionStore:
        if session is None:
            return self._memory_store()
        if session == "continue":
            paths = session_journals(self.paths.sessions)
            candidates = {}
            for path in paths:
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                if S_ISREG(stat.st_mode):
                    candidates[path] = stat.st_mtime
            session = min(candidates, key=lambda path: (-candidates[path], str(path)), default="new")
        if session == "new":
            return SessionStore.new(self.paths.sessions, self.cwd)
        store, tail = SessionStore.resume(session_journal(Path(session), self.paths.sessions.parent))
        if tail is not None:
            self.ui.warn(self.t(
                "harness.session.repaired_tail", path=store.path, line=tail.line, size=tail.size,
                last=store.entries[-1]["id"] if store.entries else store.id,
            ))
        return store

    def create_runtime(self, name: str, role: str, *, parent=None, **kwargs) -> Runtime:
        with self._lock:
            self.assert_state_change_allowed()
            origin_parent = kwargs.get("origin_parent")
            if role != "main":
                parent = parent or (origin_parent.runtime if origin_parent is not None else self.main)
                if not isinstance(parent, Runtime) or parent.session is not self:
                    raise ValueError("Runtime parent must belong to this session")
                if origin_parent is not None and origin_parent is not parent.origin:
                    raise ValueError("Runtime origin must match its parent")
                child_key = (parent.origin.root.id, name)
                if child_key in self._child_runtimes or name == "main":
                    raise ValueError(f"Runtime name {name!r} is already in use")
                origin_parent = parent.origin
                kwargs["origin_parent"] = origin_parent
                kwargs.setdefault("cwd", parent.cwd)
                kwargs["request_budget"] = parent.request_budget
                kwargs["signal"] = ChildCancellation(parent.agent.signal, kwargs.get("signal"))
                parent_limit = parent.agent.cfg.max_turns
                if role != "subagent" and parent_limit is not None:
                    kwargs["max_turns"] = min(parent_limit, kwargs.get("max_turns") or parent_limit)
            kwargs.setdefault("accounting_store", kwargs.get("store") if role == "main" else origin_parent.root)
            try:
                runtime = Runtime(self, name, role, **kwargs)
                self.bus.emit("runtime_created", runtime)
                if role == "main" and runtime.store is not None:
                    self._main_runtimes[runtime.store.id] = runtime
                elif role != "main":
                    self._child_runtimes[(runtime.origin.root.id, name)] = runtime
                return runtime
            except Exception as error:
                owner = kwargs.get("store") or kwargs.get("accounting_store")
                self.report_error(error, phase="runtime.create", store=owner,
                                  context={"agent": name, "role": role})
                raise

    def release_runtime(self, runtime: Runtime) -> None:
        with self._lock:
            child_key = (runtime.origin.root.id, runtime.name)
            if self._child_runtimes.get(child_key) is not runtime:
                return
            self._child_runtimes.pop(child_key)
            runtime.release_store_handlers()
        try:
            self.bus.emit("runtime_closed", runtime)
        finally:
            runtime.diagnostic_access.close()

    def runtime_for_context(self, ctx: ToolContext) -> Runtime | None:
        """Resolve a trusted caller without borrowing the currently selected runtime."""
        source = ctx.origin
        runtime = source.runtime if isinstance(source, ExecutionOrigin) else None
        if (not isinstance(runtime, Runtime) or runtime.session is not self
                or source is not runtime.origin or ctx.agent != runtime.name):
            return None
        return runtime

    def _new_main(self, store: SessionStore) -> Runtime:
        messages, ids = store.build_context()
        return self.create_runtime("main", "main", store=store, cwd=store.cwd, messages=messages, ids=ids)

    def live_store(self, path: str | Path) -> SessionStore | None:
        """Resolve an owned conversation before consulting its possibly damaged file."""
        path = session_journal(Path(path), self.paths.sessions.parent)
        with self._lock:
            if self.store.path == path:
                return self.store
            retained = self._retained_sessions.get(path)
            return retained[0].store if retained is not None else None

    def retained_stores(self) -> tuple[SessionStore, ...]:
        with self._lock:
            return tuple(runtime.store for runtime, pending in self._retained_sessions.values()
                         if runtime.store.entries or pending)

    def list_sessions(self) -> list[dict]:
        """Merge this workspace's disk catalog with recoverable in-process history."""
        items = {item["path"]: item for item in SessionStore.list(self.paths.sessions)}
        with self._lock:
            stores = self.retained_stores()
            if self.store.save_error is not None:
                stores = (*stores, self.store)
            for store in stores:
                items[store.path] = store.describe()
        return sorted(items.values(), key=lambda item: (-item["mtime"], str(item["path"])))

    def open_session(self, path: str | Path) -> None:
        path = session_journal(Path(path), self.paths.sessions.parent)
        with self._lock:
            self.assert_state_change_allowed()
            if self.store.path == path:
                return
            retained = self._retained_sessions.get(path)
            if retained is not None:
                runtime, pending = retained
                self._activate_store(runtime.store, runtime=runtime, pending=pending)
                return
            self._activate_store(self._open_store(path))

    def new_session(self) -> None:
        self.assert_state_change_allowed()
        self._activate_store(SessionStore.new(self.paths.sessions, self.cwd) if self.store.path else self._memory_store())

    def trash_session(self, path: str | Path) -> None:
        """Trash a conversation, replacing the active one with a new saved session."""
        path = session_journal(Path(path), self.paths.sessions.parent)
        with self._lock:
            self.assert_state_change_allowed()
            if self._shutdown_started:
                return
            stores = [store for store in self._visited_stores if store.path == path]
            if not stores:
                stores = [SessionStore.load(path)]
            owner = stores[0].id
            runtime = self._main_runtimes.get(owner)
            jobs = [job.id for job in self.services["jobs"].active()
                    if job.accounting_store is not None and job.accounting_store.id == owner]
            if owner in self._writing_attempts.values():
                raise ValueError(f"Session {owner} has an active model request")
            if jobs or (runtime is not None and self.runtime_is_busy(runtime)):
                raise ValueError(f"Session {owner} has active work: {', '.join(jobs) or 'agent request'}")
            current = self.store in stores
            if current:
                replacement = SessionStore.new(self.paths.sessions, self.cwd)
                runtime = self._new_main(replacement)
            # A conversation may have been reopened more than once. Stop all
            # retained stores from recreating it, including late extension writes.
            try:
                SessionStore.trash_all(stores)
            except BaseException:
                if current:
                    # The prepared replacement was never activated. Do not
                    # retain a notification destination for a failed deletion.
                    self._main_runtimes.pop(replacement.id, None)
                raise
            self._retained_sessions.pop(path, None)
            for store in stores:
                self._main_runtimes.pop(store.id, None)
                self._discard_artifacts(store.id, recycled=True)
            if current:
                self._activate_store(replacement, runtime=runtime)

    def _activate_store(self, store: SessionStore, *, runtime: Runtime | None = None,
                        pending: deque | None = None) -> None:
        with self._lock:
            self.assert_state_change_allowed()
            if self._shutdown_started:
                return
            # Apply the startup selection before session_start observers can
            # inspect tools or begin the initial request.
            if runtime is None:
                runtime = self._new_main(store)
            if self._shutdown_started:
                return
            old = self.main
            # Background accounting can fail after we leave, even when there
            # were no queued wakeups. Keep the original owner, not a fresh disk copy.
            if old.store.path is not None:
                self._retained_sessions[old.store.path] = (old, self.wakeups)
            self._retained_sessions.pop(store.path, None)
            self.wakeups = pending if pending is not None else deque()
            runtime.wakeups = self.wakeups
            runtime.model = self.model
            self.store = store
            self.main = runtime
            if store not in self._visited_stores:
                self._visited_stores.append(store)
            self.bus.emit("session_start", self)

    def set_model(self, spec: str) -> None:
        with self._lock:
            model = self.resolve(spec)
            small_model = self._small_model(model)
            self.model = self.main.model = model
            self.small_model = small_model
            self.store.append("model_change", model=self.model.spec)

    def t(self, key: str, /, **values: object) -> str:
        return self.translator(key, **values)

    def set_language(self, language: str, *, persist: bool = True) -> None:
        """Apply a session language only after its requested preference is saved."""
        code = normalize_language(language)
        with self._lock:
            if self.busy:
                raise ValueError(self.t("language.busy"))
            if persist:
                self.settings.save_user({"language": code})
            self.settings.set("language", code)
            self.translator.set_language(code)
            self.session_options["settings"] = {**(self.session_options.get("settings") or {}), "language": code}
        try:
            self.ui.language_changed()
        except Exception as error:
            # The preference is already committed. A custom client's refresh
            # failure must not be reported as a failed save or undo the choice.
            self.report_error(error, phase="ui.language_changed")

    # -- presentation / permission facade --------------------------------------
    def observe_events(
        self,
        *,
        on_session_start=None,
        on_agent_event=None,
        on_runtime_created=None,
        on_runtime_closed=None,
        on_permission_mode_changed=None,
    ):
        """Subscribe a presentation client to lifecycle events and return one unsubscribe callback."""
        unsubs = []
        if on_session_start is not None:
            unsubs.append(self.bus.on("session_start", on_session_start, priority=-100))
        if on_agent_event is not None:
            unsubs.append(self.bus.on("agent_event", on_agent_event, priority=100))
        if on_runtime_created is not None:
            unsubs.append(self.bus.on("runtime_created", on_runtime_created, priority=100))
        if on_runtime_closed is not None:
            unsubs.append(self.bus.on("runtime_closed", on_runtime_closed))
        if on_permission_mode_changed is not None:
            unsubs.append(self.bus.on("permission_mode_changed", on_permission_mode_changed))

        def unsubscribe() -> None:
            for fn in unsubs:
                fn()
            unsubs.clear()

        return unsubscribe

    def attach_ui(self, ui: UI) -> None:
        """Attach a presentation UI and synchronize its translator."""
        self.ui = ui
        ui.set_translator(self.translator)

    def detach_ui(self) -> None:
        """Detach the active presentation UI back to a silent headless sink."""
        self.attach_ui(UI())

    @property
    def cancel_signal(self) -> threading.Event:
        """Cancellation signal for the active main runtime."""
        return self.main.cancel_signal

    def reset_cancel_signal(self) -> None:
        """Clear the active main runtime's cancellation signal before starting work."""
        self.main.cancel_signal.clear()

    def is_aborted(self) -> bool:
        """Return whether the active main runtime's cancellation signal is set."""
        return self.main.cancel_signal.is_set()

    def has_runnable_wakeups(self) -> bool:
        """Return whether queued wakeups can execute on the active main runtime."""
        with self._lock:
            return bool(self.wakeups) and self.main.can_run()

    def unsaved_wakeup_texts(self) -> list[str]:
        """Return queued wakeup texts stranded after a session persistence failure."""
        with self._lock:
            if self.store.save_error is None:
                return []
            return [message.text() for message in self.wakeups]

    def run_concurrent_command(self, cmd, args: str) -> None:
        """Run a read-only concurrent slash command within the UI command scope."""
        with self.ui.command_scope():
            cmd.fn(self, args)

    def declare_diagnostic_query_tool(self, owner: str, tool_name: str):
        """Register a tool name as a diagnostic-query capability with rollback support."""
        entry = (owner, tool_name)
        with self._lock:
            self._diagnostic_query_tools.append(entry)

        def undo() -> None:
            with self._lock:
                if entry in self._diagnostic_query_tools:
                    self._diagnostic_query_tools.remove(entry)

        return undo

    def diagnostic_query_tool_names(self) -> frozenset[str]:
        """Return tool names currently declared as runtime diagnostic-query tools."""
        with self._lock:
            return frozenset(name for _, name in self._diagnostic_query_tools)

    def set_permission_boundary(self, boundary: tuple[int, int]) -> None:
        self._permission_boundary = boundary

    def effective_permission_mode(self, runtime: Runtime | None = None) -> str:
        return self.services["execution"].effective_mode(runtime or self.main)

    def active_permission_mode(self, runtime: Runtime | None = None):
        target = runtime or self.main
        snapshot = target.permission_snapshot
        if snapshot is not None:
            return snapshot.mode
        return self.services["execution"].mode_for(target)

    @property
    def selected_permission_mode(self):
        return self.services["execution"].selected_mode

    def cycle_permission_mode(self) -> None:
        manager = self.services["execution"]
        modes = list(manager.modes)
        next_mode = modes[(modes.index(manager.selected_mode_id) + 1) % len(modes)]
        manager.select_mode(next_mode)

    def has_pending_work(self) -> bool:
        """Return whether any registered background or extension work is currently pending."""
        return any(self.bus.emit("pending_work", self))

    def clone_options(self, target_cwd: Path | None = None) -> dict:
        """Build AgentSession kwargs for a new pane or workspace, clearing project trust on cwd change."""
        options = dict(self.session_options)
        if target_cwd is not None and Path(target_cwd).resolve() != self.cwd:
            options["trust_project_extensions"] = False
        return options

    def status_snapshot(self) -> dict:
        with self._lock:
            runtime = self.main
            provider = self.services["execution"]
            return {
                "runtime": runtime,
                "session_id": self.store.id,
                "usage": Usage(**self.store.total_usage()),
                "context_tokens": self.context_tokens(),
                "permission_rows": provider.permission_summary_rows(),
            }

    # -- tools -------------------------------------------------------------------
    def register_tool(self, tool: AgentTool, roles: tuple = ("main",), *, owner: str = "host") -> None:
        """Register once; all replacements must use an explicitly owned namespace."""
        self._tools.register(tool, roles, owner=owner)

    def replace_tools(self, namespace: str, tools, *, owner: str = "host") -> None:
        """Validate and publish one complete namespace without partial mutations."""
        self._tools.replace(namespace, tools, owner=owner)

    def remove_owned_tools(self, owner: str) -> None:
        self._tools.remove_owner(owner)

    def checkpoint_tools(self):
        return self._tools.checkpoint()

    def restore_tools(self, checkpoint) -> None:
        self._tools.restore(checkpoint)

    def tool_snapshot(self, role: str) -> tuple[int, list[AgentTool]]:
        return self._tools.snapshot(role)

    def tools_for(self, role: str) -> list[AgentTool]:
        return self._tools.tools_for(role)

    def tool(self, name: str, role: str = "main") -> AgentTool | None:
        return self._tools.tool(name, role)

    def _persistence_block(self, ev):
        runtime = ev.origin.runtime if ev.origin is not None else self.main
        return None if runtime.can_run() else Block(english("harness.session.unsaved"))

    def _check_policy(self, method, ev):
        if block := self._persistence_block(ev):
            return block
        try:
            provider = self.services["execution"]
            return getattr(provider, method)(ev) or self._persistence_block(ev)
        except Exception as error:
            runtime = ev.origin.runtime if ev.origin is not None else self.main
            details = runtime.report_error(error, phase=f"permission.{method}", context={
                "tool_name": ev.tool_name, "tool_call_id": ev.call_id,
                "policy": type(self.services["execution"]).__qualname__,
            })
            return Block(english("harness.permission.failed", error=safe_text(error)) + "; payload not started", details={
                "error": details, "status": "execution_unavailable", "boundary": {
                    **runtime.execution_context.describe(), "state": "admission_failed", "payload_started": False,
                    "side_effects": "none", "restricted_resource": "execution admission",
                }})

    def _before_tool(self, ev: ToolCallEvent):
        source_for(self, ev)  # Bind direct main integrations before policies or hooks can observe them.
        if block := self._persistence_block(ev):
            return block
        snapshot = self.bus.snapshot("tool_call")
        boundary = self._permission_boundary
        if boundary is None:
            return self.bus.first_snapshot("tool_call", snapshot, ev, self)
        before = tuple(item for item in snapshot if item[:2] < boundary)
        after = tuple(item for item in snapshot if item[:2] > boundary)
        result = self.bus.first_snapshot("tool_call", before, ev, self)
        if result is not None:
            return result
        result = self._check_policy("preflight", ev)
        return result if result is not None else self.bus.first_snapshot("tool_call", after, ev, self)

    def _before_tool_execute(self, ev: ToolCallEvent):
        return self._check_policy("before_execute", ev)

    def _after_tool(self, ev: ToolCallEvent, res: ToolResult) -> ToolResult:
        res = self.bus.chain("tool_result", res, ev, self)
        records = []
        bounded = []
        storage_error = None
        for block in res.content:
            if isinstance(block, TextContent):
                try:
                    preview, record = budget_with_record(
                        block.text, ev.cwd, ev.tool_name, execution_context=ev.origin.runtime.execution_context,
                    )
                except Exception as error:
                    storage_error = storage_error or capture_error(error, phase="tool.result_hook", context={
                        "tool_name": ev.tool_name, "tool_call_id": ev.call_id,
                    })
                    block = TextContent(english("tools.output.store_failed"))
                else:
                    if record is not None:
                        records.append(record)
                        block = TextContent(preview)
            bounded.append(block)
        res.content = bounded
        if storage_error is not None:
            res.is_error = True
            if not isinstance(res.details, dict):
                res.details = {} if res.details is None else {"tool_details": res.details}
            if isinstance(res.details.get("error"), dict):
                res.details["related_errors"] = [*(res.details.get("related_errors") or []), storage_error]
            else:
                res.details["error"] = storage_error
        res.details = add_output_records(res.details, records)
        return res

    # -- running -----------------------------------------------------------------
    def prompt(self, text: str) -> Handled | None:
        """Process one input and return its outcome when an input handler consumes it."""
        self.command_exit_code = 0
        try:
            return self._prompt(text)
        except SessionSaveError as error:
            self.report_save_error(error)
        except Exception as error:
            command = text[1:].split(" ", 1)[0] if text.startswith("/") else None
            self.report_error(error, phase="command.execute" if command else "session.prompt",
                              context={"command": command} if command else None)
            raise

    def _prompt(self, text: str) -> Handled | None:
        result = self.bus.chain("input", text, self)
        if isinstance(result, Handled):
            if result.message:
                if result.is_error:
                    self.ui.print(result.message, "error")
                else:
                    self.ui.command_result(result.message)
            return result
        text = result
        if text.startswith("/") and not text.startswith("//"):
            name, _, args = text[1:].partition(" ")
            cmd = self.commands.get(name)
            if cmd is not None:
                with self.ui.command_scope():
                    cmd.fn(self, args)
                return
            if name in self.templates:
                body = self.templates[name][1]
                if path := self._template_paths.get(name):
                    try:
                        data = self.main.execution_context.read_bytes(path)
                        if data is None:
                            raise OSError("Template resource is unavailable")
                        _, body = parse_frontmatter(data.decode("utf-8"))
                    except OSError as error:
                        self.ui.print(f"Prompt template resource denied: {error}", "error")
                        return
                try:
                    text = expand_template(body, args, t=self.t)
                except ValueError as error:
                    self.ui.print(f"/{name}: {error}", "error")
                    self.command_exit_code = 1
                    return
            else:
                if name in {
                    "schedule", "schedules", "team", "tasks", "task", "memory", "goal",
                    "plan", "review", "workflow", "todos",
                }:
                    self.ui.print(self.t("harness.commands.retired", name=name), "error")
                else:
                    self.ui.print(self.t("harness.commands.unknown", name=name), "error")
                return
        self.run([UserMessage(text)])

    def report_save_error(self, error: SessionSaveError) -> None:
        key = id(error.store)
        with self._lock:
            if key in self._reported_save_errors:
                return
            self._reported_save_errors.add(key)
            self._failed_stores.append(error.store)
        details = self.report_error(error, phase="session.save", store=error.store, notify=False,
                                    context={"entry_id": error.entry.get("id"), "entry_type": error.entry.get("type")})
        callback = getattr(self.ui, "save_failed", None)
        try:
            if callback is not None:
                callback(error.store.id, str(error.store.path), error_summary(details, t=self.t))
            else:
                self.ui.print(error_summary(details, t=self.t), "error")
        except Exception as reporting_error:
            emergency_write(details, reporting_error)

    @property
    def has_save_failure(self) -> bool:
        return bool(self._failed_stores) or any(store.save_error for store in self._visited_stores)

    def reserve_child_work(self, store):
        """Reserve queued agent work before an extension publishes or starts it."""
        owner = store.id
        with self._lock:
            self.assert_state_change_allowed()
            if pending := self._pending_child_work.get(owner):
                origin, count = pending
            else:
                origin, count = self._main_runtimes.get(owner), 0
                if origin is None:
                    origin = next((child.origin.root_runtime for child in self._child_runtimes.values()
                                   if child.origin.root.id == owner), None)
                if origin is None:
                    raise ValueError("Queued child work requires an originating conversation")
            self._pending_child_work[owner] = (origin, count + 1)
        active = True

        def release():
            nonlocal active
            with self._lock:
                if not active:
                    return
                active = False
                origin, count = self._pending_child_work[owner]
                if count > 1:
                    self._pending_child_work[owner] = (origin, count - 1)
                else:
                    self._pending_child_work.pop(owner)

        return release

    def assert_state_change_allowed(self) -> None:
        if self._notification_depth:
            raise ValueError("State observers cannot start work or change session state reentrantly")

    def notify_state_change(self, event: str, *args) -> None:
        """Publish committed state; observers cannot reenter admission or mutation."""
        self._notification_depth += 1
        try:
            self.bus.emit(event, *args)
        finally:
            self._notification_depth -= 1

    def runtime_is_busy(self, runtime: Runtime) -> bool:
        """Inspect Core-owned running/queued work without invoking mutable observers."""
        if runtime.session is not self:
            raise ValueError("Cannot inspect a runtime owned by another session")
        with self._lock:
            root = runtime.origin.root_runtime
            return (
                root.agent.running or (root is self.main and self.busy)
                or bool(self._pending_child_work.get(root.origin.root.id))
                or any(child.agent.running and child.origin.root_runtime is root for child in self._child_runtimes.values())
            )

    def run(self, prompts: list, *, prepare=None) -> None:
        with self._lock:
            rt = self.main
            if not self.models.wait_for_catalog(lambda: self.model) or rt is not self.main:
                return
            self.assert_state_change_allowed()
            if self._shutdown_started:
                return
            if prepare is not None:
                # A command can bind its selected input atomically to admission.
                # Prepared runs are never queued or replayed after a save failure.
                prompts = prepare(rt)
            if not rt.can_run():
                if prepare is None:
                    self.wakeups.extend(prompts)
                return
            try:
                rt.prepare_run()
            except Exception as error:
                rt.report_error(error, phase="session.run")
                raise
            self.busy = True
        wake = False
        try:
            with self.ui.command_suspended():
                self.bus.emit("before_agent_start", rt, prompts)
                rt.agent.prompt(prompts)
        except Exception as error:
            rt.report_error(error, phase="session.run")
            raise
        finally:
            with self._lock:
                self.busy = False
                self._apply_model_metadata()
                left = rt.agent.drain_queues()
                if left and not self._shutdown_started:
                    self.wakeups.extend(left)
                    wake = rt.can_run()
            self.bus.emit("agent_end", rt)
        if wake:
            self._wake()

    def run_pending(self) -> bool:
        """Run queued notifications, if any. Returns True if a run happened."""
        with self._lock:
            if self._shutdown_started or self.busy or not self.wakeups or not self.main.can_run():
                return False
            msgs = list(self.wakeups)
            self.wakeups.clear()
        self.run(msgs)
        return True

    def steer(self, text: str) -> bool:
        """Queue user input in an active run, or let the caller schedule it later.

        The busy check and enqueue share the same lock as run's final queue
        drain. Checking a UI worker's lifetime is insufficient: the agent may
        already have drained its queues, or the worker may be running a command.
        """
        with self._lock:
            if self._shutdown_started or not self.busy or not self.main.can_run():
                return False
            self.main.agent.steer(UserMessage(text))
        # Queued messages reach the model only after the current tool batch; this tells
        # features right away that the user is present.
        self.bus.emit("user_steer", text, self)
        return True

    def cancel_pending_input(self) -> int:
        """Cancel unconsumed user input, including input handed back after a run."""
        def is_input(message) -> bool:
            return isinstance(message, UserMessage) and message.kind is None

        with self._lock:
            removed = self.main.agent.discard_steering(is_input)
            kept = deque(message for message in self.wakeups if not is_input(message))
            removed += len(self.wakeups) - len(kept)
            self.wakeups.clear()
            self.wakeups.extend(kept)
            return removed

    def runtime_for_store(self, store) -> Runtime | None:
        """Find the originating lead, including an inactive or in-memory session."""
        return self._main_runtimes.get(store.id) if store is not None else self.main

    def retain_diagnostics(self, store, records) -> None:
        with self._lock:
            runtime = self.runtime_for_store(store)
            if self._shutdown_started or runtime is None:
                return
            for record in records:
                # Deletion uses the same lock. Recheck after obtaining an item,
                # too: an extension iterable may re-enter lifecycle operations.
                if self._main_runtimes.get(runtime.store.id) is not runtime:
                    return
                if isinstance(record, dict):
                    runtime.recovery.safely("queue", record)

    def notify(self, text: str, mode: str = "steer", source: str | None = None, *, store=None,
               diagnostics=()) -> None:
        """Deliver to the originating lead; never wake a different selected chat."""
        tag = f' source="{source}"' if source else ""
        msg = UserMessage([TextContent(f"<notification{tag}>\n{text}\n</notification>")], kind="notification")
        with self._lock:
            if self._shutdown_started:
                return
            runtime = self.runtime_for_store(store)
            if runtime is None:
                return
            self.retain_diagnostics(runtime.store, diagnostics)
            if self._main_runtimes.get(runtime.store.id) is not runtime:
                return
            if runtime is not self.main:
                runtime.wakeups.append(msg)
                return
            if self.busy:
                (runtime.agent.steer if mode == "steer" else runtime.agent.follow_up)(msg)
                return
            self.wakeups.append(msg)
        self._wake()

    def _wake(self) -> None:
        self._wakeup.set()
        self.ui.wake()

    def abort(self) -> None:
        self.abort_runtime(self.main)

    def abort_runtime(self, runtime: Runtime) -> None:
        """Latch cancellation for descendants before a main Event can be reused."""
        if runtime.session is not self:
            raise ValueError("Cannot abort a runtime owned by another session")
        with self._lock:
            if runtime is self.main:
                self.models.cancel_catalog_wait()
            runtime.agent.abort()
            for child in tuple(self._child_runtimes.values()):
                if child.descends_from(runtime):
                    child.agent.abort()
        self.bus.emit("runtime_abort", runtime)

    def compact(self, focus: str | None = None) -> dict | None:
        if not self.models.wait_for_catalog(lambda: self.model):
            return None
        return self.main.compact(focus=focus, reason="manual")

    def context_tokens(self) -> int:
        return self.main.context_tokens()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Drain the task. An explicit timeout bounds all waits, including joined children."""
        deadline = time.monotonic() + (600.0 if timeout is None else timeout)
        draining_child = False
        while True:
            self._wakeup.clear()
            if not self.main.can_run():
                return False
            remaining = deadline - time.monotonic()
            root = self.main.origin.root
            required = {
                job.id for job in self.services["jobs"].unreported()
                if job.accounting_store is root and job.required_for_completion
            } if timeout is None else set()
            # A completion can be queued just as an over-deadline child leaves unreported().
            may_run = remaining > 0 or draining_child or bool(required)
            draining_child = bool(required)
            if may_run and self.run_pending():
                continue
            if not self.has_pending_work() and not self.wakeups:
                return True
            messages = self.services.get("agent_messages")
            if required and messages is not None:
                questions = messages.questions(root, required, announced_only=True)
                if required == {q["job_id"] for q in questions}:
                    # Delivery precedes announcement. Drain a question that arrived between
                    # the initial run_pending() and taking the mailbox snapshot.
                    if self.run_pending():
                        continue
                    raise UnansweredAgentQuestions(", ".join(q["message_id"] for q in questions))
            if not required and remaining <= 0:
                return False
            # Extensions can finish pending work without delivering a notification.
            self._wakeup.wait(0.1 if required else min(0.1, remaining))

    @property
    def io_bridge(self) -> AsyncSDKBridge:
        with self._lock:
            if self._io_bridge is None:
                from ..ai.providers._http import AsyncSDKBridge

                self._io_bridge = AsyncSDKBridge()
                if self._shutdown_started:
                    self._io_bridge.close()
            return self._io_bridge

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown_started:
                return
            self._shutdown_started = True
            self.models.stop_event.set()
            self.wakeups.clear()
        self.abort()
        for runtime in tuple(self._child_runtimes.values()):
            runtime.agent.abort()
        try:
            try:
                if self._io_bridge is not None:
                    self._io_bridge.close()
            finally:
                self.bus.emit("session_shutdown", self)
        finally:
            try:
                self.cleanup_extensions()
            finally:
                try:
                    self.cleanup_empty_stores()
                finally:
                    for runtime in (*self._main_runtimes.values(), *self._child_runtimes.values()):
                        runtime.diagnostic_access.close()
                    self.diagnostics.close()

    def cleanup_empty_stores(self) -> None:
        """Remove only empty stores visited by this process, including abandoned /new sessions."""
        for store in self._visited_stores:
            try:
                ephemeral = store.path is None
                if not ephemeral:
                    store.discard_if_empty()
                    if store.path.exists():
                        continue
                self._discard_artifacts(store.id, keep_outputs=ephemeral and self.retain_eval_outputs)
            except OSError as error:
                self.report_error(error, phase="session.cleanup", store=store)
