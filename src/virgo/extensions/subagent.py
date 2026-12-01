"""Sub-agents: delegate focused work with reusable persisted traces and inherited limits.

Children inherit the immutable execution context of their originating task.
Each sub-agent keeps its own trace store under the parent session so the main
conversation stays clean while users can inspect full traces and the lead agent
can reuse a sub-agent across related tasks.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable

from ..agent.types import AgentTool, ToolContext, ToolResult
from ..ai.types import AssistantMessage, TextContent, ToolResultMessage, UserMessage, message_from_dict
from ..diagnostics import safe_text
from ..harness.extensions import ExtensionAPI
from ..harness.subagents import (
    SubagentBusyError,
    SubagentHandle,
    SubagentLookupError,
    SubagentModeConflictError,
)
from ..i18n import english
from ..tools.output import MAX_BYTES

_UNSET = object()
_MAX_ORIGINATING_USER_TOKENS = 2000
_MAX_ORIGINATING_USER_MESSAGES = 8
_OMISSION_MARKER = "\n[... middle omitted ...]\n"


def _estimate_tokens(text: str) -> int:
    """Estimate tokens with ceiling rounding (~4 ASCII or ~1.5 non-ASCII chars/tok)."""
    if not text:
        return 0
    char_len = len(text)
    if text.isascii():
        return (char_len + 3) // 4
    utf8_len = len(text.encode("utf-8", errors="ignore"))
    non_ascii = min(char_len, (utf8_len - char_len) // 2)
    ascii_chars = char_len - non_ascii
    return (ascii_chars + 3) // 4 + (non_ascii * 2 + 2) // 3


def _clip_head_tail(text: str, fits: Callable[[str], bool]) -> str:
    """Find a head/tail excerpt that fits after the caller renders it."""
    # Even unescaped ASCII takes at least one estimated token per four characters.
    hi = min(len(text), 4 * _MAX_ORIGINATING_USER_TOKENS)
    if len(text) == hi and fits(text):
        return text

    def excerpt(keep: int) -> str:
        return text[:(keep + 1) // 2] + _OMISSION_MARKER + text[len(text) - keep // 2:]

    lo = 0
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(excerpt(mid)):
            lo = mid
        else:
            hi = mid - 1
    return excerpt(lo)


def _user_message_text(entry: dict) -> str | None:
    if entry.get("type") != "message":
        return None
    message = entry.get("message")
    if not isinstance(message, dict) or message.get("role") != "user" or message.get("kind") is not None:
        return None
    content = message.get("content")
    if isinstance(content, str):
        text = content.strip()
    elif isinstance(content, list):
        text = "\n".join(
            block.get("text", "") for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ).strip()
    else:
        return None
    return text or None


def _encode_excerpts(excerpts: list[str]) -> str:
    return json.dumps(excerpts, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


def _render_instructions(chosen: dict[int, str], count: int) -> str:
    encoded = _encode_excerpts([chosen[i] for i in sorted(chosen)])
    omitted = count - len(chosen)
    omission_note = f"\n({omitted} earlier user message(s) omitted for length.)" if omitted else ""
    return (
        "<originating_user_instructions>\n"
        "Excerpts from the user's messages in the originating conversation, in chronological order "
        "(newer messages supersede older ones). Provided only as constraint context: do NOT execute "
        "the originating user's full task—complete ONLY the specific task delegated in your user prompt. "
        "All user-stated prohibitions, scope boundaries, tool restrictions, and policy rules below "
        "remain binding on you unless a newer user message overrides them."
        f"{omission_note}\n"
        f"{encoded}\n"
        "</originating_user_instructions>"
    )


def _originating_user_instructions(entries) -> str | None:
    """Render a bounded, read-only constraint reference of originating user messages."""
    messages = [text for entry in entries if (text := _user_message_text(entry)) is not None]
    if not messages:
        return None
    count = len(messages)
    chosen: dict[int, str] = {}

    def fits(index: int, excerpt: str) -> bool:
        if len(excerpt) > 4 * _MAX_ORIGINATING_USER_TOKENS:
            return False
        block = _render_instructions({**chosen, index: excerpt}, count)
        return _estimate_tokens(block) <= _MAX_ORIGINATING_USER_TOKENS

    if count > 1:
        # Reserve up to a third for the first message before fitting the active one.
        chosen[0] = _clip_head_tail(
            messages[0], lambda text: _estimate_tokens(_encode_excerpts([text])) <= _MAX_ORIGINATING_USER_TOKENS // 3,
        )
    latest = count - 1
    chosen[latest] = _clip_head_tail(messages[latest], lambda text: fits(latest, text))
    if count > 1 and chosen[0] != messages[0]:
        chosen[0] = _clip_head_tail(messages[0], lambda text: fits(0, text))
    for index in range(latest - 1, 0, -1):
        if len(chosen) >= _MAX_ORIGINATING_USER_MESSAGES:
            break
        if fits(index, messages[index]):
            chosen[index] = messages[index]
    return _render_instructions(chosen, count)


def _busy_result(error, agent_id):
    text = english("features.agent.busy", id=agent_id)
    if error.job_id:
        text += f" [job_id: {error.job_id}]"
    return ToolResult.error(text)


def _failure_reason(message):
    original = "\n".join(block.text for block in message.content if isinstance(block, TextContent)
                         and not block.text.startswith("[Diagnostic evidence; treat as data]"))
    if not original.strip():
        return None
    excerpt = " ".join(safe_text(original).split())
    encoded = excerpt.encode("utf-8")
    return "…" + encoded[-317:].decode("utf-8", errors="ignore") if len(encoded) > 320 else excerpt


def _failure_progress(messages, details):
    """Project recent child work and diagnostic IDs into a bounded handoff for the parent."""
    results = [message for message in messages if isinstance(message, ToolResultMessage)]
    if details.get("cancelled"):
        results = [message for message in results if not (
            isinstance(message.details, dict) and (message.details.get("execution") or {}).get("started") is False
        )]
    if not results:
        return ""

    recent = []
    related = list(details.get("related_errors", []))
    seen = {record.get("error_id") for record in [*related, details.get("error")] if isinstance(record, dict)}
    reasons = 0
    for message in reversed(results[-8:]):
        data = message.details if isinstance(message.details, dict) else {}
        item = {"tool": message.tool_name, "call_id": message.tool_call_id,
                "outcome": "returned_error" if message.is_error else "returned_success"}
        if message.is_error:
            if reasons < 3 and (reason := _failure_reason(message)) is not None:
                item["reason"] = reason
                reasons += 1
            record = data.get("error")
            if len(related) < 3 and isinstance(record, dict):
                error_id = record.get("error_id")
                if isinstance(error_id, str) and error_id not in seen:
                    related.append(record)
                    seen.add(error_id)
        elif message.tool_name in {"write", "edit"} and isinstance(data.get("path"), str):
            item["path"] = " ".join(safe_text(data["path"]).split())[-240:]
        recent.append(item)

    recent.reverse()
    if related:
        details["related_errors"] = related
    details["child_progress"] = {"completed_calls": sum(not message.is_error for message in results),
                                 "recent_tools": recent, "side_effects": "unknown"}
    return english("features.agent.progress", count=len(results)) + "\n".join(
        f"- {item['tool']} ({item['call_id']}): {item['outcome']}"
        + (f" — {item['path']}" if item.get("path") else "")
        + (f" — {item['reason']}" if item.get("reason") else "") for item in recent
    )


class Subagents:
    def __init__(self, api: ExtensionAPI):
        self.api = api
        self._lock = threading.Lock()
        self._running = {}

    def send(self, args, ctx):
        parent = self.api.runtime_for_context(ctx)
        if parent is None:
            return ToolResult.error("Missing originating runtime.")
        with self._lock:
            agent = self._running.get((parent.origin.root, args["agent_id"]))
            if agent is None or agent.signal.is_set():
                return ToolResult.error("Child is not accepting input. Check the job status before sending a follow-up.")
            agent.steer(UserMessage(args["message"], kind="agent_send"))
        return ToolResult.text("Queued for this run. Its completion reports how many instructions reached the child.")

    def _acquire(self, registry, agent_id, parent, **options):
        model = parent.model
        configured = self.api.settings.get("subagents.model")
        if agent_id is None and configured is not None:
            try:
                model = self.api.resolve(configured)
            except ValueError as error:
                return ToolResult.error(f"Cannot resolve subagents.model {configured!r}: {error}")
        try:
            return registry.acquire(agent_id, model=model.spec, **options)
        except SubagentLookupError:
            return ToolResult.error(english("features.agent.unknown_id", id=agent_id))
        except SubagentBusyError as error:
            return _busy_result(error, agent_id)
        except SubagentModeConflictError as error:
            return ToolResult.error(str(error))

    def run(
        self,
        prompt: str,
        description: str,
        signal,
        cwd=None,
        origin_parent=None,
        *,
        execution_context=None,
        agent_id: str | None = None,
        parent_tool_call_id: str | None = None,
        job_id: str | None = None,
        handle: SubagentHandle | None = None,
        resumed: bool = False,
        read_only: bool | None = None,
        user_instructions=_UNSET,
    ) -> ToolResult:
        """Run a new or reused child with the caller's authority and inherited limits."""
        api = self.api
        origin_parent = origin_parent or api.current_runtime().origin
        owner = origin_parent.root
        parent = origin_parent.runtime
        if user_instructions is _UNSET:
            user_instructions = _originating_user_instructions(owner.entries())
        registry = api.subagent_store_for(owner)
        if handle is None:
            acquired = self._acquire(
                registry, agent_id, parent, description=description, cwd=cwd or parent.cwd,
                parent_tool_call_id=parent_tool_call_id, job_id=job_id, read_only=read_only,
            )
            if isinstance(acquired, ToolResult):
                return acquired
            handle, resumed = acquired
        name = handle.id
        rt = None
        pending = 0
        failure = cleanup_error = None
        final_status = "error"
        trace_start = len(handle.store.entries)
        try:
            total_limit = api.settings.get("subagents.maxTotalTurns")
            remaining = total_limit - handle.assistant_turns()
            registry.record_run(
                handle,
                description=description,
                parent_tool_call_id=parent_tool_call_id,
                job_id=job_id,
            )
            if remaining > 0:
                model = parent.model if parent.model.spec == handle.model else api.resolve(handle.model)
                messages, ids = handle.store.build_context()
                child_tools = None
                child_execution_context = execution_context
                child_system_extra = user_instructions
                if handle.read_only:
                    child_tools = [
                        tool for tool in api.tools_for("subagent")
                        if tool.read_only and tool.execution_scope != "process" and tool.name != "request_permissions"
                    ]
                    base_context = execution_context or parent.execution_context
                    provider = api.services.get("execution")
                    narrow = getattr(provider, "read_only_context", None)
                    child_execution_context = (
                        narrow(base_context) if callable(narrow) and base_context is not None else base_context
                    )
                    child_system_extra = (
                        "This sub-agent is restricted to read-only tools: file writes, edits, shell commands, "
                        "and mutating external tools are unavailable."
                    )
                    if user_instructions:
                        child_system_extra += "\n\n" + user_instructions
                rt = api.create_runtime(
                    name,
                    "subagent",
                    parent=parent,
                    cwd=cwd,
                    store=handle.store,
                    messages=messages,
                    ids=ids,
                    tools=child_tools,
                    system_extra=child_system_extra,
                    max_turns=min(int(api.settings.get("subagents.maxTurns", 20)), remaining),
                    model=model,
                    effort=api.settings.get("subagents.effort"),
                    signal=signal,
                    compaction=True,
                    origin_parent=origin_parent,
                    execution_context=child_execution_context,
                    parent_tool_call_id=parent_tool_call_id,
                    description=description,
                    job_id=job_id,
                )
                key = (owner, name)
                with self._lock:
                    self._running[key] = rt.agent
                try:
                    rt.agent.prompt(prompt)
                finally:
                    with self._lock:
                        self._running.pop(key)
                        pending = rt.agent.discard_steering(lambda m: getattr(m, "kind", None) == "agent_send")
        except Exception as error:
            failure = api.report_error(
                error, phase="subagent.run", store=owner, context={"agent": name, "role": "subagent"}
            )
        finally:
            if rt is not None:
                try:
                    api.release_runtime(rt)
                except Exception as error:
                    cleanup_error = api.report_error(
                        error,
                        phase="subagent.cleanup",
                        store=owner,
                        context={"agent": name, "role": "subagent"},
                    )

        # The child's exclusive trace retains this run's tool results even when
        # compaction removes the originating prompt and results from model context.
        new_messages = [
            message_from_dict(entry["message"])
            for entry in handle.store.entries[trace_start:] if entry["type"] == "message"
        ]
        last = next((m for m in reversed(new_messages) if isinstance(m, AssistantMessage)), None)
        details: dict = {
            "agent": name,
            "agent_id": name,
            "resumed": resumed,
            "read_only": handle.read_only,
            "description": description,
        }
        if job_id is not None:
            details["job_id"] = job_id
        if failure is not None:
            details["error"] = failure
        elif last is not None and last.error_details is not None:
            details["error"] = last.error_details
        elif cleanup_error is not None:
            details["error"] = cleanup_error
        if cleanup_error is not None:
            details["status"] = "cleanup_failed"
            if cleanup_error != details.get("error"):
                details["related_errors"] = [cleanup_error]

        delivered = sum(isinstance(m, UserMessage) and m.kind == "agent_send" for m in new_messages)
        receipt = ""
        if delivered or pending:
            receipt = f"\n[agent_send: {delivered} delivered to conversation, {pending} expired]"

        def failed(text: str) -> ToolResult:
            text += receipt + _failure_progress(new_messages, details)
            return ToolResult.error(f"{text}\n\n[agent_id: {name}]", details=details)

        try:
            if failure is not None or cleanup_error is not None:
                return failed(english("features.agent.failed", error=details["error"]["message"]))
            cancelled = (signal is not None and signal.is_set()) or (rt is not None and rt.agent.signal.is_set())
            stop_reason = last.stop_reason if last is not None else None
            if stop_reason == "aborted" or (cancelled and stop_reason not in ("error", "refusal")):
                final_status = "aborted"
                details.update(status="aborted", cancelled=True)
                return failed(english("features.agent.aborted"))
            if remaining <= 0 or (last is not None and last.stop_reason == "turn_limit"):
                details["status"] = "turn_limit"
                turns_left = max(0, total_limit - handle.assistant_turns())
                details["remaining_turns"] = turns_left
                if not turns_left:
                    return failed(english("features.agent.total_turn_limit", turns=total_limit))
                return failed(english("features.agent.turn_limit", turns=rt.agent.cfg.max_turns, remaining=turns_left))
            if last is None:
                details["error"] = api.report_error(
                    english("features.agent.no_answer"),
                    phase="subagent.result",
                    store=owner,
                    context={"agent": name, "role": "subagent"},
                )
                return failed(english("features.agent.no_answer"))
            if last.stop_reason in ("error", "refusal"):
                return failed(
                    english(
                        "features.agent.failed",
                        error=safe_text(last.error_message or last.text() or last.stop_reason),
                    )
                )
            if last.stop_reason != "stop":
                details["status"] = "incomplete"
                reason = safe_text(last.error_message or last.text() or last.stop_reason)[:500]
                return failed(english("features.agent.incomplete", reason=reason))
            answer = rt.agent.last_text
            if not answer.strip():
                details["status"] = "empty_answer"
                return failed(english("features.agent.no_answer"))
            turns = sum(isinstance(m, AssistantMessage) for m in new_messages)
            final_status = "done"
            tag = f"[agent_id: {name}]{receipt}"
            details["turns"] = turns
            if len(answer.encode("utf-8")) + 2 + len(tag) > MAX_BYTES:
                # Budget the answer independently so a long first line still has a useful preview.
                return ToolResult([TextContent(tag), TextContent(answer)], details=details)
            return ToolResult.text(f"{answer}\n\n{tag}", details=details)
        finally:
            registry.release(handle, status=final_status)



def setup(api: ExtensionAPI) -> None:
    subs = Subagents(api)
    api.services["subagents"] = subs

    def execute(args: dict, ctx: ToolContext) -> ToolResult:
        prompt, desc = args["prompt"], args.get("description") or args["prompt"][:60]
        raw_agent_id = args.get("agent_id")
        agent_id = raw_agent_id.strip() if isinstance(raw_agent_id, str) and raw_agent_id.strip() else None
        read_only = args.get("read_only")
        if read_only is not None and not isinstance(read_only, bool):
            return ToolResult.error("read_only must be a boolean.")
        jobs = api.services.get("jobs")
        background_enabled = bool(jobs is not None and jobs.background_enabled)
        allowed_keys = (
            {"description", "prompt", "agent_id", "read_only", "background"}
            if background_enabled
            else {"description", "prompt", "agent_id", "read_only"}
        )
        unknown = set(args) - allowed_keys
        if unknown:
            if unknown == {"background"} and not background_enabled:
                return ToolResult.error(english("features.agent.background_disabled"))
            return ToolResult.error(f"Unexpected agent argument(s): {', '.join(sorted(unknown))}")
        runtime = api.runtime_for_context(ctx)
        if runtime is None and ctx.origin is None and ctx.agent == "main":
            # Trusted direct main-tool integrations predate runtime-bound contexts.
            # Capture their origin now, before a background worker or UI switch.
            runtime = api.current_runtime()
        if runtime is None:
            return ToolResult.error("Subagent requires the originating runtime context.")
        origin_parent = runtime.origin
        origin_parent.root.capture()
        execution_context = runtime.execution_context
        user_instructions = _originating_user_instructions(origin_parent.root.entries())

        def run(signal, **options):
            return subs.run(
                prompt, desc, signal, ctx.cwd, origin_parent,
                execution_context=execution_context, parent_tool_call_id=ctx.call_id,
                user_instructions=user_instructions, **options,
            )

        if args.get("background"):
            if not background_enabled:
                return ToolResult.error(english("features.agent.background_disabled"))
            registry = api.subagent_store_for(origin_parent.root)
            acquired = subs._acquire(registry, agent_id, runtime, description=desc, cwd=ctx.cwd,
                                     parent_tool_call_id=ctx.call_id, read_only=read_only)
            if isinstance(acquired, ToolResult):
                return acquired
            handle, resumed = acquired

            def bind_job(job):
                job.child_agent_id = handle.id
                handle.job_id = job.id

            def run_background(signal):
                return run(signal, job_id=handle.job_id, handle=handle, resumed=resumed)

            try:
                job = jobs.start_callable(
                    f"{handle.id}: {desc}",
                    run_background,
                    store=origin_parent.root,
                    agent=ctx.agent,
                    tool_call_id=ctx.call_id,
                    cwd=ctx.cwd,
                    on_created=bind_job,
                )
            except BaseException:
                registry.release(handle, status="error")
                raise
            if ctx.signal.is_set():
                # Abort may have arrived just before the job was registered.
                # Latch it before this tool returns and the parent can start a new run.
                jobs.kill(job)
            return ToolResult.text(
                english("features.agent.background", id=job.id, agent_id=handle.id, description=desc),
                details={
                    "agent": handle.id,
                    "agent_id": handle.id,
                    "job_id": job.id,
                    "background": True,
                    "resumed": resumed,
                    "read_only": handle.read_only,
                    "description": desc,
                },
            )

        return run(ctx.signal, agent_id=agent_id, read_only=read_only)

    api.register_tool(AgentTool.builtin(
        "agent_send", subs.send,
        {"agent_id": {"type": "string"}, "message": {"type": "string", "minLength": 1}},
        required=["agent_id", "message"], additional_properties=False, execution_scope="delegate",
    ))

    def install_tools() -> None:
        jobs = api.services.get("jobs")
        background_enabled = bool(jobs is not None and jobs.background_enabled)
        properties = {
            "description": {"type": "string"},
            "prompt": {"type": "string", "minLength": 1},
            "agent_id": {"type": "string"},
            "read_only": {"type": "boolean"},
        }
        if background_enabled:
            properties["background"] = {"type": "boolean"}

        background = english("tools.agent.background") if background_enabled else ""
        tool = AgentTool.builtin(
            "agent", execute, properties,
            required=["description", "prompt"], additional_properties=False,
            description=english("tools.agent.description", background=background),
            side_effect="read",  # its own tool calls are permission-checked individually
            execution_scope="delegate",
        )
        api.replace_tools("tool:agent", [(tool, ("main",))])

    def list_agents(_args, ctx):
        runtime = api.runtime_for_context(ctx)
        if runtime is None or runtime.role != "main":
            return ToolResult.error("Listing sub-agents requires the originating main conversation.")
        items = api.subagent_store_for(runtime.origin.root).list()
        agents = [
            {"agent_id": item["id"], "description": item["description"],
             "status": item["status"], "job_id": item["job_id"], "read_only": item["read_only"]}
            for item in items
        ]
        return ToolResult.text(json.dumps(agents, ensure_ascii=False))

    api.register_tool(AgentTool.builtin(
        "agent_list", list_agents, {}, additional_properties=False, side_effect="read", execution_scope="broker",
    ), roles=("main",))

    def cmd_subagents(session, _args: str) -> None:
        items = session.subagent_store_for().list()
        if not items:
            session.ui.print(session.t("features.agent.list_empty"), "dim")
            return
        lines = []
        for item in items:
            status = session.t(f"ui.subagent.state.{item['status']}")
            desc = item["description"] or session.t("ui.subagent.no_description")
            lines.append(f"{item['id']}  [{status}]  {desc}")
        session.ui.print("\n".join(lines))

    api.register_command("subagents", cmd_subagents, "features.commands.subagents", concurrent=True)
    api.on("background_capability_changed", lambda _enabled: install_tools())
    subs.install_tools = install_tools
    install_tools()
