"""Atomic line edits addressed by anchors from read or grep."""

from __future__ import annotations

import difflib
from pathlib import Path

from ...agent.types import AgentTool, ToolContext, ToolResult
from ...execution import HostContext
from ...file_access import resolve_write_path
from ...i18n import english
from ._common import (
    BOM,
    MAX_EDIT_BYTES,
    display_path,
    file_errors,
    format_hashline,
    get_file_lock,
    line_hash,
    parse_anchor,
    split_lines,
)


def _resolve(anchor, lines, index):
    try:
        number, tag = parse_anchor(anchor)
    except ValueError as error:
        raise ValueError(f"edits[{index}]: {error}") from error
    if number <= len(lines) and line_hash(lines[number - 1]) == tag:
        return number
    # For a position far past EOF, show the nearest available lines.
    center = number if number <= len(lines) + 5 else len(lines) + 1
    context = "\n".join(format_hashline(i, lines[i - 1])
                        for i in range(max(1, center - 5), min(len(lines), center + 5) + 1))
    raise ValueError(f"edits[{index}]: stale anchor {anchor!r}. Current lines:\n{context or '(empty file)'}")


def _changes(edits, lines):
    changes = []
    for index, edit in enumerate(edits):
        insert = "after" in edit
        if insert == ("start" in edit) or (insert and "end" in edit):
            raise ValueError(f"edits[{index}]: use start with optional end, or after.")
        if insert:
            start = end = 0 if edit["after"].strip() == "0" else _resolve(edit["after"], lines, index)
        else:
            start = _resolve(edit["start"], lines, index)
            end = _resolve(edit["end"], lines, index) if "end" in edit else start
            if end < start:
                raise ValueError(f"edits[{index}]: end precedes start.")
        changes.append((start, end, insert, split_lines(edit["content"])))
    changes.sort(key=lambda change: change[0])
    if any(right[0] <= left[1] for left, right in zip(changes, changes[1:], strict=False)):
        raise ValueError(english("tools.fs.edit_overlap"))
    return changes


@file_errors
def _edit(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        path = resolve_write_path(args["path"], ctx.cwd)
        with get_file_lock()(path), access.open_mutation(path, create=False, max_read_bytes=MAX_EDIT_BYTES) as mutation:
            stream, _, commit = mutation
            raw = stream.read()
            text = raw.decode("utf-8-sig")
            original = split_lines(text)
            changes = _changes(args["edits"], original)
            updated = original.copy()
            added = removed = 0
            for start, end, insert, replacement in reversed(changes):
                first = start if insert else start - 1
                updated[first:end] = replacement
                added += len(replacement)
                removed += end - first
            eol = "\r\n" if "\r\n" in text else "\n"
            result = eol.join(updated)
            if updated and (text.endswith("\n") or not raw):
                result += eol
            if result == text:
                return ToolResult.error(english("tools.fs.edit_unchanged"))
            stream.seek(0)
            stream.truncate()
            if raw.startswith(BOM.encode()):
                stream.write(BOM.encode())
            stream.write(result.encode())
            commit()
    except UnicodeDecodeError:
        return ToolResult.error(english("tools.fs.invalid_utf8", path=args["path"]))
    except ValueError as error:
        return ToolResult.error(str(error))

    name = display_path(path, Path(ctx.cwd).resolve())
    diff = difflib.unified_diff(original, updated, fromfile=name, tofile=name, lineterm="")
    return ToolResult.text(f"Edited {name} ({len(changes)} edit(s), +{added}/-{removed} lines).",
                           details={"path": str(path), "diff": "\n".join(diff)[:20000]})


EDIT = AgentTool.builtin(
    "edit", _edit,
    {
        "path": {"type": "string", "minLength": 1},
        "edits": {
            "type": "array", "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "start": {"type": "string", "minLength": 4},
                    "end": {"type": "string", "minLength": 4},
                    "after": {"type": "string", "minLength": 1},
                    "content": {"type": "string"},
                },
                "required": ["content"],
                "additionalProperties": False,
            },
        },
    },
    required=["path", "edits"], additional_properties=False, execution_scope="file",
)
