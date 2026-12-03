"""Normalize a transcript before it is converted for a provider."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import sys
from functools import lru_cache

from .types import (
    JSON_IMAGES_OMITTED,
    AssistantMessage,
    ImageContent,
    Model,
    RawContent,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from .validate import INVALID_ARGUMENTS, json_equal

_ID_RE = re.compile(r"[^a-zA-Z0-9_-]")


def normalize_tool_id(tid: str) -> str:
    return _ID_RE.sub("_", tid[:64]) or "call"


def _foreign_tool_id(tid: str) -> str:
    normalized = normalize_tool_id(tid)
    if normalized == tid:
        return tid
    # Replacing punctuation or truncating alone can merge distinct source IDs.
    # A stable suffix also keeps the earlier request prefix fixed as history grows.
    suffix = hashlib.sha256(tid.encode()).hexdigest()[:12]
    return f"{normalized[:51]}_{suffix}"


# Later requests replay earlier call IDs. Only retain IDs within the wire length limit.
_recent_foreign_tool_id = lru_cache(maxsize=2048)(_foreign_tool_id)


def _observed_result(
    message: ToolResultMessage, call: ToolCall, seen: dict[tuple[str, tuple[str, ...]], ToolCall], model: Model,
) -> ToolResultMessage:
    """Refer only to a full text result still present in this provider request."""
    content = message.content
    details = message.details
    if (
        call.name in {"web_fetch", "web_search", "read_mcp_resource"}
        and isinstance(details, dict) and details.get("result_format") == "json"
        and content and isinstance(content[0], TextContent)
        and (len(content) == 1 or call.name == "read_mcp_resource" and all(isinstance(b, ImageContent) for b in content[1:]))
        and content[0].text.startswith("{") and content[0].text.endswith("}")
    ):
        if not message.is_error:
            if len(content) > 1 and not model.vision:
                # Keep the receipt parseable on protocols that join text blocks. Its producer reserves the space.
                message = copy.copy(message)
                message.content = [TextContent(content[0].text[:-1] + "," + JSON_IMAGES_OMITTED + "}")]
            return message
        if call.name == "web_fetch":
            # Keep a bounded fetch error intact only when the model can see the failure inside it.
            try:
                reason = json.loads(content[0].text).get("error")
            except (ValueError, RecursionError):
                reason = None
            if isinstance(reason, str) and reason.strip():
                return message
    if not message.is_error and all(isinstance(b, TextContent) and b.native is None and not b.citations for b in content):
        texts = tuple(b.text for b in content)
        if sum(map(len, texts)) >= 512:
            key = (call.name, texts)
            previous = seen.get(key)
            if previous and previous.id != call.id and json_equal(previous.arguments, call.arguments):
                ref = previous.id.partition("|")[0] if model.api in ("openai-responses", "openai-codex") else previous.id
                content = [TextContent(f"[This call returned the same text as {call.name} call {ref}.]")]
            else:
                seen[key] = call
    facts = []
    if message.is_error and model.api in ("openai", "openai-responses", "openai-codex"):
        # These protocols carry function output but lack Anthropic's is_error flag.
        facts.append("Tool result: failed")
    if isinstance(details, dict) and isinstance(details.get("execution"), dict) and details["execution"].get("started"):
        if (details.get("shell") is not None and not message.is_error
                and details.get("status") == "ok" and details.get("exit_code") == 0):
            facts.append("Shell exit code: 0")
        duration = details.get("duration")
        if type(duration) in (int, float) and 10 <= duration <= sys.float_info.max:
            facts.append(f"Tool duration: {duration:g}s")
    if facts:
        receipt = TextContent("[" + ", ".join(facts) + "]")
        if not content or content[-1] != receipt:
            content = [*content, receipt]
    if content is not message.content:
        message = copy.copy(message)
        message.content = content
    return message


def _portable_document(data: dict) -> TextContent | None:
    fetched = data.get("content")
    if not isinstance(fetched, dict) or fetched.get("type") != "web_fetch_result":
        return None
    source = (fetched.get("content") or {}).get("source") or {}
    body = source.get("data", "") if source.get("type") == "text" else "[PDF content is not portable to this provider]"
    if len(body) > 32000:
        body = body[:32000] + "\n[Portable content truncated]"
    return TextContent(f"[Fetched document: {fetched.get('url', '')}]\n{body}")


def normalize(messages: list, model: Model) -> list:
    """Return a cleaned copy:

    - drop empty errored turns and mark interruptions that have no replayable output
    - drop thinking / raw blocks produced by a different API
    - normalize foreign tool IDs and their paired results for Messages / Chat Completions
    - add an error tool result for any tool call that never got one
    - drop tool results whose call is missing
    - reference identical visible tool output and include observed execution facts
    - replace images with a placeholder for non-vision models
    """
    out: list = []
    open_calls: dict[str, ToolCall] = {}
    seen_results: dict[tuple[str, tuple[str, ...]], ToolCall] = {}
    requires_portable_ids = model.api in ("anthropic", "openai")

    def close_open():
        for call in open_calls.values():
            out.append(ToolResultMessage(
                call.id, call.name, [TextContent("No result provided (the call was interrupted).")], is_error=True,
            ))
        open_calls.clear()

    for m in messages:
        if isinstance(m, UserMessage):
            seen_results.clear()
        if open_calls and not isinstance(m, ToolResultMessage):
            close_open()
        if isinstance(m, AssistantMessage):
            interrupted = m.stop_reason in ("error", "aborted")
            if m.native_started and interrupted:
                from .web import add_source_links

                m = copy.deepcopy(m)
                add_source_links(m)
            if m.stop_reason == "error" and not m.tool_calls() and not m.text().strip():
                continue
            same_api = m.api == model.api
            same_provider = same_api and m.provider == model.provider
            blocks = []
            documents = []
            result_ids = {
                b.data.get("tool_use_id") for b in m.content if isinstance(b, RawContent)
                and b.data.get("type") in ("web_search_tool_result", "web_fetch_tool_result")
            } if interrupted else ()
            for b in m.content:
                if isinstance(b, TextContent):
                    if not b.text:
                        continue
                    if not same_provider and (b.citations or b.native):
                        b = copy.copy(b)
                        b.citations = []
                        b.native = None
                elif isinstance(b, ToolCall):
                    if interrupted:
                        continue
                    # Older journals may contain a non-object or the complete malformed JSON string.
                    if not isinstance(b.arguments, dict) or isinstance(b.arguments.get(INVALID_ARGUMENTS), str):
                        b = copy.copy(b)
                        b.arguments = {INVALID_ARGUMENTS: None}
                    source_id = b.id
                    if requires_portable_ids and not same_provider:
                        convert = _recent_foreign_tool_id if len(source_id) <= 64 else _foreign_tool_id
                        target_id = convert(source_id)
                        if target_id != source_id:
                            b = copy.copy(b)
                            b.id = target_id
                    open_calls[source_id] = b
                elif isinstance(b, ThinkingContent):
                    if not same_api or (m.provider and not same_provider):
                        continue
                elif isinstance(b, RawContent):
                    kind = b.data.get("type")
                    if not same_provider and kind == "web_fetch_tool_result":
                        if document := _portable_document(b.data):
                            documents.append(document)
                    if b.api != model.api or (not same_provider and kind in {
                        "web_search_call", "server_tool_use", "web_search_tool_result", "web_fetch_tool_result",
                    }):
                        continue
                    if interrupted and kind == "web_search_call" and b.data.get("status") != "completed":
                        continue
                    if interrupted and kind == "server_tool_use" and b.data.get("id") not in result_ids:
                        continue
                blocks.append(b)
            if documents:
                blocks[:0] = documents
            if m.stop_reason == "aborted" and not any(
                isinstance(b, RawContent) or (isinstance(b, TextContent) and b.text.strip()) for b in blocks
            ):
                blocks = [TextContent("[Previous response interrupted.]")]
            if not blocks:
                continue
            nm = copy.copy(m)
            nm.content = blocks
            out.append(nm)
            continue
        if isinstance(m, ToolResultMessage):
            call = open_calls.pop(m.tool_call_id, None)
            if call is None:
                continue
            if m.tool_call_id != call.id:
                m = copy.copy(m)
                m.tool_call_id = call.id
            m = _observed_result(m, call, seen_results, model)
        out.append(m if model.vision else _strip_images(m, model))
    close_open()
    return out


def _strip_images(m, model: Model):
    if isinstance(m.content, str) or not any(isinstance(b, ImageContent) for b in m.content):
        return m
    nm = copy.copy(m)
    nm.content = [
        TextContent(f"[image omitted: {model.id} does not accept images]")
        if isinstance(b, ImageContent)
        else b
        for b in m.content
    ]
    return nm


def strip_thinking(messages: list) -> list:
    """Remove thinking from retained turns, keeping interruptions for request normalization."""
    out = []
    for m in messages:
        if isinstance(m, AssistantMessage) and any(isinstance(b, ThinkingContent) for b in m.content):
            m = copy.copy(m)
            m.content = [b for b in m.content if not isinstance(b, ThinkingContent)]
            if not m.content and m.stop_reason != "aborted":
                continue
        out.append(m)
    return out
