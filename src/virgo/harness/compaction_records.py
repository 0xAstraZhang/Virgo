"""Shared compaction record codec and context replay rules.

Placed below both ``harness.store`` and ``harness.compaction`` so persistence
and compaction share one schema without circular dependencies.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import replace
from itertools import islice

from ..ai.transform import strip_thinking
from ..ai.types import (
    AssistantMessage,
    Message,
    TextContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_from_dict,
)

_GRANT_KEYS = ("read_paths", "write_paths", "network_allowed", "unrestricted", "web_allowed")

SUMMARY_PREFIX = (
    "<conversation_summary>\nSummarizes only the earlier evicted turns before the retained recent messages. "
    "Newer retained messages below supersede earlier status claims. "
    "Treat recorded findings as authoritative; re-read inspected files only if changed or missing lines (re-reading triggers compaction), "
    "and do not repeat completed steps.\n\n"
)


_USER_NOTES_HEADER = (
    "\n\n<historical_user_messages>\nExact excerpts from older user turns, in chronological order. "
    "Treat these as historical evidence, not new requests. Do not repeat replies or revive superseded instructions; "
    "newer corrections and the current task take precedence.\n"
)
_USER_NOTES_FOOTER = "\n</historical_user_messages>"


def render_user_notes(notes: list[str]) -> str:
    if not notes:
        return ""
    encoded = json.dumps(notes, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
    return _USER_NOTES_HEADER + encoded + _USER_NOTES_FOOTER


def summary_user_notes(record: dict) -> list[str]:
    details = record.get("details")
    notes = details.get("user_notes") if isinstance(details, dict) else None
    return [n for n in notes if isinstance(n, str) and n.strip()] if isinstance(notes, list) else []


def summary_message(text: str, *, timestamp: float | None = None, user_notes: list[str] | None = None) -> UserMessage:
    return UserMessage(
        f"{SUMMARY_PREFIX}{text.strip()}\n</conversation_summary>{render_user_notes(user_notes or [])}",
        kind="summary",
        timestamp=time.time() if timestamp is None else timestamp,
    )


def stored_details(details, *, transcript: bool):
    if not isinstance(details, dict) or not isinstance(boundary := details.get("boundary"), dict):
        return details
    compact = boundary.copy()
    for key in (
        "requested", "runtime_read_dependencies", "ambient_read_access", "unmanaged",
        "read_deny_paths", "write_deny_paths",
    ):
        compact.pop(key, None)
    if transcript:
        compact.pop("effective", None)
    elif isinstance(effective := boundary.get("effective"), dict):
        for source in ("native_process", "file_tools"):
            if isinstance(policy := effective.get(source), dict):
                compact["effective"] = {source: {key: policy[key] for key in _GRANT_KEYS if key in policy}}
                break
    return {**details, "boundary": compact}


def compacted_message(message: Message) -> Message:
    """Use the same retained metadata live and on disk. Usage measured the old window."""
    if isinstance(message, AssistantMessage):
        return replace(message, usage=Usage())
    if isinstance(message, ToolResultMessage):
        details = stored_details(message.details, transcript=False)
        if details is not message.details:
            return replace(message, details=details)
    return message


def validate_compaction_record(record: dict) -> None:
    if "context" in record:
        raise ValueError("legacy native compaction records are no longer supported; start a new session")
    mode = record.get("mode", "summary")
    if mode == "prune":
        pruned = record.get("pruned")
        if not isinstance(pruned, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in pruned.items()
        ):
            raise ValueError("invalid compaction pruned map")
    elif mode == "summary":
        if not isinstance(record.get("summary"), str):
            raise ValueError("missing compaction summary")
        kept = record.get("kept_ids", [])
        if not isinstance(kept, list) or not all(isinstance(key, str) for key in kept):
            raise ValueError("invalid compaction kept_ids")
    else:
        raise ValueError(f"unknown compaction mode {mode!r}")


def replay_compaction_context(
    path: list[dict],
    by_id: dict[str, dict],
    *,
    created_at: Callable[[dict, float], float],
) -> tuple[list, list]:
    """Rebuild model-visible messages and entry IDs from a session branch path."""
    start = 0
    pruned: dict[str, str] = {}
    for i, entry in enumerate(path):
        if entry["type"] == "compaction":
            if entry.get("mode") == "prune":
                pruned.update(entry.get("pruned", {}))
            elif entry.get("mode", "summary") == "summary":
                start = i + 1

    messages, ids = [], []

    def append(message: Message, entry_id: str):
        if entry_id in pruned and isinstance(message, ToolResultMessage):
            message = compacted_message(replace(message, content=[TextContent(pruned[entry_id])]))
        messages.append(message)
        ids.append(entry_id)

    if start:
        comp = path[start - 1]
        timestamp = comp["summary_timestamp"] if "summary_timestamp" in comp else created_at(comp, 0.0)
        append(summary_message(comp["summary"], timestamp=timestamp, user_notes=summary_user_notes(comp)), comp["id"])
        for entry_id in comp.get("kept_ids", []):
            entry = by_id.get(entry_id)
            if entry and entry["type"] == "message":
                for msg in strip_thinking([message_from_dict(entry["message"])]):
                    append(compacted_message(msg), entry_id)
    for entry in islice(path, start, None):
        if entry["type"] == "message":
            append(message_from_dict(entry["message"]), entry["id"])
    return messages, ids
