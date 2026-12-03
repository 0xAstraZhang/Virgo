"""The agent loop: stateless, no I/O.

while there are tool calls or pending messages:
    call the model, run its tool calls, pick up steering messages
when it would stop: deliver follow-ups, then ask stop hooks whether to continue
"""

from __future__ import annotations

import copy
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from graphlib import TopologicalSorter
from pathlib import Path
from queue import SimpleQueue

from ..ai.types import AssistantMessage, ImageContent, TextContent, ToolCall, ToolResultMessage, UserMessage
from ..ai.validate import INVALID_ARGUMENTS, validate
from ..diagnostics import capture_error, emergency_write, safe_text
from ..i18n import english
from .types import AgentConfig, AgentEvent, AgentStream, RequestTools, ToolCallEvent, ToolContext, ToolResult

Emit = Callable[[AgentEvent], None]
Queue = Callable[[], list]

MAX_LENGTH_CONTINUES = 2


def run_loop(
    messages: list,
    prompts: list,
    cfg: AgentConfig,
    emit: Emit,
    signal: threading.Event,
    steering: Queue = lambda: [],
    follow_ups: Queue = lambda: [],
    *,
    on_answer: Callable[[AssistantMessage, str], None] | None = None,
) -> None:
    """Append to `messages` in place, emitting events as it goes."""
    def push(m) -> None:
        emit(AgentEvent("message_start", cfg.name, message=m))
        messages.append(m)
        emit(AgentEvent("message_end", cfg.name, message=m))

    def stop_with_notice(reason: str, text: str) -> None:
        push(AssistantMessage(content=[TextContent(text)], stop_reason=reason))
        emit(AgentEvent("turn_end", cfg.name))

    emit(AgentEvent("agent_start", cfg.name))
    pending = list(prompts)
    turns = 0
    native_continues = 0
    length_continues = 0
    length_fragments: list[str] = []  # A model call may compact earlier fragments out of messages.
    length_prompt = None
    try:
        while True:
            if signal.is_set():
                # Preserve accepted prompts even if run-start persistence failed.
                for m in pending:
                    push(m)
                return
            emit(AgentEvent("turn_start", cfg.name))
            for m in pending:
                push(m)
            pending = []
            if cfg.max_turns is not None and turns >= cfg.max_turns:
                stop_with_notice("turn_limit", english("core.agent.turn_limit", turns=cfg.max_turns))
                return
            if signal.is_set() or (cfg.can_run is not None and not cfg.can_run()):
                return
            # Only put a recovery prompt in history once its turn can run.
            recovery_used = length_prompt
            length_prompt = None
            if recovery_used:
                push(UserMessage(english(recovery_used), kind="continue"))
                if signal.is_set() or (cfg.can_run is not None and not cfg.can_run()):
                    return
                length_continues += 1
            turns += 1
            msg, request_tools = _stream_assistant(messages, cfg, emit, signal)
            messages.append(msg)
            fragment = msg.text()
            if msg.stop_reason not in ("stop", "length") or msg.tool_calls():
                length_fragments.clear()
            answer_text = "".join((*length_fragments, fragment)) if length_fragments else fragment
            if on_answer is not None:
                on_answer(msg, answer_text)
            emit(AgentEvent("message_end", cfg.name, message=msg))
            if msg.stop_reason in ("error", "aborted", "refusal"):
                emit(AgentEvent("turn_end", cfg.name, message=msg))
                return
            calls = msg.tool_calls()
            results, terminate = ([], False)
            if calls:
                results, terminate = _execute(calls, msg, request_tools(), cfg, emit, signal)
            for r in results:
                push(r)
            emit(AgentEvent("turn_end", cfg.name, message=msg, tool_results=results))
            if terminate:
                return
            if msg.stop_reason == "pause_turn":
                native_continues += 1
                if native_continues > 3:
                    stop_with_notice("search_paused", english("core.agent.search_paused"))
                    return
            else:
                native_continues = 0
            if signal.is_set():
                return
            needs_response = bool(calls) or msg.stop_reason == "pause_turn"
            truncated = msg.stop_reason == "length" and not calls
            turn_available = cfg.max_turns is None or turns < cfg.max_turns
            if truncated and not turn_available:
                return
            # Leave queued input for the next run if this one cannot deliver it.
            pending = steering() if turn_available else []
            if not truncated or pending:
                length_continues = 0
                length_fragments.clear()
            elif length_continues < MAX_LENGTH_CONTINUES:
                fragment = msg.text()
                length_fragments.append(fragment)
                if fragment.strip():
                    length_prompt = "core.agent.length_continue"
                elif recovery_used in (None, "core.agent.length_continue"):
                    length_prompt = "core.agent.length_continue_empty"
                elif recovery_used == "core.agent.length_continue_empty" and request_tools().schemas:
                    length_prompt = "core.agent.length_smaller_step"
            if needs_response or pending or length_prompt:
                continue
            if signal.is_set():
                return
            pending = follow_ups() if turn_available else []
            if pending:
                length_continues = 0
                length_fragments.clear()
                continue
            # An unresolved truncation may resume on explicit input, but not via a stop hook.
            if truncated:
                return
            cont = cfg.should_stop(messages) if cfg.should_stop else None
            if cont is not None:
                if turn_available:
                    pending = [UserMessage(cont.text, kind="continue")]
                continue
            return
    finally:
        emit(AgentEvent("agent_end", cfg.name, message=messages[-1] if messages else None))


def _stream_assistant(
    messages: list, cfg: AgentConfig, emit: Emit, signal: threading.Event
) -> tuple[AssistantMessage, Callable[[], RequestTools]]:
    request_tools = cfg.tool_snapshot
    started = False
    msg = AssistantMessage()
    try:
        stream = cfg.call_model(messages, signal)
        if isinstance(stream, AgentStream):
            request_tools = stream.request_tools
        else:
            declared = cfg.tool_snapshot(stream.tool_specs)

            def request_tools():
                return declared.for_dispatch(cfg.tools)

        for ev in stream:
            msg = ev.partial
            if not started:
                emit(AgentEvent("message_start", cfg.name, message=ev.partial))
                started = True
            if ev.type not in ("start", "done", "error"):
                emit(AgentEvent("message_update", cfg.name, message=ev.partial, stream_event=ev))
        msg = stream.result()
    except Exception as error:  # noqa: BLE001 - custom model callbacks follow the stream contract
        if signal.is_set():
            msg.stop_reason = "aborted"
            msg.error_message = english("core.agent.aborted")
        else:
            msg.stop_reason = "error"
            msg.error_kind = "fatal"
            msg.error_details = capture_error(error, phase="model.call", context={"agent": cfg.name})
            msg.error_message = safe_text(f"{type(error).__name__}: {msg.error_details['message']}")
        if not started:
            emit(AgentEvent("message_start", cfg.name, message=msg))
    if signal.is_set() and msg.stop_reason != "error":
        msg.stop_reason = "aborted"
    return msg, request_tools


def _tool_details(res: ToolResult) -> dict:
    """Keep extension-owned metadata when an error needs a diagnostic envelope."""
    if not isinstance(res.details, dict):
        res.details = {} if res.details is None else {"tool_details": res.details}
    return res.details


def _annotate_error(res: ToolResult, call: ToolCall, cfg: AgentConfig, *, phase: str,
                    error: Exception | None = None, kind: str | None = None) -> ToolResult:
    if not res.is_error:
        return res
    details = _tool_details(res)
    if isinstance(details.get("error"), dict) or details.get("cancelled") is True:
        return res
    if error is not None:
        kind = "fatal"
    elif res.error_kind is not None:
        kind = res.error_kind
    elif cfg.classify_tool_error is not None:
        kind = cfg.classify_tool_error(res, kind)
    elif details.get("related_errors") and kind is None:
        kind = "fatal"
    if kind is None:  # Ordinary tool output or invalid model input is already visible inline.
        return res
    text = res.as_text()
    if kind == "blocked" and text.strip().lower() in {
        "operation aborted.", "aborted by user", "aborted",
    }:
        return res
    try:
        existing = getattr(error, "_virgo_error_details", None)
    except Exception:
        existing = None
    details["error"] = existing if isinstance(existing, dict) else capture_error(
        error if error is not None else text, phase=phase, kind=kind,
        context={"agent": cfg.name, "tool_name": call.name, "tool_call_id": call.id},
    )
    return res


def _tool_error(call: ToolCall, cfg: AgentConfig, text: str, *, phase: str,
                error: Exception | None = None, details=None, kind=None) -> ToolResult:
    return _annotate_error(ToolResult.error(safe_text(text), details=details), call, cfg,
                           phase=phase, error=error, kind=kind)


def _preserve_errors(res: ToolResult, previous: list[dict]) -> None:
    """A result hook may recover or replace a failure without erasing its evidence."""
    if not previous:
        return
    details = _tool_details(res)
    current = details.get("error")
    related = list(details.get("related_errors") or [])
    for error in previous:
        if error != current and error not in related:
            related.append(error)
    if related:
        details["related_errors"] = related


def _execution_facts(res: ToolResult, *, started=False, outcome="not_started",
                     result_hook="not_run", boundary=None) -> ToolResult:
    """Describe this tool invocation, without claiming idempotency or committed effects.

    Even a read-only tool can have remote costs or other effects.
    """
    if not res.is_error and res.details is not None and not isinstance(res.details, dict):
        # Successful extensions may expose an opaque UI/state payload. There is
        # no failure to project, so keep that public payload contract unchanged.
        return res
    details = _tool_details(res)
    if boundary is not None:
        details["boundary"] = boundary
    elif started:
        details.pop("boundary", None)
    details["execution"] = {
        "started": started,
        "outcome": outcome,
        "side_effects": "unknown" if started else "none",
        "result_hook": result_hook,
    }
    return res


def _project_content(call: ToolCall, res: ToolResult, cfg: AgentConfig) -> list:
    """A broken optional view must not replace a result or change loop control."""
    if cfg.project_tool_result is None:
        return res.content
    try:
        # Isolate even an accidentally mutating callback. Copy failures use the
        # original result, just like rendering failures, including image outputs.
        content = cfg.project_tool_result(copy.deepcopy(call), copy.deepcopy(res))
        if not isinstance(content, list) or not all(isinstance(b, (TextContent, ImageContent)) for b in content):
            raise TypeError("Tool result projection must return a list of text or image content blocks.")
        return content
    except Exception as error:
        details = capture_error(error, phase="tool.projection", context={
            "agent": cfg.name, "tool_name": call.name, "tool_call_id": call.id,
        })
        reporting_error = None
        if cfg.on_error is not None:
            try:
                cfg.on_error(details)
                return res.content
            except Exception as failure:
                reporting_error = failure
        try:
            emergency_write(details, reporting_error=reporting_error)
        except Exception:
            pass  # Reporting must never turn a display failure into a tool failure.
        return res.content


def _paths_overlap(first, second) -> bool:
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


def _order_file_calls(order, events, todo) -> None:
    """Order file calls touching the same path or overlapping subtrees when a write is present."""
    if not any(events[i].tool.batch_path and not events[i].tool.read_only for i in todo):
        return
    positioned: list[tuple[int, tuple[Path, ...], bool]] = []
    for i in todo:
        event = events[i]
        if event.tool.batch_path is not None:
            try:
                path = event.tool.batch_path(event.args, event.cwd)
            except (ValueError, OSError, RuntimeError):
                # Execution and admission report invalid paths through their normal tool results.
                continue
            paths = (path,)
            if event.tool.batch_write_target is not None:
                try:
                    target = event.tool.batch_write_target(event, path)
                except (ValueError, OSError, RuntimeError):
                    target = None  # Keep the entry's ordering when the destination is unresolvable.
                if target is not None and target != path:
                    paths = (path, target)
            positioned.append((i, paths, event.tool.read_only))
    for idx, (later, later_paths, later_read) in enumerate(positioned):
        for earlier, earlier_paths, earlier_read in positioned[:idx]:
            if earlier_read and later_read:
                continue
            if any(_paths_overlap(a, b) for a in earlier_paths for b in later_paths):
                order.add(later, earlier)


def _segment_order(events, indices) -> TopologicalSorter[int]:
    order = TopologicalSorter({i: () for i in indices})
    _order_file_calls(order, events, indices)
    last_write = {}
    readers = defaultdict(list)
    for i in indices:
        event = events[i]
        if event.tool.batch_group is None:
            continue
        group = event.tool.batch_group(event.args)
        if group in last_write:
            order.add(i, last_write[group])
        if event.tool.read_only:
            readers[group].append(i)
        else:
            order.add(i, *readers.pop(group, ()))
            last_write[group] = i
    order.prepare()
    return order


def _execute(
    calls: list[ToolCall], msg: AssistantMessage, tools: RequestTools, cfg: AgentConfig, emit: Emit, signal
) -> tuple[list, bool]:
    results: list[ToolResult | None] = [None] * len(calls)
    events: list[ToolCallEvent | None] = [None] * len(calls)
    batch: dict = {}
    failed_prerequisites = set()

    def reject(i: int, reason: str, *, phase="tool.preflight", error=None, details=None, kind=None) -> None:
        results[i] = _tool_error(calls[i], cfg, reason, phase=phase, error=error, details=details, kind=kind)
        _execution_facts(results[i])
        _end(cfg, emit, calls[i], results[i])

    def validate_call(args, tool, schema):
        args, errors = validate(args, tool.parameters)
        if not errors:
            args, errors = validate(args, schema)
        return args, errors

    # 1. preflight, in source order
    for i, call in enumerate(calls):
        emit(
            AgentEvent(
                "tool_execution_start",
                cfg.name,
                tool_call_id=call.id,
                tool_name=call.name,
                args=call.arguments,
            )
        )
        if signal.is_set():
            reject(i, english("core.agent.operation_aborted"), details={"cancelled": True})
            continue
        if msg.stop_reason == "length":
            reject(
                i,
                english("core.agent.truncated_arguments"),
            )
            continue
        if call.name not in tools.schemas:
            available = ", ".join(sorted(tools.schemas)) or "(none)"
            reject(i, english("core.agent.unknown_tool", name=call.name, tools=available))
            continue
        tool = tools.catalog.get(call.name)
        if tool is None or call.name in tools.withdrawn:
            reject(i, english("core.agent.tool_unavailable", name=call.name))
            continue
        schema = tools.schemas[call.name]
        if not isinstance(call.arguments, dict) or INVALID_ARGUMENTS in call.arguments:
            location = call.arguments.get(INVALID_ARGUMENTS) if isinstance(call.arguments, dict) else None
            if isinstance(location, dict) and all(type(location.get(k)) is int and location[k] > 0
                                                  for k in ("line", "column")):
                reject(i, english("core.agent.invalid_json_location", line=location["line"], column=location["column"]))
            else:
                reject(i, english("core.agent.invalid_json"))
            continue
        args = dict(call.arguments)
        try:
            if tool.prepare_arguments:
                args = tool.prepare_arguments(args)
            args, errs = validate_call(args, tool, schema)
        except Exception as e:  # noqa: BLE001
            reject(i, english("core.agent.invalid_args", errors=f"- {type(e).__name__}: {safe_text(e)}"), phase="tool.prepare", error=e)
            continue
        if errs:
            reject(i, english("core.agent.invalid_args", errors="\n".join(f"- {e}" for e in errs)), phase="tool.prepare")
            continue
        ev = ToolCallEvent(call.id, call.name, args, tool, cfg.name, cfg.cwd, signal=signal)
        if cfg.before_tool_call:
            try:
                block = cfg.before_tool_call(ev)
                if block is None:
                    ev.args, errors = validate_call(ev.args, tool, schema)
            except Exception as e:  # noqa: BLE001
                reject(i, english("core.agent.hook_failed", error=safe_text(e)), error=e)
                continue
            if block is not None:
                reject(i, block.reason, details=block.details, kind="blocked")
                continue
            if errors:
                reject(i, english("core.agent.invalid_args", errors="\n".join(errors)), phase="tool.prepare")
                continue
        events[i] = ev

    # 2. execute
    def run(i: int) -> None:
        ev = events[i]
        if signal.is_set():
            results[i] = _execution_facts(ToolResult.error(english("core.agent.operation_aborted"), details={"cancelled": True}))
            return
        if cfg.before_tool_execute:
            try:
                block = cfg.before_tool_execute(ev)
            except Exception as e:  # noqa: BLE001
                results[i] = _tool_error(calls[i], cfg, english("core.agent.permission_failed", error=safe_text(e)),
                                         phase="tool.permission", error=e)
                _execution_facts(results[i])
                return
            if block is not None:
                results[i] = _tool_error(calls[i], cfg, block.reason, phase="tool.permission",
                                         details=block.details, kind="blocked")
                _execution_facts(results[i])
                return
            if signal.is_set():
                results[i] = _execution_facts(ToolResult.error(english("core.agent.operation_aborted"), details={"cancelled": True}))
                return
        ctx = ToolContext(ev.call_id, ev.cwd, signal, cfg.name, origin=ev.origin,
                          dispatch_event=ev, batch=batch)
        start = time.monotonic()
        outcome = "unknown"
        try:
            out = ev.tool.execute(ev.args, ctx)
            res = ToolResult.text(out) if isinstance(out, str) else out
            if not isinstance(res, ToolResult):
                raise TypeError(f"Tool {ev.tool_name} returned {type(res).__name__}; expected ToolResult or str.")
            outcome = "returned_error" if res.is_error else "returned_success"
        except Exception as e:  # noqa: BLE001
            res = _tool_error(calls[i], cfg, f"{type(e).__name__}: {safe_text(e)}", phase="tool.execute", error=e)
        if not signal.is_set():
            res = _annotate_error(res, calls[i], cfg, phase="tool.execute")
        boundary = copy.deepcopy(res.details.get("boundary")) if isinstance(res.details, dict) else None
        if ev.tool.prerequisite_for and res.is_error:
            failed_prerequisites.add(i)
        result_hook = "not_run"
        if cfg.after_tool_call:
            previous = []
            if isinstance(res.details, dict):
                previous.extend(res.details.get("related_errors") or [])
                if res.details.get("error"):
                    previous.append(res.details["error"])
            try:
                res = cfg.after_tool_call(ev, res) or res
                if not isinstance(res, ToolResult):
                    raise TypeError(f"Tool result hook returned {type(res).__name__}; expected ToolResult or None.")
                result_hook = "returned"
            except Exception as e:  # noqa: BLE001
                result_hook = "failed"
                res = _tool_error(calls[i], cfg, english("core.agent.result_hook_failed", error=safe_text(e)),
                                  phase="tool.result_hook", error=e)
            _preserve_errors(res, previous)
            if not signal.is_set():
                res = _annotate_error(res, calls[i], cfg, phase="tool.result_hook")
        _execution_facts(res, started=True, outcome=outcome, result_hook=result_hook, boundary=boundary)
        res.details = res.details if res.details is not None else {}
        if isinstance(res.details, dict):
            res.details.setdefault("duration", round(time.monotonic() - start, 3))
        results[i] = res

    def finish(i):
        _end(cfg, emit, calls[i], results[i])

    def run_segment(indices):
        if len(indices) <= 1 or signal.is_set():
            for i in indices:
                run(i)
                finish(i)
            return
        order = _segment_order(events, indices)
        limit = min(cfg.max_parallel, len(indices))
        ready = deque(order.get_ready())
        futures = {}
        completed = SimpleQueue()
        with ThreadPoolExecutor(max_workers=limit) as pool:
            try:
                while ready or futures:
                    while ready and len(futures) < limit and not signal.is_set():
                        i = ready.popleft()
                        future = pool.submit(run, i)
                        futures[future] = i
                        future.add_done_callback(completed.put)
                    if not futures:
                        break
                    future = completed.get()
                    future.result()
                    i = futures.pop(future)
                    finish(i)
                    order.done(i)
                    ready.extend(order.get_ready())
            except BaseException:
                signal.set()  # Wake running tools before the executor joins them.
                raise
        if signal.is_set():
            for i in indices:
                if results[i] is None:
                    reject(i, english("core.agent.operation_aborted"), details={"cancelled": True})

    segment = []
    blocked_scopes = {}
    for i, call in enumerate(calls):
        tool = tools.catalog.get(call.name)
        if events[i] is None:
            if tool and tool.prerequisite_for:
                blocked_scopes[tool.prerequisite_for] = tool.name
        elif prerequisite := blocked_scopes.get(tool.execution_scope):
            reject(i, f"Skipped {call.name} because {prerequisite} failed in this batch.", kind="blocked")
        elif tool.sequential or tool.prerequisite_for:
            run_segment(segment)
            segment.clear()
            run(i)
            if tool.prerequisite_for and (results[i].is_error or i in failed_prerequisites):
                blocked_scopes[tool.prerequisite_for] = tool.name
            finish(i)
        else:
            segment.append(i)
    run_segment(segment)
    # Model history still pairs results in call order; UI events above follow completion order.
    out = [
        ToolResultMessage(call.id, call.name, _project_content(call, res, cfg), details=res.details,
                          is_error=res.is_error)
        for call, res in zip(calls, results, strict=True)
    ]
    return out, all(r.terminate for r in results)


def _end(cfg: AgentConfig, emit: Emit, call: ToolCall, res: ToolResult) -> None:
    emit(
        AgentEvent(
            "tool_execution_end",
            cfg.name,
            tool_call_id=call.id,
            tool_name=call.name,
            args=call.arguments,
            result=res,
            is_error=res.is_error,
        )
    )
