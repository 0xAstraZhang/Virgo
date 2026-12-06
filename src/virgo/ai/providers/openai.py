"""OpenAI Chat Completions adapter (works with any OpenAI-compatible endpoint).

Provider options (settings.providers.<name>): ``sendReasoning`` (echo reasoning_content back),
``maxTokensField`` ("max_tokens" | "max_completion_tokens").
"""

from __future__ import annotations

import json
import os
import re
from io import StringIO

from ..observed_usage import chat_usage
from ..stream import EventStream, StreamEvent
from ..types import (
    AssistantMessage,
    Context,
    ImageContent,
    Model,
    StreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ..validate import parse_tool_arguments
from ._errors import attach_error, is_content_filter_error, sdk_error_fields
from ._http import ProviderError, sdk_stream
from .reasoning import chat_effort

_STOP = {"stop": "stop", "tool_calls": "tool_use", "function_call": "tool_use", "length": "length"}
_OVERFLOW = re.compile(
    r"context.length|maximum context|too many tokens|context_length_exceeded|prompt is too long", re.I
)

def _client(model: Model, bridge):
    import openai

    env = model.api_key_env or ("OPENAI_API_KEY" if model.provider == "openai" else None)
    key = model.options.get("apiKey") or (os.environ.get(env) if env else None) or "not-set"
    base = model.base_url or (os.environ.get("OPENAI_BASE_URL") if model.provider == "openai" else None)
    headers = dict(model.options.get("headers") or {})
    ck = (key, base, tuple(sorted(headers.items())))
    kwargs = {"api_key": key, "max_retries": 0}
    if headers:
        kwargs["default_headers"] = headers
    if base:
        kwargs["base_url"] = base
    return bridge.client(("openai", *ck), openai, openai.AsyncOpenAI, kwargs)


def convert_messages(system: str, messages: list, send_reasoning: bool = False) -> list[dict]:
    def image_part(block: ImageContent) -> dict:
        return {"type": "image_url", "image_url": {"url": f"data:{block.mime_type};base64,{block.data}"}}

    out: list[dict] = [{"role": "system", "content": system}] if system else []
    attachments: list[dict] = []
    for m in messages:
        # Chat accepts images on user turns. Finish all parallel tool replies before adding one.
        if attachments and not isinstance(m, ToolResultMessage):
            out.append({"role": "user", "content": attachments})
            attachments = []
        if isinstance(m, UserMessage):
            if isinstance(m.content, str):
                out.append({"role": "user", "content": m.content})
            else:
                parts = []
                for b in m.content:
                    if isinstance(b, TextContent):
                        parts.append({"type": "text", "text": b.text})
                    elif isinstance(b, ImageContent):
                        parts.append(image_part(b))
                out.append({"role": "user", "content": parts})
        elif isinstance(m, AssistantMessage):
            text, calls = m.text(), m.tool_calls()
            if not text and not calls:
                # Chat Completions rejects an assistant message with neither content nor tool calls,
                # e.g. a turn whose output budget ran out while the model was still reasoning.
                continue
            msg: dict = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                    }
                    for c in calls
                ]
            if send_reasoning:
                reasoning = "".join(b.thinking for b in m.content if isinstance(b, ThinkingContent))
                # Thinking-mode endpoints require the field on every tool-call turn, including turns
                # whose reasoning is unavailable (taken over from another provider, or never produced).
                if reasoning or calls:
                    msg["reasoning_content"] = reasoning
            out.append(msg)
        elif isinstance(m, ToolResultMessage):
            parts, images = m.split_content()
            text = "\n".join(parts)
            if images:
                label = "Image" if len(images) == 1 else "Images"
                attachments.append({"type": "text", "text": f"{label} from tool call {m.tool_call_id}."})
                attachments.extend(image_part(b) for b in images)
                text = text or "Image attached."
            out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": text or "(no output)"})
    if attachments:
        out.append({"role": "user", "content": attachments})
    return out


def build_params(model: Model, ctx: Context, opts: StreamOptions) -> dict:
    o = model.options
    params: dict = {
        "model": model.id,
        "messages": convert_messages(ctx.system, ctx.messages, o.get("sendReasoning", False)),
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    field = o.get("maxTokensField") or (
        "max_completion_tokens" if model.provider == "openai" else "max_tokens"
    )
    params[field] = opts.max_tokens or model.max_tokens
    if ctx.tools:
        params["tools"] = [
            {
                "type": "function",
                "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
            }
            for t in ctx.tools
        ]
    if model.reasoning and opts.effort:
        effort = chat_effort(model, opts.effort)
        if effort is not None:
            params["reasoning_effort"] = effort
    return params


def classify_error(e: Exception) -> tuple[str, str]:
    import httpx2
    import openai

    if isinstance(e, ProviderError):
        return e.kind, str(e)
    status = getattr(e, "status_code", None)
    code, text = sdk_error_fields(e)
    if code == "context_length_exceeded":
        return "overflow", text
    if status in (400, 413, 422, None) and _OVERFLOW.search(text):
        return "overflow", text
    if is_content_filter_error(status, code, text):
        return "content_filter", text
    dropped = isinstance(e, (openai.APIConnectionError, httpx2.TimeoutException, httpx2.NetworkError,
                             httpx2.RemoteProtocolError))
    if dropped or status in (408, 409, 429) or (status and status >= 500):
        return "retryable", text
    return "fatal", text


def sdk_history(params: dict, field: str) -> dict:
    # History already contains wire JSON. The SDK otherwise tries each item against
    # every member of its input union. Supply the required field, then overlay its JSON.
    return {**params, field: [], "extra_body": {field: params[field], **(params.get("extra_body") or {})}}


def stream(model: Model, ctx: Context, opts: StreamOptions) -> EventStream:
    out = AssistantMessage(api="openai", provider=model.provider, model=model.id)
    return sdk_stream(
        out, opts, lambda bridge: _client(model, bridge),
        lambda client: client.chat.completions.create(**sdk_history(opts.request_params(build_params(model, ctx, opts)), "messages")),
        lambda items, request: _events(items, out),
        lambda error, request: _stream_error(error, request, model, out),
    )


def _events(items, out: AssistantMessage):
    yield StreamEvent("start", out)
    text_i: int | None = None
    think_i: int | None = None
    calls: dict[int, tuple[int, StringIO]] = {}  # wire index -> (content index, argument JSON)
    finish = None
    for chunk in items:
        if getattr(chunk, "usage", None):
            u = chunk.usage
            out.reported_usage = chat_usage(u)
            cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", None)
            if cached is None:
                cached = getattr(u, "prompt_cache_hit_tokens", 0) or 0
            out.usage = Usage(
                input=max(0, (u.prompt_tokens or 0) - cached),
                output=u.completion_tokens or 0,
                cache_read=cached,
            )
        if not chunk.choices:
            continue
        ch = chunk.choices[0]
        d = ch.delta
        reasoning = getattr(d, "reasoning_content", None) or getattr(d, "reasoning", None)
        if reasoning:
            if think_i is None:
                out.content.append(ThinkingContent(""))
                think_i = len(out.content) - 1
                yield StreamEvent("thinking_start", out, think_i)
            out.content[think_i].append_thinking(reasoning)
            yield StreamEvent("thinking_delta", out, think_i, reasoning)
        if d.content:
            if text_i is None:
                out.content.append(TextContent(""))
                text_i = len(out.content) - 1
                yield StreamEvent("text_start", out, text_i)
            out.content[text_i].append_text(d.content)
            yield StreamEvent("text_delta", out, text_i, d.content)
        for tc in d.tool_calls or []:
            if tc.index not in calls:
                out.content.append(
                    ToolCall(tc.id or f"call_{tc.index}", (tc.function and tc.function.name) or "", {})
                )
                calls[tc.index] = (len(out.content) - 1, StringIO())
                yield StreamEvent("toolcall_start", out, calls[tc.index][0])
            ci, argument_json = calls[tc.index]
            if tc.function and tc.function.name and not out.content[ci].name:
                out.content[ci].name = tc.function.name
            piece = (tc.function and tc.function.arguments) or ""
            if piece:
                argument_json.write(piece)
                yield StreamEvent("toolcall_delta", out, ci, piece)
        if ch.finish_reason:
            finish = ch.finish_reason
    if think_i is not None:
        yield StreamEvent("thinking_end", out, think_i)
    for ci, argument_json in calls.values():
        out.content[ci].arguments = parse_tool_arguments(argument_json.getvalue())
        yield StreamEvent("toolcall_end", out, ci)
    if text_i is not None:
        yield StreamEvent("text_end", out, text_i)
    if finish is None:
        raise ProviderError("Chat Completions stream ended before a finish reason.", "retryable")
    if finish in ("insufficient_system_resource", "aborted"):
        raise ProviderError(f"The provider interrupted generation ({finish}).", "retryable")
    if finish == "content_filter":
        out.stop_reason = "refusal"
        out.error_message = "The response was blocked by the provider's content filter."
        yield StreamEvent("error", out)
        return
    out.stop_reason = _STOP.get(finish or "stop", "stop")
    if calls and out.stop_reason == "stop":
        out.stop_reason = "tool_use"
    yield StreamEvent("done", out)


def _stream_error(e, request, model, out):
    token = getattr(request.client, "api_key", "")
    kind, text = classify_error(e)
    out.stop_reason = "error"
    out.error_kind = kind
    out.error_message = text
    guidance = None
    if token == "not-set" and getattr(e, "status_code", None) == 401:
        guidance = f"No {model.provider} credentials configured. Run /login to connect a provider, or /model to switch models."
    attach_error(out, e, model, token=token, response=request.response, message=guidance)
