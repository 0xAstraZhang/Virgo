"""Wait for owned child executions without scheduling the parent model."""
from __future__ import annotations

import json

from ...agent.types import AgentTool, ToolResult


def wait_for_children(api, runtime, selected, ctx, *, all_jobs: bool, foreground: bool = False):
    messages = api.services["agent_messages"]
    return api.services["jobs"].wait_for_jobs(
        selected, all_jobs=all_jobs, signal=ctx.signal,
        pending_input=runtime.agent.has_pending_user_input,
        questions=lambda ids: messages.questions(runtime.origin.root, ids, announced_only=True),
        batch=ctx.batch, foreground=foreground,
    )


def register_wait(api):
    def wait(args, ctx):
        runtime = api.runtime_for_context(ctx)
        if runtime is None or runtime.role != "main":
            return ToolResult.error("agent_wait requires the originating parent conversation.")
        ids = args.get("job_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
            return ToolResult.error("Pass a nonempty job_ids array of run IDs from agent.")
        mode = args.get("mode", "all")
        if mode not in ("any", "all"):
            return ToolResult.error("Choose mode 'any' or 'all'.")
        jobs = api.services["jobs"]
        selected = []
        for job_id in dict.fromkeys(ids):
            job = jobs.get(job_id)
            if job is None or job.child_agent_id is None or job.accounting_store is not runtime.origin.root:
                return ToolResult.error(f"No child run with job_id {job_id!r} in this conversation. "
                                        "Check agent_list for its current job_id.")
            selected.append(job)

        ended, questions = wait_for_children(api, runtime, selected, ctx, all_jobs=mode == "all")
        states = []
        for job in selected:
            item = {"job_id": job.id, "agent_id": job.child_agent_id, "status": job.status}
            if job.status != "running":
                item["result"] = job.result[:1200]
                if len(job.result) > 1200:
                    item["truncated"] = True
                    if job.log is not None:
                        item["output_id"] = str(job.log)
            states.append(item)
        receipt = {"wait_ended": ended, "jobs": states}
        if questions:
            receipt["questions"] = questions
        return ToolResult.text(json.dumps(receipt, ensure_ascii=False), receipt)

    api.register_tool(AgentTool.builtin(
        "agent_wait", wait, {
            "job_ids": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1},
            "mode": {"type": "string", "enum": ["any", "all"]},
        }, required=["job_ids"], additional_properties=False, side_effect="read", execution_scope="broker",
    ))
