"""Inspect and stop background work owned by the originating conversation."""

from __future__ import annotations

import json
from dataclasses import replace

from ..agent.types import AgentTool, ToolContext, ToolResult
from ..diagnostics import error_summary
from ..execution import FileAccessDenied
from ..harness.extensions import ExtensionAPI
from ..harness.jobs import JobManager
from ..i18n import english
from ..tools.output import add_output_records, budget_with_record, display_output, read_output
from ..tools.output_text import MAX_BYTES, MAX_LINES, _encode, exceeds_budget


def _summary(job):
    return {"job_id": job.id, "status": job.status, "agent_id": job.child_agent_id, "exit_code": job.exit_code,
            "output_path": str(job.log) if job.log else None}


def _single_output(job, ended):
    details = {**_summary(job), "wait_ended": ended}
    status = details["status"]
    interrupted = ended in {"user_input", "cancelled"}
    notice = f" wait_ended={ended}" if interrupted else ""
    head = f"{job.id} [{status}]{notice} {job.kind}: {job.label_summary()} ({job.elapsed()})"
    if job.kind == "agent" and status == "running":
        returned, tool, event = job.child_activity
        summary = english("features.jobs.child_pending", count=returned)
        details.update(tool_results_returned=returned, output_bytes=None, truncated=False)
        if tool:
            summary += " " + english("features.jobs.last_tool", tool=tool,
                                     event=english("features.jobs.tool_" + event))
            details.update(last_tool=tool, last_tool_event=event)
        return ToolResult.text(head + "\n" + summary, details)
    if job.exit_code is not None:
        head += english("features.jobs.exit_code", code=job.exit_code)
    if job.boundary:
        details["boundary"] = job.boundary
        if hint := job.boundary.get("hint"):
            head += "\n" + hint["message"]
    if job.error_details:
        details.update(error=job.error_details, related_errors=job.related_errors)
        head += "\n" + error_summary(job.error_details)

    captured = None
    quiet = False
    keep = "head" if job.kind == "agent" else "tail"
    if job.kind != "agent" and job.log:
        with job.inspection_lock:
            captured = read_output(job.log, max_bytes=MAX_BYTES, execution_context=job.execution_context)
            previous, job.last_output_bytes = job.last_output_bytes, captured.total_bytes
        total = captured.total_bytes
        if status == "running":
            head += " " + english("features.jobs.completion_notification")
            if previous is not None:
                delta = captured.total_bytes - previous
                details["new_output_bytes"] = delta
                head += " " + english("features.jobs.output_change", count=delta)
                quiet = delta == 0 and not interrupted
        if quiet or not captured.truncated:
            head += "\n" + english("features.jobs.captured", count=total, output_path=str(job.log))
    elif job.log:
        # Validate the existing receipt in its originating store without loading the child result again.
        store = job.execution_context.outputs if job.execution_context is not None else job.log.store
        _, total, _ = store.read(job.log, limit=0)
    else:
        total = len(job.result) if job.result.isascii() else len(_encode(job.result))

    head, head_record = budget_with_record(head, job.cwd, job.id, keep="head", max_bytes=MAX_BYTES // 2,
                                            max_lines=MAX_LINES // 2, execution_context=job.execution_context)
    if head_record:
        add_output_records(details, [head_record])
    details.update(output_bytes=total, truncated=head_record is not None)
    if quiet:
        details["truncated"] |= captured.truncated
        return ToolResult.text(head, details, keep=keep)

    reserve = len(_encode(head)) + 1
    lines = len((head + "\n").splitlines())
    if captured is None:
        body, record = budget_with_record(job.result or english("tools.output.empty"), job.cwd, job.id, keep=keep,
                                          max_bytes=MAX_BYTES - reserve, max_lines=MAX_LINES - lines,
                                          execution_context=job.execution_context, record=job.log)
        if record:
            add_output_records(details, [record])
            details["truncated"] = True
        elif job.log:
            notice = english("features.jobs.captured", count=total, output_path=str(job.log))
            if not exceeds_budget(notice + "\n" + body, MAX_BYTES - reserve, MAX_LINES - lines):
                body = notice + "\n" + body
    else:
        body = captured.text or english("tools.output.empty")
        if captured.truncated or exceeds_budget(body, MAX_BYTES - reserve, MAX_LINES - lines):
            body = display_output(replace(captured, truncated=True), max_bytes=MAX_BYTES,
                                  reserved_bytes=reserve, reserved_lines=lines)
            details["truncated"] = True
    return ToolResult.text(head + "\n" + body, details, keep=keep)


def setup(api: ExtensionAPI) -> None:
    jobs: JobManager = api.services["jobs"]

    def find(job_id, ctx):
        runtime = api.runtime_for_context(ctx)
        if runtime is None or runtime.role != "main":
            return ToolResult.error("Background operations require their originating task context.")
        job = jobs.get(job_id)
        if job is None:
            return ToolResult.error(f"No job {job_id}. Use job_list to see available jobs.")
        if job.accounting_store is not ctx.origin.root:
            return ToolResult.error("This background job belongs to another task.")
        return job

    def output(args, ctx):
        grouped = isinstance(args["id"], list)
        selected = []
        for job_id in dict.fromkeys(args["id"] if grouped else [args["id"]]):
            job = find(job_id, ctx)
            if isinstance(job, ToolResult):
                return job
            selected.append(job)
        ended = jobs.wait(selected, signal=ctx.signal, pending_input=ctx.origin.runtime.agent.has_pending_user_input,
                          timeout=args.get("wait", 0))
        if grouped:
            notice = {"completed": [], "pending": [], "wait_ended": ended}
            for job in selected:
                bucket = "completed" if job.done.is_set() else "pending"
                notice[bucket].append({k: v for k, v in _summary(job).items() if v is not None})
            result = ToolResult.text(json.dumps(notice, ensure_ascii=False), notice)
        else:
            try:
                result = _single_output(selected[0], ended)
            except FileAccessDenied as error:
                result = ToolResult.error(str(error), {"job_id": job.id, "wait_ended": ended, "status": "resource_denied",
                    "boundary": {**job.execution_context.describe(), "kind": "resource_denied", "dimension": error.dimension,
                                 "target": error.target, "payload_started": False, "side_effects": "none"}})
        if ended == "cancelled":
            result.details["cancelled"] = True
            result.is_error = True
        return result

    def list_jobs(_args, ctx):
        runtime = api.runtime_for_context(ctx)
        if runtime is None or runtime.role != "main":
            return ToolResult.error("Listing jobs requires the originating main conversation.")
        rows = [{**_summary(j), "kind": j.kind, "label": j.label[:200], "elapsed": j.elapsed()}
                for j in jobs.snapshot() if j.accounting_store is ctx.origin.root]
        return ToolResult.text(json.dumps(rows, ensure_ascii=False))

    api.register_tool(AgentTool.builtin("job_list", list_jobs, {}, additional_properties=False,
                                        side_effect="read", execution_scope="broker"), roles=("main",))

    def kill(args: dict, ctx: ToolContext) -> ToolResult:
        job = find(args["id"], ctx)
        if isinstance(job, ToolResult):
            return job
        agent_id = job.child_agent_id
        name = f"{job.id} (agent_id={agent_id})" if agent_id else job.id
        details = {"job_id": job.id, "agent_id": agent_id, "status": job.status, "resumable": False}
        try:
            jobs.kill(job)
        except Exception as exc:
            error = api.report_error(exc, phase="background.cancel", store=job.accounting_store)
            return ToolResult.error(f"Stop request failed for {name}. " + error_summary(error), {**details, "error": error})
        status = details["status"] = job.status
        if status == "running":
            text = english("features.jobs.stopping", id=name)
            if agent_id:
                text += " Resume its history with agent after this run releases the child."
            return ToolResult.text(text, details)
        text = english("features.jobs.terminal", id=name, state=status)
        if agent_id is None:
            return ToolResult.text(text, details)
        child = api.subagent_store_for(job.accounting_store).summary(agent_id)
        if child is None or (child["active"] and child["job_id"] == job.id):
            return ToolResult.error(f"{text} The child history is unavailable.", details)
        details["resumable"] = not child["active"]
        text += (" Another run is using this child's history." if child["active"]
                 else f" Resume its history with agent using agent_id={agent_id}.")
        if status == "failed" and job.error_details:
            cause = next((e for e in job.related_errors if e["phase"] == "subagent.cleanup"), job.error_details)
            return ToolResult.error(text + "\n" + error_summary(cause), {**details, "error": cause})
        return ToolResult.text(text, details, is_error=status == "failed")

    api.register_tool(AgentTool.builtin(
        "job_output", output, {
            "id": {"anyOf": [{"type": "string", "minLength": 1},
                             {"type": "array", "items": {"type": "string", "minLength": 1},
                              "minItems": 1, "maxItems": 64}]},
            "wait": {"type": "number", "minimum": 0},
        },
        required=["id"], additional_properties=False, side_effect="read", execution_scope="broker",
    ), roles=("main",))
    api.register_tool(AgentTool.builtin(
        "job_kill", kill, {"id": {"type": "string", "minLength": 1}},
        required=["id"], additional_properties=False, side_effect="write", execution_scope="broker",
    ), roles=("main",))

    def cmd(session, args):
        rows = [f"  {j.id} [{api.t('features.jobs.state.' + j.status)}] {api.t('features.jobs.kind.' + j.kind)}: "
                f"{j.label_summary(70)} ({j.elapsed()})" for j in jobs.snapshot()]
        api.ui.print("\n".join(rows) or api.t("features.jobs.empty"))

    api.register_command("jobs", cmd, "list background jobs", concurrent=True, description_key="features.commands.jobs")
    jobs.set_background_enabled(True)
