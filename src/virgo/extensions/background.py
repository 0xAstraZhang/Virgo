"""Background capability: model-facing job tools and listing on top of Core supervision.

``bash{background:true}`` and ``agent{background:true}`` start a job and return its id at once.
Core owns the job lifecycle, owner accounting, notifications, cancellation and
cleanup; this extension only wraps that manager with tools and a command.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace

from ..agent.types import AgentTool, ToolContext, ToolResult
from ..ai.types import TextContent
from ..diagnostics import error_summary
from ..execution import FileAccessDenied, HostContext, SandboxContext
from ..harness.diagnostic_view import MAX_DIAGNOSTIC_BYTES, failed_job_capsules
from ..harness.extensions import ExtensionAPI
from ..harness.jobs import JOB_OUTPUT_PREVIEW_BYTES, Job, JobManager
from ..i18n import english
from ..tools.output import bound, display_output, read_output
from ..tools.output_text import MAX_LINES, exceeds_budget


def _permits_input(job: Job, current: HostContext | SandboxContext) -> bool:
    launched = job.execution_context
    if not isinstance(current, (HostContext, SandboxContext)) or type(current) is not type(launched):
        return False
    # These session-owned capabilities are excluded from dataclass equality.
    if current.executor is not launched.executor or current.outputs is not launched.outputs:
        return False
    if isinstance(current, SandboxContext) and job.boundary and job.boundary.get("backend") != current.executor.backend:
        return False
    if current == launched:
        return True
    if not isinstance(current, SandboxContext):
        return False

    before, after = launched.policy, current.policy
    # Only the effective grants may differ. Keep mode, snapshot, workspace and private paths bound to launch.
    if replace(current, resources=replace(current.resources, policy=before)) != launched:
        return False
    if before.unrestricted != after.unrestricted or (before.network_allowed and not after.network_allowed):
        return False
    old_rules, new_rules = set(before.filesystem), set(after.filesystem)
    # Granting a write can also lift a confirmable write denial.
    return (all(rule.effect == "allow" for rule in new_rules - old_rules)
            and all(rule.effect == "deny" and rule.access == "write" for rule in old_rules - new_rules))


def setup(api: ExtensionAPI) -> None:
    jobs: JobManager = api.services["jobs"]

    def find(args: dict, ctx: ToolContext) -> Job | ToolResult:
        runtime = api.runtime_for_context(ctx)
        if runtime is None:
            return ToolResult.error("Background operations require their originating task context")
        job = jobs.get(args["id"])
        if job is not None and job.accounting_store is not ctx.origin.root:
            return ToolResult.error("This background job belongs to another task")
        return (
            job
            if job
            else ToolResult.error(
                english(
                    "features.jobs.missing",
                    id=args["id"],
                    known=", ".join(j.id for j in jobs.snapshot() if j.accounting_store is ctx.origin.root)
                    or english("features.jobs.none"),
                )
            )
        )

    def observe(selected, seconds, ctx, *, observed_output_bytes=None):
        runtime = api.runtime_for_context(ctx)
        messages = api.services.get("agent_messages")
        return jobs.wait_for_jobs(
            selected, all_jobs=False, signal=ctx.signal, pending_input=runtime.agent.has_pending_user_input,
            questions=lambda ids: messages.questions(runtime.origin.root, ids, announced_only=True) if messages else [],
            batch=ctx.batch, timeout=seconds, observed_output_bytes=observed_output_bytes,
        )

    def output(args: dict, ctx: ToolContext) -> ToolResult:
        grouped = isinstance(args["id"], list)
        ids = args["id"] if grouped else [args["id"]]
        selected = []
        for job_id in dict.fromkeys(ids):
            job = find({"id": job_id}, ctx)
            if isinstance(job, ToolResult):
                return job
            selected.append(job)
        wait = min(float(args.get("wait") or 0), 600)
        ended, questions = observe(selected, wait, ctx)
        interrupted = ended in ("user_input", "needs_reply", "cancelled")
        if not grouped and not interrupted:
            result = single_output(selected[0], ctx)
            result.details["wait_ended"] = ended
            return result
        completed, pending = [], []
        for job in selected:
            destination = completed if job.done.is_set() else pending
            item = {"job_id": job.id, "status": job.status}
            if job.exit_code is not None:
                item["exit_code"] = job.exit_code
            if job.log:
                item["output_id"] = str(job.log)
            destination.append(item)
        notice = {"completed": completed, "pending": pending, "wait_ended": ended}
        if questions:
            notice["questions"] = questions
        if ended == "cancelled":
            notice["cancelled"] = True
        summary = json.dumps(notice, ensure_ascii=False)
        if grouped:
            return ToolResult.text(summary, notice, is_error=ended == "cancelled")
        result = single_output(selected[0], ctx, wait_notice=summary)
        result.content.append(TextContent(summary))
        result.details.update(notice)
        result.is_error = result.is_error or ended == "cancelled"
        return result

    def single_output(job, ctx, *, wait_notice=""):
        runtime = api.runtime_for_context(ctx)
        status = job.status
        label = job.label if len(job.label) <= 300 else job.label[:300] + "…"
        head = f"{job.id} [{english('features.jobs.state.' + status)}] {english('features.jobs.kind.' + job.kind)}: {label} ({job.elapsed()})"
        details = {"job_id": job.id, "status": status, "exit_code": job.exit_code}
        if job.kind == "agent" and status == "running":
            activity = job.child_activity
            summary = english("features.jobs.child_pending", count=activity.returned)
            details.update(tool_results_returned=activity.returned, output_id=None, output_bytes=None, truncated=False)
            if activity.tool:
                summary += " " + english("features.jobs.last_tool", tool=activity.tool,
                                       event=english("features.jobs.tool_" + activity.event))
                details.update(last_tool=activity.tool, last_tool_event=activity.event)
            return ToolResult.text(head + "\n" + summary, details)
        if job.exit_code is not None:
            head += english("features.jobs.exit_code", code=job.exit_code)
        if job.boundary is not None:
            details["boundary"] = job.boundary
        if job.error_details is not None:
            details.update(error=job.error_details, related_errors=job.related_errors)
            head += "\n" + error_summary(job.error_details)
        query_tool = runtime.diagnostic_query_tool_name() if runtime is not None else None
        capsules = failed_job_capsules(
            job, details, query_tool=query_tool, budget=MAX_DIAGNOSTIC_BYTES * 2,
        )
        capsule_text = "\n".join(capsules)
        captured = None
        if job.log is not None:
            try:
                with job.inspection_lock:
                    captured = read_output(job.log, max_bytes=JOB_OUTPUT_PREVIEW_BYTES, execution_context=job.execution_context)
                    previous_bytes = job.last_output_bytes
                    job.last_output_bytes = captured.total_bytes
            except FileAccessDenied as error:
                return ToolResult.error(str(error), details={**details, "status": "resource_denied", "boundary": {
                    **job.execution_context.describe(), "kind": "resource_denied", "dimension": error.dimension,
                    "target": error.target, "payload_started": False, "side_effects": "none",
                }})
            if status == "running" and job.kind != "agent":
                head += " " + english("features.jobs.completion_notification")
                if previous_bytes is not None and captured.total_bytes >= previous_bytes:
                    added = captured.total_bytes - previous_bytes
                    details["new_output_bytes"] = added
                    head += " " + english("features.jobs.output_change", count=added)
                    if added == 0 and not wait_notice:
                        return ToolResult.text(
                            head + "\n" + english("features.jobs.captured", count=captured.total_bytes, output_id=str(job.log)),
                            {**details, "output_id": str(job.log), "output_bytes": captured.total_bytes,
                             "truncated": captured.truncated},
                        )
            if not captured.truncated:
                head += "\n" + english("features.jobs.captured", count=captured.total_bytes, output_id=str(job.log))
        full_head = f"{head}\n{capsule_text}" if capsule_text else head
        heading = full_head.encode("utf-8")
        # A long diagnostic can use any space left after the output ID and tail are rendered.
        notice_bytes = len(wait_notice.encode("utf-8")) + 1 if wait_notice else 0
        preview_bytes = max(0, JOB_OUTPUT_PREVIEW_BYTES - notice_bytes)
        reserved_bytes = min(len(heading) + 1, preview_bytes // 2)
        body_bytes = preview_bytes - reserved_bytes
        reserved_lines = len((full_head + "\n").splitlines()) + len(wait_notice.splitlines())
        body_lines = MAX_LINES - reserved_lines
        if captured is None:
            captured = bound(
                job.result, ctx.cwd, job.id, keep="tail", max_bytes=body_bytes, max_lines=body_lines,
                execution_context=api.services["execution"].for_context(ctx),
            )
        elif not captured.truncated and exceeds_budget(captured.text, body_bytes, body_lines):
            captured = replace(captured, truncated=True)
        if not captured.truncated:
            displayed = captured.text or english("features.jobs.no_output" if job.kind == "agent" else "tools.output.empty")
        else:
            displayed = display_output(
                captured, max_bytes=JOB_OUTPUT_PREVIEW_BYTES, reserved_bytes=reserved_bytes + notice_bytes,
                reserved_lines=reserved_lines,
            )
        heading_limit = preview_bytes - len(displayed.encode("utf-8")) - 1
        heading_cut = len(heading) > heading_limit
        if not heading_cut:
            head = full_head
        else:
            if capsule_text and len(capsule_text.encode("utf-8")) > heading_limit // 2:
                capsules = failed_job_capsules(
                    job, details, query_tool=query_tool, budget=heading_limit // 2,
                )
                capsule_text = "\n".join(capsules)
            capsule_bytes = len(capsule_text.encode("utf-8")) + 1 if capsule_text else 0
            base_limit = max(0, heading_limit - capsule_bytes)
            raw_base = head.encode("utf-8")
            if len(raw_base) > base_limit:
                ellipsis = "…".encode()
                head = (
                    raw_base[: max(0, base_limit - len(ellipsis))].decode("utf-8", errors="ignore")
                    + ("…" if base_limit >= len(ellipsis) else "")
                )
            if capsule_text:
                head = f"{head}\n{capsule_text}" if head else capsule_text
        return ToolResult.text(
            head + "\n" + displayed,
            {
                **details,
                "output_id": str(captured.path) if captured.path else None,
                "output_bytes": captured.total_bytes,
                "truncated": heading_cut or captured.truncated,
            },
        )

    def risk_input(args, event):
        chars = args.get("chars", "") if isinstance(args.get("chars"), str) else ""
        job_id = args.get("id")
        job = jobs.get(job_id) if isinstance(job_id, str) else None
        if job is not None and event.origin is not None and job.accounting_store is event.origin.root:
            return chars, job.label, job.cwd or event.cwd
        return chars, "", event.cwd

    def write_input(args, ctx):
        job = find(args, ctx)
        if isinstance(job, ToolResult):
            return job
        if ctx.origin.runtime is not ctx.origin.root_runtime or ctx.agent != job.agent:
            return ToolResult.error("Process input requires its originating runtime.")
        if not _permits_input(job, api.services["execution"].for_context(ctx)):
            return ToolResult.error("The process was launched with different permissions. Inspect it with job_output.")
        chars = args.get("chars")
        close_stdin = bool(args.get("close_stdin"))
        if not chars and not close_stdin:
            return ToolResult.error("Provide chars and/or close_stdin=true.")
        payload = (chars or "").encode("utf-8")
        seconds = args.get("yield_time", 0)
        with job.input_lock:
            if ctx.signal.is_set():
                return ToolResult.error("Input was cancelled before writing.", {"cancelled": True})
            if job.kind == "agent":
                return ToolResult.error("Child agent jobs have no stdin. Use agent_send to contact the child.")
            if job.exit_code is not None or job.status != "running":
                return ToolResult.error("The process has exited. Inspect its result with job_output.")
            if job.signal.is_set():
                return ToolResult.error("The process is stopping. Inspect its status with job_output.")
            if job.interactive_output is None:
                return ToolResult.error("This job was started without interactive=true, so it has no input pipe.")
            if job.input_fd is None:
                return ToolResult.error("Process stdin is already closed. Inspect its output with job_output.")
            observed_output_bytes = job.interactive_output.captured_bytes if seconds else None
            if payload:
                try:
                    written = os.write(job.input_fd, payload)
                except BlockingIOError:
                    return ToolResult.error("Process input is full; inspect the job output.")
                except BrokenPipeError:
                    return ToolResult.error("The process is no longer reading stdin. Inspect its status with job_output.")
                except OSError as error:
                    return ToolResult.error(f"Process input failed: {error}")
                if written != len(payload):
                    prefix = payload[:written].decode("utf-8", errors="ignore")
                    partial = written - len(prefix.encode("utf-8"))
                    details = {"written_bytes": written, "total_bytes": len(payload), "complete_chars": len(prefix),
                               "partial_character_bytes": partial}
                    return ToolResult.error(f"Process received {written} of {len(payload)} bytes "
                                            f"({len(prefix)} complete characters plus {partial} bytes of the next). "
                                            "Do not replay the input.", details)
            if close_stdin:
                fd = job.input_fd
                job.input_fd = None
                try:
                    os.close(fd)
                except OSError as error:
                    return ToolResult.error(f"Sent {len(payload)} bytes, but closing stdin failed: {error}")
        message = f"Sent {len(payload)} bytes" + (" and closed stdin." if close_stdin else ".")
        ended, questions = observe([job], seconds, ctx, observed_output_bytes=observed_output_bytes)
        return jobs.process_receipt(job, message, wait_ended=ended, questions=questions)

    api.register_tool(AgentTool.builtin(
        "job_input",
        write_input,
        {
            "id": {"type": "string", "minLength": 1},
            "chars": {"type": "string", "minLength": 1, "maxLength": 4096},
            "yield_time": {"type": "number", "minimum": 0, "maximum": 60},
            "close_stdin": {"type": "boolean"},
        },
        required=["id"],
        additional_properties=False,
        execution_scope="process",
        sequential=True, risk_input=risk_input,
    ))

    def list_jobs(_args: dict, ctx: ToolContext) -> ToolResult:
        runtime = api.runtime_for_context(ctx)
        if runtime is None or runtime.role != "main":
            return ToolResult.error("Background operations require their originating main conversation.")
        root = ctx.origin.root if ctx.origin is not None else runtime.origin.root
        rows = [
            {
                "job_id": j.id,
                "kind": j.kind,
                "interactive": j.input_fd is not None and not j.signal.is_set(),
                "agent_id": j.child_agent_id,
                "status": j.status,
                "label": j.label if len(j.label) <= 200 else j.label[:200] + "…",
                "elapsed": j.elapsed(),
                "exit_code": j.exit_code,
                "output_id": str(j.log) if j.log is not None else None,
            }
            for j in jobs.snapshot()
            if j.accounting_store is root
        ]
        return ToolResult.text(json.dumps(rows, ensure_ascii=False))

    api.register_tool(AgentTool.builtin(
        "job_list",
        list_jobs,
        {},
        additional_properties=False,
        side_effect="read",
        execution_scope="broker",
    ), roles=("main",))

    def kill(args: dict, ctx: ToolContext) -> ToolResult:
        job = find(args, ctx)
        if isinstance(job, ToolResult):
            return job
        agent_id = job.child_agent_id
        try:
            jobs.kill(job)
        except Exception as exc:
            error = api.report_error(exc, phase="background.cancel", store=job.accounting_store)
            name = f"{job.id} (agent_id={agent_id})" if agent_id else job.id
            return ToolResult.error(f"Stop request failed for {name}. " + error_summary(error),
                                    {"job_id": job.id, "agent_id": agent_id, "status": job.status,
                                     "resumable": False, "error": error})
        if agent_id is None:
            if job.status != "running":
                return ToolResult.text(english("features.jobs.terminal", id=job.id,
                                             state=english("features.jobs.state." + job.status)))
            return ToolResult.text(english("features.jobs.stopping", id=job.id))

        details = {"job_id": job.id, "agent_id": agent_id, "resumable": False}
        status = job.status
        details["status"] = status
        if status == "running":
            return ToolResult.text(
                f"Stop requested for {job.id} (agent_id={agent_id}). "
                "Resume its history with agent after this run finishes and releases the child.", details,
            )
        head = f"{job.id} ended ({status}, agent_id={agent_id})."
        child = api.subagent_store_for(job.accounting_store).summary(agent_id)
        if child is None:
            return ToolResult.error(f"{head} The child history is unavailable.", details)
        if child["active"] and child["job_id"] == job.id:
            return ToolResult.error(f"{head} Cleanup failed to release the child.", details)
        details["resumable"] = not child["active"]
        guidance = (
            "Another run is using this child's history." if child["active"]
            else f"Resume its history with agent using agent_id={agent_id}."
        )
        if status == "failed":
            errors = [e for e in (job.error_details, *job.related_errors) if e]
            cause = next((e for e in errors if e.get("phase") == "subagent.cleanup"), job.error_details)
            diagnostic = error_summary(cause) if cause else "See job_output for the failure."
            return ToolResult.error(f"{head} {diagnostic}\n{guidance}", {**details, "error": cause})
        return ToolResult.text(f"{head} {guidance}", details)

    api.register_tool(AgentTool.builtin(
        "job_output", output, {
            "id": {"anyOf": [{"type": "string", "minLength": 1},
                             {"type": "array", "items": {"type": "string", "minLength": 1},
                              "minItems": 1, "maxItems": 64}]},
            "wait": {"type": "number", "minimum": 0, "maximum": 600},
        },
        required=["id"], additional_properties=False, side_effect="read", execution_scope="broker",
    ), roles=("main",))
    api.register_tool(AgentTool.builtin(
        "job_kill", kill, {"id": {"type": "string", "minLength": 1}},
        required=["id"], additional_properties=False, side_effect="write", execution_scope="broker",
    ), roles=("main",))

    def cmd(session, args):
        if not jobs.jobs:
            api.ui.print(api.t("features.jobs.empty"))
            return
        api.ui.print(
            "\n".join(
                f"  {j.id} [{api.t('features.jobs.state.' + j.status)}] {api.t('features.jobs.kind.' + j.kind)}: {j.label[:70]} ({j.elapsed()})"
                for j in jobs.snapshot()
            )
        )

    api.register_command(
        "jobs", cmd, "list background jobs", concurrent=True, description_key="features.commands.jobs"
    )
    jobs.set_background_enabled(True)
