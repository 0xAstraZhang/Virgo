"""One conversation's model-call, ownership and cancellation policy."""

from __future__ import annotations

import copy
import random
import threading
import time
import uuid
from collections import deque
from dataclasses import replace
from pathlib import Path

from .. import ai
from ..agent import Agent, AgentConfig, AgentEvent, AgentTool, ToolCallEvent
from ..agent.types import AgentStream, RequestTools
from ..ai.providers._errors import retry_after_seconds
from ..ai.stream import EventStream, StreamEvent, aborted_event
from ..ai.types import (
    AssistantMessage,
    Context,
    StreamOptions,
    TextContent,
)
from ..diagnostics import capture_error, safe_text
from ..execution_policy import normalize_approval_policy
from ..i18n import english
from ..tools.shell import ShellTool
from . import compaction as compaction_mod
from .compaction_records import compacted_message, summary_message, summary_user_notes
from .contracts import RuntimeHost
from .origin_context import ExecutionOrigin
from .prompt import RuntimeContext, build_system
from .runtime_limits import RequestBudget
from .store import SessionSaveError, SessionStore
from .telemetry import record_call
from .transcript_records import transcript_record
from .ui import effort_levels


def _classify_tool_error(res, default_kind: str | None) -> str | None:
    """Classify execution/permission/sub-agent error details without coupling Layer 1 loop."""
    details = res.details if isinstance(res.details, dict) else {}
    status, boundary = details.get("status"), details.get("boundary")
    kind = default_kind
    if (
        status in ("execution_unavailable", "execution_failed")
        or isinstance(boundary, dict) and boundary.get("cleanup") == "failed"
    ):
        kind = "fatal"
    elif status == "file_error" and kind == "blocked":
        kind = None  # A file path could not be resolved during admission.
    elif status in ("resource_denied", "high_risk_denied"):
        kind = "blocked"
    elif details.get("related_errors") and kind is None:
        kind = "fatal"
    if kind == "blocked" and status == "invalid_workdir":
        return None
    if kind == "blocked" and res.as_text().strip().lower() == "sub-agent was aborted.":
        return None
    return kind


def _subagent_effort(model: ai.Model, configured: str | None, inherited: str | None) -> str | None:
    """Choose a level the child adapter can actually send without remapping."""
    levels = effort_levels(model) if model.reasoning else ()
    supported = {level for level in levels if ai.resolved_effort(model, level).wire == level}
    if configured is not None:
        if configured not in supported:
            raise ValueError(f"Unsupported subagents.effort {configured!r} for {model.spec}")
        return configured
    candidates = (inherited, model.default_reasoning_level, model.automatic_effort)
    return next((level for level in candidates if level in supported), None)


class Runtime:
    """One conversation and its model-call, ownership and cancellation policy."""

    def __init__(
        self,
        session: RuntimeHost,
        name: str,
        role: str,
        *,
        cwd: Path | None = None,
        store: SessionStore | None = None,
        messages: list | None = None,
        ids: list | None = None,
        tools: list[AgentTool] | None = None,
        system_extra: str | None = None,
        model: ai.Model | None = None,
        effort: str | None = None,
        max_turns: int | None = None,
        signal: threading.Event | None = None,
        compaction: bool = True,
        origin_parent: ExecutionOrigin | None = None,
        accounting_store=None,
        request_budget: RequestBudget | None = None,
        approval_policy: str | None = None,
        execution_context=None,
        parent_tool_call_id: str | None = None,
        description: str = "",
        job_id: str | None = None,
    ):
        self.session = session
        self.request_budget = request_budget or RequestBudget(session.settings.get("budget.maxModelCalls"))
        self.name = name
        self.role = role
        self.parent_tool_call_id = parent_tool_call_id
        self.description = description
        self.job_id = job_id
        self.cwd = Path(cwd or session.cwd)
        self.store = store
        self.accounting_store = accounting_store if accounting_store is not None else (store if role == "main" and store is not None else session.store)
        if role != "main" and origin_parent is None:
            origin_parent = getattr(getattr(session, "main", None), "origin", None)
        self.parent = origin_parent.runtime if origin_parent is not None else None
        self.approval_policy = normalize_approval_policy(approval_policy) if approval_policy is not None else None
        if origin_parent is not None:
            origin_parent.root.capture()  # Capture the task branch before a child can be queued or switched away.
            self.accounting_store = origin_parent.root
        self.construction_context = RuntimeContext(role, self.cwd, store, self.accounting_store, origin_parent)
        self.ids: list = list(ids or [])
        self._model = model or (self.parent or session).model
        self._effort = effort
        if role == "subagent":
            # A locked child cannot opt into a provider-selected refusal fallback.
            if self._model.api == "anthropic":
                self._model = replace(self._model, options={**self._model.options, "fallbacks": False})
            parent_model = self.parent.model
            inherited = ai.resolved_effort(parent_model, self.parent.effort_for(parent_model)).effective
            self._effort = _subagent_effort(self._model, effort, inherited)
        self.compactor = compaction_mod.CompactionController(self)
        self.system_extra = system_extra
        self.tools = tools if tools is not None else session.tools_for(role)
        self._dynamic_tools = tools is None
        self._allowed_tool_names = {tool.name for tool in self.tools}
        self._tool_version, registered = session.tool_snapshot(role)
        self._registered_tools = {tool.name: tool for tool in registered}
        self.compaction = compaction
        self.compacted_at = 1 if messages and getattr(messages[0], "kind", None) == "summary" else 0
        self._call_started: float | None = None  # set per model call; None for loop-made messages
        self.run_id: str | None = None
        self._prepared_run = False
        self.execution_active = False
        self._model_call_id: str | None = None
        self._last_request_header: dict | None = None
        self._attempt_number = 0
        self.wakeups: deque = deque()
        self.diagnostic_id = uuid.uuid4().hex
        self.system = ""
        if execution_context is not None:
            self.execution_context = execution_context
        session.services["execution"].capture_runtime(self)
        self.rebuild_system()
        cfg = AgentConfig(
            tools=self.tools,
            call_model=self.call_model,
            name=name,
            cwd=self.cwd,
            before_tool_call=self._before_tool,
            before_tool_execute=session._before_tool_execute,
            after_tool_call=session._after_tool,
            should_stop=lambda _msgs: session.bus.first("agent_stop", self),
            max_turns=max_turns,
            can_run=self.can_run,
            on_error=lambda details: self.report_error(details, phase="agent.listener"),
            classify_tool_error=_classify_tool_error,
        )
        self.agent = Agent(cfg, messages=list(messages or []), signal=signal)
        self.origin = ExecutionOrigin(self, origin_parent)
        self.agent.subscribe(self._on_event)
        self._store_unsubs: list = []
        seen_stores: set[int] = set()
        for bound in (self.store, self.accounting_store):
            if bound is not None and id(bound) not in seen_stores:
                seen_stores.add(id(bound))
                self._store_unsubs.append(
                    bound.register_failure_handler(signal=self.agent.signal, listener=session.report_save_error)
                )

    def release_store_handlers(self) -> None:
        for unregister in self._store_unsubs:
            unregister()
        self._store_unsubs.clear()

    def descends_from(self, ancestor: Runtime) -> bool:
        parent = self.parent
        while parent is not None:
            if parent is ancestor:
                return True
            parent = parent.parent
        return False

    def previous_summary_files(self) -> tuple[list[str], list[str]] | None:
        if self.store is None or not self.ids:
            return None
        prev_entry = self.store.by_id.get(self.ids[0], {})
        details = prev_entry.get("details")
        if not details:
            return None
        return list(details.get("read_files", [])), list(details.get("modified_files", []))

    def previous_summary_user_notes(self) -> list[str]:
        if self.store is None or not self.ids:
            return []
        return summary_user_notes(self.store.by_id.get(self.ids[0], {}))

    def on_compaction_before(self) -> None:
        self.session.bus.emit("before_compact", self)

    def on_compaction_error(self, detail: str) -> None:
        self.session.ui.print(self.session.t("harness.compact.failed", error=detail), "error")

    def commit_prune(
        self, updates: list[tuple[int, str]], *, tokens_before: int, reclaimed: int, reason: str,
    ) -> dict:
        pruned_by_id: dict[str, str] = {}
        for i, stub in updates:
            self.messages[i] = compacted_message(replace(self.messages[i], content=[TextContent(stub)]))
            entry_id = self.ids[i] if i < len(self.ids) else None
            if entry_id is not None:
                pruned_by_id[entry_id] = stub
        if self.store is not None and pruned_by_id:
            self.store.append(
                "compaction",
                mode="prune",
                pruned=pruned_by_id,
                tokens_before=tokens_before,
                tokens_reclaimed=reclaimed,
                reason=reason,
            )
        self.compacted_at = len(self.messages)
        if self.session.run_telemetry is not None:
            self.session.run_telemetry.compaction("prune", self.name, reason)
        return {
            "mode": "prune",
            "tokens_before": tokens_before,
            "tokens_reclaimed": reclaimed,
            "pruned_count": len(updates),
        }

    def commit_summary(
        self,
        summary: str,
        timestamp: float,
        kept_msgs: list,
        kept_ids: list,
        *,
        tokens_before: int,
        reason: str,
        strategy: str,
        read_files: list[str],
        modified_files: list[str],
        user_notes: list[str],
    ) -> dict:
        entry_id = None
        if self.store is not None:
            entry = self.store.append(
                "compaction",
                mode="summary",
                summary=summary,
                summary_timestamp=timestamp,
                kept_ids=[k for k in kept_ids if k],
                tokens_before=tokens_before,
                reason=reason,
                strategy=strategy,
                details={"read_files": read_files, "modified_files": modified_files,
                         **({"user_notes": user_notes} if user_notes else {})},
            )
            entry_id = entry["id"]
        self.messages[:] = [summary_message(summary, timestamp=timestamp, user_notes=user_notes), *kept_msgs]
        self.ids[:] = [entry_id, *kept_ids]
        self.compacted_at = len(self.messages)
        self.rebuild_system()
        self.session.bus.emit("compact", self, summary)
        if self.session.run_telemetry is not None:
            self.session.run_telemetry.compaction("summary", self.name, reason)
        return {
            "mode": "summary",
            "strategy": strategy,
            "tokens_before": tokens_before,
            "summary": summary,
            "kept": len(kept_msgs),
        }

    @property
    def messages(self) -> list:
        return self.agent.messages

    @property
    def model(self) -> ai.Model:
        return self._model

    @model.setter
    def model(self, model: ai.Model) -> None:
        self.compactor.reset(unless_model=model)
        self._model = model

    def rebuild_system(self) -> None:
        self.construction_context = replace(self.construction_context, execution_context=self.execution_context)
        self.system = build_system(self.session, self.role, self.system_extra, self.cwd,
                                   tools=self.tools, context=self.construction_context, runtime=self)

    def effort_for(self, model: ai.Model) -> str | None:
        if self.role == "subagent" or self._effort is not None:
            return self._effort
        return (self.parent or self.session).effort_for(model)

    def can_run(self) -> bool:
        errors = [bound.save_error for bound in (self.store, self.accounting_store)
                  if bound is not None and bound.save_error is not None]
        for error in errors:
            self.session.report_save_error(error)
        return not errors

    @property
    def cancel_signal(self) -> threading.Event:
        """Cancellation signal governing this runtime's active or next turn."""
        return self.agent.signal

    def matches_request_fallback(self, context: Context, failed: AssistantMessage) -> bool:
        """Return whether any registered request fallback recognizes ``failed`` without side effects."""
        for _order, _name, _handler, matches in sorted(self.session.request_fallbacks, key=lambda item: item[0]):
            if matches is not None and matches(context, failed):
                return True
        return False

    def _before_tool(self, ev: ToolCallEvent):
        ev.origin = self.origin
        return self.session._before_tool(ev)

    @property
    def permission_snapshot(self):
        return getattr(self.execution_context, "permission_snapshot", None)

    def refresh_permission_snapshot(self) -> None:
        """Capture the current selection for a new task, not an older run."""
        self.session.services["execution"].capture_runtime(self)

    def prepare_run(self) -> None:
        """Bind startup hooks to this run before its first model request exists."""
        self.refresh_permission_snapshot()
        self.compactor.prepare_run()
        self.run_id = uuid.uuid4().hex
        self._model_call_id = None
        self._attempt_number = 0
        self._prepared_run = True
        self.execution_active = True

    def _on_event(self, ev: AgentEvent) -> None:
        if self.session.run_telemetry is not None and ev.type in ("tool_execution_start", "tool_execution_end"):
            self.session.run_telemetry.tool_event(ev)
        if ev.type == "message_end" and isinstance(ev.message, AssistantMessage):
            self.compactor.on_usage(ev.message)
        if ev.type == "agent_end":
            self.execution_active = False
        if ev.type == "agent_start":
            if not self._prepared_run:
                self.prepare_run()  # Children can call agent.prompt() without AgentSession.run().
            self._prepared_run = False
        self._diagnose_event(ev)
        try:
            self._record_event(ev)
        except SessionSaveError as error:
            self.session.report_save_error(error)
        self.can_run()
        self.session.bus.emit("agent_event", ev, self)
        if ev.type == "turn_end":
            self.session.bus.emit("turn_end", ev, self)
        if self.role == "main" or self.accounting_store is None or self.accounting_store.id == self.session.store.id:
            self.session.ui.on_event(ev)

    def diagnostic_context(self, **extra) -> dict:
        owner = self.store if self.role == "main" and self.store is not None else self.accounting_store
        return {
            "agent": self.name,
            "role": self.role,
            "session_id": owner.id if owner is not None else None,
            "accounting_session_id": self.accounting_store.id if self.accounting_store is not None else None,
            "run_id": self.run_id,
            "runtime_id": self.diagnostic_id,
            "model_call_id": self._model_call_id,
            "model": self.model.spec,
            "api": self.model.api,
            **extra,
        }

    def report_error(self, error, *, phase: str, context=None, notify=True, kind="fatal", code=None) -> dict:
        owner = self.store if self.role == "main" and self.store is not None else self.accounting_store
        return self.session.report_error(
            error, phase=phase, store=owner,
            context=self.diagnostic_context(**(context or {})), notify=notify, kind=kind, code=code,
        )

    def record_model_error(self, message, *, purpose="agent", notify=False, context=None) -> dict | None:
        if message.stop_reason != "error":
            return None
        details = message.error_details or capture_error(
            message.error_message or "The model request failed without an error message.",
            phase="model.request", kind=message.error_kind or "fatal", code="MODEL_REQUEST_FAILED",
        )
        message.error_message = safe_text(message.error_message or details["message"])
        message.error_details = self.report_error(
            details, phase="model.request", notify=notify,
            context={
                "purpose": purpose,
                "model": f"{message.provider}/{message.model}" if message.provider and message.model else self.model.spec,
                "api": message.api or self.model.api,
                "attempt": self._attempt_number,
                **(context or {}),
            },
        )
        return message.error_details

    def _diagnose_event(self, ev: AgentEvent) -> None:
        if ev.type == "message_end" and isinstance(ev.message, AssistantMessage):
            self.record_model_error(ev.message, notify=True)
        elif ev.type == "tool_execution_end" and ev.result is not None and isinstance(ev.result.details, dict):
            details = ev.result.details
            if not isinstance(details.get("error"), dict) and not details.get("related_errors"):
                return
            context = {
                "tool_name": ev.tool_name, "tool_call_id": ev.tool_call_id,
                **{key: details[key] for key in (
                    "duration", "exit_code", "status", "timeout", "execution", "server", "stderr",
                ) if key in details},
            }
            if isinstance(details.get("error"), dict):
                details["error"] = self.report_error(
                    details["error"], phase="tool.execute", context=context,
                    notify=details["error"].get("kind") != "blocked",
                )
            if details.get("related_errors"):
                details["related_errors"] = [
                    self.report_error(error, phase="tool.execute", context=context, notify=False)
                    for error in details["related_errors"] if isinstance(error, dict)
                ]
                if isinstance(details.get("error"), dict):
                    details["error"] = {
                        **details["error"],
                        "related_error_ids": [error["error_id"] for error in details["related_errors"]],
                    }

    def _record_event(self, ev: AgentEvent) -> None:
        if ev.type != "message_end":
            if self.store is not None and (record := transcript_record(ev)) is not None:
                kind, data = record
                self.store.append("custom", kind=kind, data=data)
            return
        try:
            entry_id = self.store.append_message(ev.message) if self.store else None
        except SessionSaveError as error:
            entry_id = error.entry["id"]
            self.session.report_save_error(error)
        self.ids.append(entry_id)
        if self.role != "main" and isinstance(ev.message, AssistantMessage) and self._call_started is not None:
            # Loop notices (turn limit, paused search) are not model calls.
            record_call(
                self.accounting_store, self.model, ev.message, purpose="agent",
                started=self._call_started, effort=self.effort_for(self.model), agent=self.name,
            )
            self._call_started = None

    def compact(self, focus: str | None = None, reason: str = "manual", *, model=None) -> dict | None:
        return self.compactor.compact(focus, reason, model=model)

    def context_tokens(self, *, estimate_only: bool = False) -> int:
        # Status refreshes must not invoke extension hooks or search approvals.
        if not estimate_only:
            reported = compaction_mod.reported_context_tokens(self.messages, self.compacted_at)
            if reported is not None:
                return reported
        context = self._base_context(self.messages, self.tools)
        return compaction_mod.estimate_tokens(context.messages, len(context.messages),
                                              system=context.system, tools=context.tools)

    def _base_context(self, messages: list, tools: list[AgentTool]) -> Context:
        """Assemble model instructions and tool declarations for this runtime."""
        s = self.session
        system = self.system + "\n\n<language>\n" + english("harness.response_language") + "\n</language>"
        execution_provider = s.services["execution"]
        filter_tools = getattr(execution_provider, "filter_tools", None)
        visible_tools = filter_tools(self, tools) if callable(filter_tools) else tools
        interactive = getattr(s.ui, "interactive", False)
        specs = [tool.spec() for tool in visible_tools if interactive or not tool.requires_interactive_ui]
        if instructions := execution_provider.instructions(self):
            system += "\n\n" + instructions
        return Context(system, messages, specs)

    def request_context(self, messages: list, model=None) -> Context:
        """Use the same instructions, tools and extension view for generation and compaction."""
        return self._prepared_request(messages, model or self.model)[0]

    def _prepared_request(self, messages, model) -> tuple[Context, list[AgentTool]]:
        s = self.session
        view = s.bus.chain("context", list(messages), self)
        tools = self.tools.copy()
        context = self._base_context(view, tools)
        for _order, _name, prepare in sorted(s.request_preparers, key=lambda item: item[0]):
            prepare(self, context, model)
        return context, tools

    # -- model calls ---------------------------------------------------------
    def _runtime_tools(self, registered):
        local = [tool for tool in self.tools if self._registered_tools.get(tool.name) is not tool
                 or (self.role != "main" and isinstance(tool, ShellTool))]
        local_names = {tool.name for tool in local}
        allowed = [tool for tool in registered if tool.name not in local_names and (
            self._dynamic_tools or tool.name in self._allowed_tool_names
        )]
        return [*allowed, *local]

    def refresh_tools(self) -> None:
        """Adopt registered tools at a request boundary while retaining local restrictions."""
        version, registered = self.session.tool_snapshot(self.role)
        if version == self._tool_version:
            return
        self.tools[:] = self._runtime_tools(registered)
        self.agent.cfg.tools = self.tools
        self._registered_tools = {tool.name: tool for tool in registered}
        self._tool_version = version
        self.rebuild_system()

    def _record_request_header(self, model: ai.Model, options: StreamOptions) -> None:
        resolution = ai.resolved_effort(model, options.effort)
        header = {
            "model": model.id, "provider": model.provider, "api": model.api,
            "requested_effort": options.effort, "wire_effort": resolution.wire,
            "effective_effort": resolution.effective,
            **ai.output_limit_metadata(model, options.max_tokens),
        }
        if header != self._last_request_header:
            try:
                self.store.append("custom", kind="request_header", data=header)
            except SessionSaveError as error:
                self.session.report_save_error(error)
            self._last_request_header = header

    def call_model(self, messages: list, signal: threading.Event) -> EventStream:
        if self.can_run() and not signal.is_set():
            self.session.bus.emit("runtime_request", self)
        self._call_started = time.monotonic()
        self._model_call_id = uuid.uuid4().hex
        self._attempt_number = 0
        fallback = AssistantMessage(api=self.model.api, provider=self.model.provider, model=self.model.id)
        declared = RequestTools()

        def request_tools():
            version, registered = self.session.tool_snapshot(self.role)
            tools = self.tools if version == self._tool_version else self._runtime_tools(registered)
            return declared.for_dispatch(tools)

        return AgentStream(self._attempts(messages, signal, declared), fallback, request_tools)

    def _attempts(self, messages: list, signal: threading.Event, declared: RequestTools):
        s = self.session
        max_retries = int(s.settings.get("retry.maxRetries", 3))
        wait_budget = max(0.0, float(s.settings.get("retry.maxWaitSeconds", 120)))
        retries = overloaded = 0
        overflow_pruned = False
        content_filter_pruned = False
        overflow_summarized = False
        request_fallbacks = 0
        model = self.model
        checked_model = None
        while True:
            if not self.can_run() or signal.is_set():
                yield aborted_event(AssistantMessage())
                return
            self.refresh_tools()
            max_tokens = s.settings.get("maxTokens")
            model_key = (model.spec, compaction_mod.effective_input_window(model, max_tokens))
            if model_key != checked_model:
                if self.compactor.before_request(model) == "cancelled":
                    yield aborted_event(AssistantMessage())
                    return
            checked_model = model_key
            if not self.can_run() or signal.is_set():
                yield aborted_event(AssistantMessage())
                return
            ctx, tools = self._prepared_request(messages, model)
            declared.catalog = {tool.name: tool for tool in tools}
            declared.schemas = {spec.name: copy.deepcopy(spec.parameters) for spec in ctx.tools}
            wire_max_tokens = max_tokens
            if (
                max_tokens is None
                and model.api not in ("anthropic", "openai-codex")
                and model.context_window > 0
                and model.max_tokens > compaction_mod._MAX_OUTPUT_RESERVE
            ):
                est_input = compaction_mod.estimate_tokens(
                    ctx.messages, len(ctx.messages), system=ctx.system, tools=ctx.tools,
                )
                reported_input = compaction_mod.reported_context_tokens(self.messages, self.compacted_at) or 0
                safe_input = max(int(est_input * 1.15) + 4096, reported_input)
                clamped = min(
                    model.max_tokens,
                    max(compaction_mod._MAX_OUTPUT_RESERVE, model.context_window - safe_input),
                )
                if clamped < model.max_tokens:
                    wire_max_tokens = clamped
            opts = StreamOptions(
                signal=signal, max_tokens=wire_max_tokens, effort=self.effort_for(model),
                prompt_cache_key=self.diagnostic_id, io_bridge=s.io_bridge,
                before_dispatch=self._record_request_header if self.role == "main" and self.store is not None else None,
                **s.attempt_options(
                    self.accounting_store, "agent", self.name, model_call_id=self._model_call_id, attempt=self._attempt_number + 1,
                ),
            )
            if not self.can_run() or signal.is_set():
                yield aborted_event(AssistantMessage())
                return
            request_model = model
            self.request_budget.consume()
            self._attempt_number += 1
            self._call_started = time.monotonic()
            failed: AssistantMessage | None = None
            with ai.stream(model, ctx, opts) as events:
                for ev in events:
                    if ev.type == "error" and ev.partial.stop_reason == "error":
                        failed = ev.partial
                        break
                    yield ev
            if failed is None:
                return
            duration = time.monotonic() - self._call_started
            self.record_model_error(failed, context={
                "model": request_model.spec, "api": failed.api or request_model.api,
                "max_retries": max_retries, "duration": round(duration, 6),
            })
            if failed.native_started:
                # Hosted work may already have been billed. Preserve its evidence
                # and let the user resume rather than silently replaying the turn.
                break
            if failed.error_kind == "content_filter":
                if content_filter_pruned or signal.is_set() or messages is not self.messages:
                    break
                prune = compaction_mod.prune_content_filter_results(self)
                if not prune:
                    break
                s.ui.print(s.t("harness.content_filter.pruned", count=prune["pruned_count"]), "warn")
                record_call(self.accounting_store, request_model, failed, purpose="retry",
                            started=self._call_started, duration=duration, effort=opts.effort, agent=self.name)
                content_filter_pruned = True
                yield StreamEvent("retry", failed)
                continue
            fallback_purpose = None
            if request_fallbacks < 2 and not signal.is_set():
                for _order, _name, handler, _matches in sorted(s.request_fallbacks, key=lambda item: item[0]):
                    if purpose := handler(self, request_model, ctx, failed):
                        fallback_purpose = purpose
                        break
            if fallback_purpose is not None:
                request_fallbacks += 1
                record_call(self.accounting_store, request_model, failed, purpose=fallback_purpose,
                            started=self._call_started, duration=duration, effort=opts.effort, agent=self.name)
                yield StreamEvent("retry", failed)
                continue
            if (failed.error_kind == "overflow" and not overflow_summarized and self.compaction
                    and s.settings.get("compaction.enabled", True) and not signal.is_set()):
                yield StreamEvent("retry", failed)
                outcome = self.compactor.on_overflow(model, allow_prune=not overflow_pruned)
                if outcome == "cancelled":
                    yield aborted_event(AssistantMessage())
                    return
                overflow_summarized = outcome != "pruned"
                if outcome in ("pruned", "summarized"):
                    overflow_pruned = True
                    record_call(self.accounting_store, request_model, failed, purpose="retry",
                                started=self._call_started, duration=duration, effort=opts.effort, agent=self.name)
                    continue
            elif failed.error_kind == "retryable" and retries < max_retries and not signal.is_set():
                retries += 1
                text = (failed.error_message or "").lower()
                if "overload" in text or "529" in text:
                    overloaded += 1
                    fb = s.settings.get("retry.fallbackModel")
                    if self.role != "subagent" and overloaded >= 2 and fb and model.spec != fb:
                        model = s.resolve(fb)
                        s.ui.print(s.t("harness.retry.fallback", model=model.spec), "warn")
                delay = min(32.0, 0.5 * 2**retries) * (1 + random.random() * 0.25)
                details = failed.error_details or {}
                minimum_delay = retry_after_seconds(details)
                if minimum_delay is not None:
                    delay = max(delay, minimum_delay)
                if delay > wait_budget:
                    s.ui.print(s.t("harness.retry.budget"), "warn")
                    yield StreamEvent("error", failed)
                    return
                wait_budget -= delay
                reference = s.t("harness.error.id", id=details.get("error_id", s.t("common.unavailable")))
                if details.get("log_path"):
                    reference += "\n" + s.t("harness.diagnostics.path", path=details["log_path"])
                elif details.get("logging_error"):
                    reference += "\n" + s.t("harness.diagnostics.unsaved")
                s.ui.print(
                    s.t("harness.retry.wait", error=failed.error_message, delay=delay, retries=retries, maximum=max_retries) + "\n"
                    + safe_text(reference), "warn",
                )
                yield StreamEvent("retry", failed)
                if signal.wait(delay):
                    failed.stop_reason = "aborted"
                    yield StreamEvent("error", failed)
                    return
                record_call(self.accounting_store, request_model, failed, purpose="retry",
                            started=self._call_started, duration=duration, effort=opts.effort, agent=self.name)
                continue
            break
        if failed.error_kind == "content_filter":
            guidance = s.t("harness.content_filter.guidance")
            if guidance not in (failed.error_message or ""):
                failed.error_message = f"{failed.error_message}\n{guidance}" if failed.error_message else guidance
        yield StreamEvent("error", failed)
