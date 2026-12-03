"""Bound successful search and resource receipts without cutting serialized JSON."""

from __future__ import annotations

import json
import re

from ..agent.types import ToolResult
from ..ai.types import JSON_IMAGES_OMITTED, TextContent
from ..diagnostics import capture_error
from ..i18n import english
from .output import MAX_BYTES, MAX_LINES, add_output_records, exceeds_budget, save_output

_SURROGATES = re.compile(r"[\ud800-\udfff]")


def _dump(value):
    # JSON strings may contain escaped lone surrogates, which have no literal UTF-8 encoding.
    text = json.dumps(value, ensure_ascii=False)
    return _SURROGATES.sub(lambda m: rf"\u{ord(m[0]):04x}", text)


def _text_prefix(text, byte_budget, allowed_breaks):
    low, high = 0, min(len(text), byte_budget)
    if not exceeds_budget(_dump(text[:high]), byte_budget + 2, allowed_breaks + 1):
        return text[:high]
    while low < high:
        mid = (low + high + 1) // 2
        if exceeds_budget(_dump(text[:mid]), byte_budget + 2, allowed_breaks + 1):
            high = mid - 1
        else:
            low = mid
    return text[:low]


def _preview(data, field, identifier, max_bytes):
    items = data[field]
    shown = []
    receipt = {field: shown, "shown_count": len(items), "total_count": len(items), "truncated": True,
               "output_id": identifier, "recovery": "Use read_output with this output_id for the full JSON."}
    remaining_bytes = max_bytes - len(_dump(receipt).encode())
    remaining_breaks = MAX_LINES - 1

    def take(encoded, extra_bytes=0):
        nonlocal remaining_bytes, remaining_breaks
        if exceeds_budget(encoded, remaining_bytes - extra_bytes, remaining_breaks + 1):
            return False
        remaining_bytes -= len(encoded.encode()) + extra_bytes
        remaining_breaks -= len(encoded.splitlines()) - 1
        return True

    for key, value in data.items():
        # A single-field object's braces cost the same as the added comma and space.
        if key not in receipt and take(_dump({key: value})):
            receipt[key] = value

    # Fit descriptors before allocating text, so a large first resource does not crowd out later images.
    texts = []
    for item in items:
        text = item.get("text")
        has_text = isinstance(text, str) and bool(text)
        entry = {**item, "text": "", "text_truncated": True} if has_text else item
        separator = 2 if shown else 0
        if not take(_dump(entry), separator):
            if "_meta" not in entry:
                break
            entry = {k: v for k, v in entry.items() if k != "_meta"}
            if not take(_dump(entry), separator):
                break
        shown.append(entry)
        if has_text:
            texts.append((entry, text))
    receipt["shown_count"] = len(shown)
    for index, (entry, text) in enumerate(texts):
        count = len(texts) - index
        prefix = _text_prefix(text, remaining_bytes // count, remaining_breaks // count)
        entry["text"] = prefix
        encoded = _dump(prefix)
        remaining_bytes -= len(encoded.encode()) - 2  # The empty string's quotes are already counted.
        remaining_breaks -= len(encoded.splitlines()) - 1
        if prefix == text:
            del entry["text_truncated"]
    return _dump(receipt)


def json_items_result(data, field, cwd, name, execution_context, *, duration, details=None, images=(), secrets=()):
    original = _dump(data)
    text = original
    if duration >= 10:
        data = {**data, "duration_seconds": round(duration, 3)}
        text = _dump(data)
    details = dict(details or {})
    # Text-only models receive an in-object omission notice in place of the image blocks.
    max_bytes = MAX_BYTES - (1 + len(JSON_IMAGES_OMITTED) if images else 0)
    if exceeds_budget(text, max_bytes):
        if execution_context is None:
            return ToolResult.error("The tool already ran. Storing its oversized output requires an originating runtime.",
                                    details=details)
        try:
            record = save_output(original, cwd, name, execution_context=execution_context)
        except Exception as error:
            details["error"] = capture_error(error, phase="tool.execute", secrets=secrets)
            return ToolResult([TextContent(english("tools.output.store_failed")), *images], details=details, is_error=True)
        add_output_records(details, [record])
        text = _preview(data, field, record.id, max_bytes)
    details["result_format"] = "json"
    return ToolResult([TextContent(text), *images], details=details)
