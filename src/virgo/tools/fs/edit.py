"""Atomic exact-match text replacement for Broker-managed UTF-8 files."""

from __future__ import annotations

import difflib
from pathlib import Path

from ...agent.types import AgentTool, ToolContext, ToolResult
from ...execution import HostContext
from ...file_access import resolve_write_path
from ...i18n import english
from ._common import BOM, MAX_EDIT_BYTES, display_path, file_errors, get_file_lock, split_lines

_MAX_DIFF_CHARS = 256 * 1024


def _raw_offsets(raw: str, offsets: list[int]) -> list[int]:
    """Map sorted LF-normalized character offsets back to offsets in raw text."""
    if "\r\n" not in raw:
        return offsets
    mapped: list[int] = []
    removed = 0
    cr = raw.find("\r\n")
    for offset in offsets:
        while cr >= 0 and cr - removed < offset:
            removed += 1
            cr = raw.find("\r\n", cr + 2)
        mapped.append(offset + removed)
    return mapped


def _line_samples(content: str, needle: str, first: int, limit: int = 5) -> list[str]:
    lines: list[str] = []
    pos = first
    prev = 0
    line_no = 1
    while pos >= 0 and len(lines) < limit:
        line_no += content.count("\n", prev, pos)
        lines.append(str(line_no))
        prev = pos
        pos = content.find(needle, pos + len(needle))
    return lines


@file_errors
def _edit(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    old_string = args["old_string"]
    new_string = args["new_string"]
    replace_all = bool(args.get("replace_all", False))
    try:
        path = resolve_write_path(args["path"], ctx.cwd)
        name = display_path(path, Path(ctx.cwd).resolve())
        with get_file_lock()(path), access.open_mutation(path, create=False, max_read_bytes=MAX_EDIT_BYTES) as mutation:
            if not old_string:
                return ToolResult.error("old_string must be nonempty.")
            stream, _, commit = mutation
            raw = stream.read()
            text = raw.decode("utf-8-sig")
            content = text.replace("\r\n", "\n")
            old = old_string.replace("\r\n", "\n")
            new = new_string.replace("\r\n", "\n")

            first = content.find(old)
            if first < 0:
                return ToolResult.error(english("tools.fs.edit_not_found", path=name))

            if replace_all:
                spans: list[tuple[int, int]] = []
                pos = first
                while pos >= 0:
                    spans.append((pos, pos + len(old)))
                    pos = content.find(old, pos + len(old))
            else:
                if content.find(old, first + 1) >= 0:
                    count = content.count(old)
                    if count > 1:
                        sample = _line_samples(content, old, first)
                        lines = ", ".join(sample) + (", ..." if count > len(sample) else "")
                        return ToolResult.error(english("tools.fs.edit_multiple", path=name, count=count, lines=lines))
                    line = content.count("\n", 0, first) + 1
                    return ToolResult.error(english("tools.fs.edit_ambiguous", path=name, line=line))
                spans = [(first, first + len(old))]

            if old == new:
                return ToolResult.error(english("tools.fs.edit_unchanged"))

            raw_bounds = _raw_offsets(text, [pos for start, end in spans for pos in (start, end)])
            pieces: list[str] = []
            prev = 0
            for i in range(0, len(raw_bounds), 2):
                raw_start, raw_end = raw_bounds[i], raw_bounds[i + 1]
                replacement = new
                if "\n" in replacement:
                    newline = text.find("\n", raw_start)
                    if newline < 0:
                        newline = text.rfind("\n", 0, raw_start)
                    if newline > 0 and text[newline - 1] == "\r":
                        replacement = replacement.replace("\n", "\r\n")
                pieces.append(text[prev:raw_start])
                pieces.append(replacement)
                prev = raw_end
            pieces.append(text[prev:])
            result = "".join(pieces)

            if result == text:
                return ToolResult.error(english("tools.fs.edit_unchanged"))

            stream.seek(0)
            stream.truncate()
            if raw.startswith(BOM.encode()):
                stream.write(BOM.encode())
            stream.write(result.encode())
            commit()
    except IsADirectoryError:
        return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
    except FileNotFoundError:
        return ToolResult.error(english("tools.fs.file_missing", path=args["path"]))
    except UnicodeDecodeError:
        return ToolResult.error(english("tools.fs.invalid_utf8", path=args["path"]))
    except ValueError as error:
        return ToolResult.error(str(error))

    count = len(spans)
    diff = ""
    if max(len(text), len(result)) <= _MAX_DIFF_CHARS:
        diff = "\n".join(
            difflib.unified_diff(split_lines(text), split_lines(result), fromfile=name, tofile=name, lineterm="")
        )[:20000]
    if count == 1:
        start, end = spans[0]
        first_line = content.count("\n", 0, start) + 1
        last_line = content.count("\n", 0, max(start, end - 1)) + 1
        where = f"line {first_line}" if first_line == last_line else f"lines {first_line}-{last_line}"
        receipt = f"Edited {name} (1 replacement, {where})."
    else:
        receipt = f"Edited {name} ({count} replacements)."
    return ToolResult.text(receipt, details={"path": str(path), "replacements": count, "diff": diff})


EDIT = AgentTool.builtin(
    "edit", _edit,
    {
        "path": {"type": "string", "minLength": 1},
        "old_string": {"type": "string", "minLength": 1},
        "new_string": {"type": "string"},
        "replace_all": {"type": "boolean"},
    },
    required=["path", "old_string", "new_string"], additional_properties=False, execution_scope="file",
)
