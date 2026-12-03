"""Read a snapshot of saved output by LF-delimited lines."""

from __future__ import annotations

import codecs
import re
from collections import deque

from ..agent.types import AgentTool, ToolResult
from ..execution_types import FileAccessDenied
from ..i18n import english
from .output_text import MAX_BYTES, MAX_LINES, compile_search, search_excerpt


def _lines(stream, remaining, signal, *, search):
    """Read only the captured extent. A wide display line needs just its prefix and character count."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    parts = []
    length = 0
    last = ""
    while remaining and not signal.is_set():
        raw = stream.readline(min(remaining, 65536))
        if not raw:
            break
        remaining -= len(raw)
        newline = raw.endswith(b"\n")
        end = newline or not remaining
        part = decoder.decode(raw.removesuffix(b"\n"), final=end)
        if search:
            parts.append(part)
        elif length < 4000:
            parts.append(part[:4000 - length])
        length += len(part)
        last = part[-1:] or last
        if end:
            if newline and last == "\r":
                length -= 1
            line = "".join(parts)[:length]
            if len(line) < length:
                line += f" ... [+{length - len(line)} chars]"
            yield line
            parts.clear()
            length, last = 0, ""
            decoder.reset()


def _page(stream, size, args, signal):
    offset, limit = args.get("offset", 1), args.get("limit", 200)
    tail = args.get("tail", False)
    pattern = args.get("pattern")
    if tail and ("offset" in args or pattern is not None):
        raise ValueError(english("tools.read_output.conflict_tail"))
    if "ignore_case" in args and pattern is None:
        raise ValueError(english("tools.read_output.pattern_required"))
    if pattern is not None and not pattern:
        raise ValueError(english("tools.read_output.empty_pattern"))
    rx = compile_search(pattern, ignore_case=args.get("ignore_case")) if pattern is not None else None

    rows = deque()
    number = used = height = 0
    next_offset = None
    for number, line in enumerate(_lines(stream, size, signal, search=rx is not None), 1):
        if number < offset:
            continue
        if rx:
            match = rx.search(line)
            if not match:
                continue
            row = f"{number}:{search_excerpt(line, span=match.span())}"
        else:
            row = f"{number}|{line}"
        row_height = len((row + "\n").splitlines())
        if row_height >= MAX_LINES:
            # Keep a single LF record addressable even if terminal controls create many display lines.
            row = repr(row)[1:-1]
            row_height = 1
        width = len(row.encode()) + 1
        if not tail and (len(rows) == limit or used + width > MAX_BYTES + 1 or height + row_height > MAX_LINES):
            next_offset = number
            break
        rows.append((number, row, width, row_height))
        used += width
        height += row_height
        while used > MAX_BYTES + 1 or len(rows) > limit or height > MAX_LINES:
            _, _, width, row_height = rows.popleft()
            used -= width
            height -= row_height

    if signal.is_set():
        return ToolResult.error(english("tools.read_output.cancelled"), details={"cancelled": True})
    if not rows and offset > max(1, number):
        raise ValueError(english("tools.read_output.line_past_end", offset=offset, total=number))
    footer = ""
    if rows and (next_offset is not None or (tail and rows[0][0] > 1)):
        while rows:
            start, end = rows[0][0], rows[-1][0]
            footer = (english("tools.read_output.tail_lines", start=start, end=end, total=number) if tail else
                      english("tools.read_output.lines_more", start=start, end=end, next_line=next_offset))
            if used - 1 + len(footer.encode()) <= MAX_BYTES and height < MAX_LINES:
                break
            dropped, _, width, row_height = rows.popleft() if tail else rows.pop()
            used -= width
            height -= row_height
            if not tail:
                next_offset = dropped
    body = "\n".join(row for _, row, _, _ in rows)
    details = {"output_id": args["output_id"], "total_bytes": size, "next_offset": next_offset}
    if rx:
        details["matches"] = len(rows)
    return ToolResult.text((body or english("tools.fs.no_matches" if rx else "tools.read_output.empty")) + footer,
                           details=details)


def make_reader(resolve_context):
    def execute(args, ctx):
        try:
            store = resolve_context(ctx).outputs
            record = store.lookup(args["output_id"])
            with store.open_read(record) as (stream, size):
                return _page(stream, size, args, ctx.signal)
        except (FileAccessDenied, OSError, re.error, ValueError) as error:
            return ToolResult.error(str(error))

    return AgentTool.builtin(
        "read_output", execute,
        {
            "output_id": {"type": "string", "minLength": 1},
            "offset": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LINES, "default": 200},
            "tail": {"type": "boolean"},
            "pattern": {"type": "string", "minLength": 1},
            "ignore_case": {"type": "boolean"},
        },
        required=["output_id"], additional_properties=False, execution_scope="broker", side_effect="read",
    )
