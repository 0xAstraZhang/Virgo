"""Unified LLM layer: one streaming interface over several providers."""

from __future__ import annotations

import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime

from ..diagnostics import capture_error, safe_text
from .models import resolve_model
from .observed_usage import empty_usage
from .providers._errors import model_secrets
from .providers.reasoning import resolved_effort
from .stream import EventStream, StreamEvent, aborted_event, error_message
from .transform import normalize
from .types import (
    AssistantMessage,
    Context,
    ImageContent,
    Message,
    Model,
    StreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    Usage,
    UserMessage,
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def stream(model: Model, context: Context, options: StreamOptions | None = None) -> EventStream:
    """Stream one assistant message. Never raises: failures arrive as an `error` event."""
    options = options or StreamOptions()
    request_observer = options.request_observer
    attempt_observer = options.attempt_observer
    request_id = None
    if request_observer or attempt_observer or options.response_dir or options.request_dir:
        request_id = uuid.uuid4().hex
    attempt_started_at = _utc_now_iso()
    dispatched_at: str | None = None
    started = None
    ttft_s: float | None = None
    endpoint: str | None = None
    request_headers: dict[str, str] | None = None
    request_count = response_count = 0
    response_received = False
    http_status: int | None = None

    if attempt_observer is not None:
        attempt_observer({"id": request_id, "phase": "attempt_start", "api": model.api,
                          "provider": model.provider, "model": model.id, "started_at": attempt_started_at})

    def dispatched_event(event: dict) -> None:
        if request_observer is not None:
            request_observer(event)
        if attempt_observer is not None:
            attempt_observer(event)

    def finish_observation(terminal, last=None) -> None:
        if terminal is not None:
            terminal.attempt_id = request_id
        observed = terminal if terminal is not None else last
        event = {
            "id": request_id,
            "ended_at": _utc_now_iso(),
            "stop_reason": terminal.stop_reason if terminal is not None else "incomplete",
            "error_kind": getattr(observed, "error_kind", None),
        }
        if started is not None:
            dispatched_event({
                **event, "phase": "end", "duration_s": round(time.monotonic() - started, 6),
                "started_at": dispatched_at or attempt_started_at, "ttft_s": ttft_s,
                "endpoint": endpoint, "request_headers": request_headers,
                "request_count": request_count, "response_count": response_count,
                "response_received": response_received,
                "http_status": http_status,
                "usage": getattr(observed, "reported_usage", None) or empty_usage(),
                "provider_reported_cost_usd": getattr(observed, "provider_reported_cost_usd", None),
            })
        elif attempt_observer is not None:
            if endpoint:
                event["endpoint"] = endpoint
            if request_count:
                event["request_count"] = request_count
            attempt_observer({**event, "phase": "attempt_end"})

    def aborted_stream(message):
        event = aborted_event(message)
        finish_observation(event.partial)
        return EventStream(iter([event]), message)

    if options.signal is not None and options.signal.is_set():
        fallback = AssistantMessage(api=model.api, provider=model.provider, model=model.id)
        return aborted_stream(fallback)
    try:
        from .auth import authenticated_model

        model = authenticated_model(model, options.signal)
        context = replace(context, messages=normalize(context.messages, model))
        if model.api == "anthropic":
            from .providers import anthropic as impl
        elif model.api == "openai":
            from .providers import openai as impl
        elif model.api == "openai-codex":
            from .providers import codex as impl
        elif model.api == "openai-responses":
            from .providers import responses as impl
        elif model.api == "faux":
            from .providers import faux as impl
        else:
            raise ValueError(f"unsupported api {model.api!r}")
        if options.before_dispatch is not None:
            options.before_dispatch(model, options)
            if options.signal is not None and options.signal.is_set():
                fallback = AssistantMessage(api=model.api, provider=model.provider, model=model.id)
                return aborted_stream(fallback)

        def dispatch():
            nonlocal started, dispatched_at
            if started is not None:
                return
            started = time.monotonic()
            dispatched_at = _utc_now_iso()
            dispatched_event({
                "id": request_id, "phase": "start", "api": model.api,
                "provider": model.provider, "model": model.id,
                "effort": resolved_effort(model, options.effort).wire,
                "billing": "account" if model.api == "openai-codex" or
                model.options.get("authType") == "oauth" else "api",
                "usage_source": "synthetic" if model.api == "faux" else "provider",
                "output_budget": options.dispatch_budget,
            })

        def record_request(meta: dict) -> None:
            nonlocal endpoint, request_headers, request_count
            endpoint = meta["endpoint"]
            request_headers = meta["request_headers"]
            request_count = meta["request_count"]

        def record_response(status: int | None, count: int | None = None) -> None:
            nonlocal response_received, http_status, response_count
            response_received = True
            http_status = status
            if count is not None:
                response_count = count

        if request_id is not None:
            options = replace(options, on_dispatch=dispatch, on_request=record_request, on_response=record_response,
                              observation_id=request_id, request_secrets=options.request_secrets or model_secrets(model))
        result = impl.stream(model, context, options)
    except Exception as e:  # noqa: BLE001 - e.g. optional dependency missing
        msg = AssistantMessage(api=model.api, provider=model.provider, model=model.id, stop_reason="error")
        if options.signal is not None and options.signal.is_set():
            return aborted_stream(msg)
        secrets = model_secrets(model)
        msg.error_kind = "fatal"
        msg.error_details = capture_error(
            e, phase="model.request", context={"api": model.api, "provider": model.provider, "model": model.id},
            secrets=secrets,
        )
        msg.error_message = safe_text(f"{type(e).__name__}: {msg.error_details['message']}", secrets=secrets)
        finish_observation(msg)
        return EventStream(iter([StreamEvent("error", msg)]), msg)

    def events():
        nonlocal ttft_s
        from .web import add_source_links

        terminal = last = None
        try:
            for event in result:
                last = event.partial
                if started is not None and ttft_s is None and (
                    (event.type in ("text_delta", "thinking_delta") and event.delta)
                    or event.type in ("toolcall_start", "toolcall_delta", "native_tool_start", "native_tool_delta")
                ):
                    ttft_s = round(time.monotonic() - started, 6)
                if event.type in ("done", "error"):
                    terminal = event.partial
                    terminal.attempt_id = request_id
                    count = len(event.partial.content)
                    add_source_links(event.partial)
                    for i in range(count, len(event.partial.content)):
                        block = event.partial.content[i]
                        yield StreamEvent("text_start", event.partial, i)
                        yield StreamEvent("text_delta", event.partial, i, block.text)
                        yield StreamEvent("text_end", event.partial, i)
                    if options.signal is not None and options.signal.is_set():
                        yield aborted_event(event.partial)
                        return
                yield event
        finally:
            try:
                result.close()
            finally:
                if request_id is not None:
                    finish_observation(terminal, last)

    return EventStream(events(), AssistantMessage(api=model.api, provider=model.provider, model=model.id),
                       tool_specs=context.tools)


REASONING_HEADROOM = 4096


def completion_token_limit(model: Model, max_tokens: int | None) -> int | None:
    """Resolve a visible-answer allowance with reasoning headroom."""
    if max_tokens is not None:
        return max(max_tokens, min(max_tokens + REASONING_HEADROOM, model.max_tokens))
    return None


def completion_request_metadata(model: Model, effort: str | None, limit: int | None) -> dict:
    """Describe adapter request controls, without recording credentials or prompt contents."""
    return {"effective_effort": resolved_effort(model, effort).wire, **output_limit_metadata(model, limit)}


def output_limit_metadata(model: Model, limit: int | None) -> dict:
    supported = model.api != "openai-codex"
    actual_limit = limit or model.max_tokens
    if model.api == "openai-responses":
        actual_limit = max(16, actual_limit)
    return {
        "requested_max_tokens": limit,
        "max_tokens": actual_limit if supported else None,
        "token_limit_supported": supported,
        "token_limit_omission_reason": None if supported else "account adapter does not send an output token limit",
    }


def complete(
    model: Model,
    system: str,
    prompt: str,
    *,
    max_tokens: int | None = None,
    effort: str | None = "low",
    signal=None,
    request_observer=None,
    attempt_observer=None,
    io_bridge=None,
    response_dir=None,
    request_dir=None,
) -> AssistantMessage:
    """One-shot, tool-free completion (used for compaction summaries).

    ``max_tokens`` budgets the visible answer. Providers count hidden reasoning against the same
    limit, so the request allows ``REASONING_HEADROOM`` more (within the model's own maximum);
    otherwise a small budget can be spent entirely on thinking and return no answer.
    """
    limit = completion_token_limit(model, max_tokens)
    ctx = Context(system=system, messages=[UserMessage(prompt)], tools=[])
    message = stream(model, ctx, StreamOptions(signal=signal, max_tokens=limit, effort=effort,
                                               request_observer=request_observer,
                                               io_bridge=io_bridge, response_dir=response_dir, request_dir=request_dir,
                                               attempt_observer=attempt_observer)).result()
    # Internal request metadata is deliberately not a dataclass field or model-visible content.
    message.request_metadata = completion_request_metadata(model, effort, limit)
    return message


__all__ = [
    "AssistantMessage",
    "Context",
    "EventStream",
    "ImageContent",
    "Message",
    "Model",
    "StreamEvent",
    "StreamOptions",
    "TextContent",
    "ThinkingContent",
    "ToolCall",
    "ToolResultMessage",
    "ToolSpec",
    "Usage",
    "UserMessage",
    "complete",
    "error_message",
    "resolve_model",
    "resolved_effort",
    "stream",
]
