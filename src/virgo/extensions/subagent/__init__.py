"""Delegate tasks to children with reusable traces and inherited execution limits."""

from __future__ import annotations

import json
from collections import deque
from html import escape

from ...agent.types import AgentTool, ToolContext, ToolResult
from ...ai.types import TextContent, message_from_dict
from ...diagnostics import safe_text
from ...harness.extensions import ExtensionAPI
from ...harness.subagents import SubagentBusyError, SubagentLookupError, SubagentModeConflictError
from ...i18n import english
from ...tools.output_text import exceeds_budget


def _user_message_text(entry):
    message = entry.get("message")
    if entry.get("type") != "message" or not isinstance(message, dict):
        return ""
    if message.get("role") != "user" or message.get("kind") is not None:
        return ""
    content = message.get("content", "")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(block["text"] for block in content if isinstance(block, dict)
                     and block.get("type") == "text" and isinstance(block.get("text"), str)).strip()


def _originating_user_instructions(entries) -> str | None:
    messages = [text for entry in entries if (text := _user_message_text(entry))]
    if not messages:
        return None
    selected = [messages[0], *messages[-7:]] if len(messages) > 8 else messages
    intro = ("<originating_user_instructions>\n"
             "Apply these user constraints in chronological order to your delegated task. "
             "Newer instructions supersede older ones.")
    if len(messages) > len(selected):
        intro += f"\n({len(messages) - len(selected)} earlier user message(s) omitted for length.)"
    end = "</originating_user_instructions>"
    limit = (8000 - len(intro) - len(end) - 1) // len(selected) - 2
    marker = "\n[... middle omitted ...]\n"
    half = (limit - len(marker)) // 2
    excerpts = []
    for message in selected:
        if len(message) > limit:
            message = message[:half] + marker + message[-half:]
        excerpt = escape(message, quote=False)
        excerpts.append(excerpt if len(excerpt) <= limit else excerpt[:half] + marker + excerpt[-half:])
    return "\n".join([intro, *excerpts, end])


def _failure_progress(messages, details):
    """Project recent child work and diagnostic IDs into a bounded handoff for the parent."""
    results = deque(maxlen=8)
    total = completed = 0
    for message in messages:
        if message["role"] != "toolResult":
            continue
        data = message.get("details")
        if details.get("cancelled") and isinstance(data, dict) and (data.get("execution") or {}).get("started") is False:
            continue
        total += 1
        if not message.get("is_error"):
            completed += 1
        results.append(message)
    if not results:
        return ""

    recent = []
    related = list(details.get("related_errors", []))
    seen = {record.get("error_id") for record in [*related, details.get("error")] if isinstance(record, dict)}
    reasons = 0
    for result in reversed(results):
        message = message_from_dict(result)
        data = message.details if isinstance(message.details, dict) else {}
        item = {"tool": message.tool_name, "call_id": message.tool_call_id,
                "outcome": "returned_error" if message.is_error else "returned_success"}
        if message.is_error:
            if reasons < 3 and message.text().strip():
                reason = " ".join(safe_text(message.text()).split()).encode()
                item["reason"] = reason.decode() if len(reason) <= 320 else "…" + reason[-317:].decode(errors="ignore")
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
    details["child_progress"] = {"completed_calls": completed,
                                 "recent_tools": recent, "side_effects": "unknown"}
    lines = []
    for item in recent:
        lines.append(
            f"- {item['tool']} ({item['call_id']}): {item['outcome']}"
            + (f" — {item['path']}" if item.get("path") else "")
            + (f" — {item['reason']}" if item.get("reason") else "")
        )
    return english("features.agent.progress", count=total) + "\n".join(lines)


class Subagents:
    def __init__(self, api: ExtensionAPI):
        self.api = api

    def run(self, prompt, description, signal, cwd=None, origin_parent=None, *,
            agent_id=None, read_only=None, parent_tool_call_id=None, background=False):
        api = self.api
        origin = origin_parent or api.current_runtime().origin
        parent, owner = origin.runtime, origin.root
        if parent.role != "main":
            return ToolResult.error("Only the parent conversation can start or resume a child.")
        jobs = api.services["jobs"]
        if background and not jobs.background_enabled:
            return ToolResult.error(english("features.agent.background_disabled"))
        instructions = _originating_user_instructions(owner.entries())
        execution = parent.execution_context
        registry = api.subagent_store_for(owner)
        model = parent.model
        configured = api.settings.get("subagents.model")
        if agent_id is None and configured is not None:
            try:
                model = api.resolve(configured)
            except ValueError as error:
                return ToolResult.error(f"Cannot resolve subagents.model {configured!r}: {error}")
        try:
            handle, resumed = registry.acquire(agent_id, model=model.spec, description=description, cwd=cwd or parent.cwd,
                                              parent_tool_call_id=parent_tool_call_id, read_only=read_only)
        except SubagentBusyError as error:
            hint = f" [job_id: {error.job_id}]" if error.job_id else ""
            return ToolResult.error(english("features.agent.busy", id=agent_id) + hint)
        except SubagentLookupError:
            return ToolResult.error(english("features.agent.unknown_id", id=agent_id))
        except SubagentModeConflictError as error:
            return ToolResult.error(str(error))

        details = {"agent_id": handle.id, "resumed": resumed, "read_only": handle.read_only, "description": description}

        def run_child(cancel):
            status = "error"
            try:
                result = self._run_child(handle, prompt, cancel, parent, cwd, execution, instructions, details.copy())
                if not result.is_error:
                    status = "done"
                elif result.details.get("cancelled"):
                    status = "aborted"
                return result
            finally:
                registry.release(handle, status=status)

        if not background:
            result = run_child(signal)
            if not result.is_error:
                footer = TextContent(f"[agent_id: {handle.id}]")
                answer = result.as_text()
                # The harness combines individually fitting blocks if their sum spills.
                # Keep the ID in the visible prefix in that one case.
                if not exceeds_budget(answer) and exceeds_budget(answer + "\n" + footer.text):
                    result.content.insert(0, footer)
                else:
                    result.content.append(footer)
            return result

        def bind(job):
            job.child_agent_id = handle.id
            handle.job_id = job.id

        try:
            job = jobs.start_callable(f"{handle.id}: {description}", run_child, store=owner, agent=parent.name,
                                      tool_call_id=parent_tool_call_id, cwd=cwd, on_created=bind)
        except BaseException:
            registry.release(handle, status="error")
            raise
        if signal is not None and signal.is_set():
            jobs.kill(job)
        receipt = {**details, "job_id": job.id, "status": job.status}
        return ToolResult.text(json.dumps(receipt, ensure_ascii=False), receipt)

    def _run_child(self, handle, prompt, signal, parent, cwd, execution, instructions, details):
        api, owner = self.api, parent.origin.root
        name = handle.id
        rt = None
        failure = cleanup_error = None
        trace_start = len(handle.store.entries)
        previous_turns = handle.turns
        last = None

        def count_turn(event):
            nonlocal last
            if event.type == "message_end" and getattr(event.message, "role", None) == "assistant":
                handle.turns += 1
                last = event.message

        try:
            api.subagent_store_for(owner).record_run(handle, description=handle.description,
                                                     parent_tool_call_id=handle.parent_tool_call_id, job_id=handle.job_id)
            model = parent.model if parent.model.spec == handle.model else api.resolve(handle.model)
            messages, ids = handle.store.build_context()
            child_tools = None
            if handle.read_only:
                child_tools = [t for t in api.tools_for("subagent")
                               if t.read_only and t.execution_scope != "process" and t.name != "request_permissions"]
                execution = api.services["execution"].read_only_context(execution)
                instructions = "This sub-agent is restricted to read-only tools." + ("\n\n" + instructions if instructions else "")
            rt = api.create_runtime(
                name, "subagent", parent=parent, cwd=cwd or parent.cwd, store=handle.store, messages=messages, ids=ids,
                tools=child_tools, system_extra=instructions, model=model, effort=api.settings.get("subagents.effort"),
                signal=signal, compaction=True, origin_parent=parent.origin, execution_context=execution,
                parent_tool_call_id=handle.parent_tool_call_id, description=handle.description, job_id=handle.job_id,
            )
            rt.agent.subscribe(count_turn)
            rt.agent.prompt(prompt)
        except Exception as error:
            failure = api.report_error(
                error, phase="subagent.run", store=owner, context={"agent": name, "role": "subagent"}
            )
        finally:
            if rt is not None:
                try:
                    api.release_runtime(rt)
                except Exception as error:
                    cleanup_error = api.report_error(error, phase="subagent.cleanup", store=owner,
                                                     context={"agent": name, "role": "subagent"})
        if handle.job_id is not None:
            details["job_id"] = handle.job_id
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

        def failed(text: str) -> ToolResult:
            messages = (entry["message"] for entry in handle.store.entries[trace_start:] if entry["type"] == "message")
            text += _failure_progress(messages, details)
            return ToolResult.error(f"{text}\n\n[agent_id: {name}]", details=details)

        if failure or cleanup_error:
            return failed(english("features.agent.failed", error=details["error"]["message"]))
        cancelled = (signal is not None and signal.is_set()) or rt.agent.signal.is_set()
        stop = last.stop_reason if last else None
        if stop == "aborted" or (cancelled and stop not in ("error", "refusal")):
            details.update(status="aborted", cancelled=True)
            return failed(english("features.agent.aborted"))
        if last is None:
            text = english("features.agent.no_answer")
            details["error"] = api.report_error(text, phase="subagent.result", store=owner,
                                                context={"agent": name, "role": "subagent"})
            return failed(text)
        if stop in ("error", "refusal"):
            return failed(english("features.agent.failed", error=safe_text(last.error_message or last.text() or stop)))
        if stop != "stop":
            details["status"] = "incomplete"
            return failed(english("features.agent.incomplete", reason=safe_text(last.error_message or last.text() or stop)[:500]))
        answer = rt.agent.last_text
        if not answer.strip():
            details["status"] = "empty_answer"
            return failed(english("features.agent.no_answer"))
        details["turns"] = handle.turns - previous_turns
        return ToolResult.text(answer, details)


def setup(api: ExtensionAPI) -> None:
    subs = Subagents(api)
    api.services["subagents"] = subs

    def execute(args: dict, ctx: ToolContext) -> ToolResult:
        runtime = api.runtime_for_context(ctx)
        if runtime is None and ctx.origin is None and ctx.agent == "main":
            runtime = api.current_runtime()
        if runtime is None:
            return ToolResult.error("Subagent requires the originating runtime context.")
        return subs.run(args["prompt"], args.get("description") or args["prompt"].strip()[:60],
                        ctx.signal, ctx.cwd, runtime.origin, agent_id=args.get("agent_id", "").strip() or None,
                        read_only=args.get("read_only"), parent_tool_call_id=ctx.call_id, background=args.get("background", False))

    def install_tools(background_enabled) -> None:
        properties = {
            "description": {"type": "string", "pattern": r"\S"},
            "prompt": {"type": "string", "pattern": r"\S"},
            "agent_id": {"type": "string", "pattern": r"\S"},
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
    api.on("background_capability_changed", install_tools)
    install_tools(api.services["jobs"].background_enabled)
