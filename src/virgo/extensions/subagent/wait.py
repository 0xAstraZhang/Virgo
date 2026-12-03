"""Wait for owned child executions without scheduling the parent model."""
from __future__ import annotations

import json

from ...agent.types import AgentTool, ToolResult
from ...harness.diagnostic_view import failed_job_capsules
from ...tools.output import MAX_BYTES, add_output_records, save_output


def _wire_json(value):
    text = json.dumps(value, ensure_ascii=False)
    return text.replace("\x85", r"\u0085").replace("\u2028", r"\u2028").replace("\u2029", r"\u2029")


def _answer_prefix(text, budget):
    # Measure the escaped JSON string while keeping the cursor in original UTF-8 bytes.
    low, high = 0, min(len(text), budget)
    if len(_wire_json(text[:high]).encode()) - 2 <= budget:
        return text[:high]
    while low < high:
        mid = (low + high + 1) // 2
        if len(_wire_json(text[:mid]).encode()) - 2 <= budget:
            low = mid
        else:
            high = mid - 1
    return text[:low]


def answer_receipt(receipt, answers):
    """Fit child answers into one JSON receipt, reserving continuation fields before allocating previews."""
    for item, job in answers:
        item.update(result="", total_chars=len(job.result))
    size = len(_wire_json(receipt).encode())
    for _, job in answers:
        size += len(_wire_json(job.result[:MAX_BYTES + 1]).encode()) - 2
        if size > MAX_BYTES:
            break
    if size <= MAX_BYTES:
        for item, job in answers:
            item["result"] = job.result
        return _wire_json(receipt)
    for item, job in answers:
        item["truncated"] = True
        with job.inspection_lock:
            if job.log is None:
                try:
                    job.log = save_output(job.result, job.cwd, job.id, execution_context=job.execution_context)
                except OSError:
                    item["recovery"] = "Use job_output with this individual job_id."
                    continue
            item.update(output_id=str(job.log), next_byte_offset=4 * len(job.result))
    available = max(0, MAX_BYTES - len(_wire_json(receipt).encode()))
    for i, (item, job) in enumerate(sorted(answers, key=lambda pair: len(pair[1].result))):
        answer = job.result
        shown = _answer_prefix(answer, available // (len(answers) - i))
        item["result"] = shown
        available -= len(_wire_json(shown).encode()) - 2
        if len(shown) == len(answer):
            for key in ("truncated", "next_byte_offset", "output_id"):
                item.pop(key, None)
        elif "output_id" in item:
            item["next_byte_offset"] = len(shown.encode())
    return _wire_json(receipt)


def wait_for_children(api, runtime, selected, ctx, *, all_jobs: bool, foreground: bool = False, timeout=None):
    messages = api.services["agent_messages"]
    return api.services["jobs"].wait_for_jobs(
        selected, all_jobs=all_jobs, signal=ctx.signal,
        pending_input=runtime.agent.has_pending_user_input,
        questions=lambda ids: messages.questions(runtime.origin.root, ids, announced_only=True),
        batch=ctx.batch, foreground=foreground, timeout=timeout, claim=True,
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

        ended, questions = wait_for_children(api, runtime, selected, ctx, all_jobs=mode == "all",
                                            timeout=args.get("timeout", 600))
        if mode == "all" and "timeout" not in args and ended != "cancelled":
            for job in selected:
                job.required_for_completion = True
        states, answers = [], []
        for job in selected:
            item = {"job_id": job.id, "agent_id": job.child_agent_id, "status": job.status}
            if job.status != "running":
                if capsules := failed_job_capsules(job, item, query_tool=runtime.diagnostic_query_tool_name(),
                                                   budget=min(2048, MAX_BYTES // (4 * len(selected)))):
                    item["diagnostics"] = capsules
                answers.append((item, job))
            states.append(item)
        receipt = {"wait_ended": ended, "jobs": states}
        if questions:
            receipt["questions"] = questions
        if ended == "cancelled":
            receipt["cancelled"] = True
        text = answer_receipt(receipt, answers)
        records = [job.log for item, job in answers if "output_id" in item]
        return ToolResult.text(text, add_output_records(receipt, records), is_error=ended == "cancelled")

    api.register_tool(AgentTool.builtin(
        "agent_wait", wait, {
            "job_ids": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1, "maxItems": 64},
            "timeout": {"type": "number", "minimum": 0, "maximum": 600},
            "mode": {"type": "string", "enum": ["any", "all"]},
        }, required=["job_ids"], additional_properties=False, side_effect="read", execution_scope="broker",
    ))
