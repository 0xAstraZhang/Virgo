"""Bounded tool output backed by private Broker records and opaque output IDs.

Children receive a pipe, never the private spool descriptor or filesystem path.
"""

from __future__ import annotations

import codecs
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from ..ai.types import TextContent
from ..i18n import Translator
from ..output_store import OutputRecord, leading_utf8_continuations, private_output_store

MAX_LINES = 2000
MAX_BYTES = 50 * 1024


@dataclass(frozen=True)
class CommandOutput:
    text: str
    path: OutputRecord | Path | None = None
    truncated: bool = False
    total_bytes: int = 0
    boundary: dict | None = None


def _encode(text: str) -> bytes:
    return text.encode("utf-8", errors="replace")


def _cut_bytes(text: str, max_bytes: int, from_end: bool) -> str:
    data = _encode(text)
    if len(data) <= max_bytes:
        return text
    data = data[-max_bytes:] if from_end else data[:max_bytes]
    return data.decode("utf-8", errors="ignore")


def _preview(text: str, max_lines: int, max_bytes: int, *, tail: bool) -> tuple[str, bool]:
    # Every character encodes to at least one byte. Keep a lookahead character
    # to distinguish an exact fit from a byte cut, including a split CRLF.
    window = text
    if max_bytes > 0 and max_lines > 0 and len(text) > max_bytes:
        width = max_bytes + 1
        window = text[-width:] if tail else text[:width]
    lines = window.splitlines(keepends=True)
    if len(lines) > max_lines:
        window = "".join(lines[-max_lines:] if tail else lines[:max_lines])
    data = _encode(window)
    if len(data) <= max_bytes:
        return window, len(window) < len(text) or len(lines) > max_lines
    if tail:
        shown = data[-max_bytes:].decode("utf-8", errors="ignore")
        newline = shown.find("\n")
        return (shown[newline + 1:] if 0 <= newline < len(shown) - 1 else shown), True
    shown = data[:max_bytes].decode("utf-8", errors="ignore")
    return shown[:shown.rfind("\n") + 1] or shown, True


def truncate_head(text: str, max_lines: int = MAX_LINES, max_bytes: int = MAX_BYTES) -> tuple[str, bool]:
    return _preview(text, max_lines, max_bytes, tail=False)


def truncate_tail(text: str, max_lines: int = MAX_LINES, max_bytes: int = MAX_BYTES) -> tuple[str, bool]:
    return _preview(text, max_lines, max_bytes, tail=True)


_BLOCK_SIZE = 64 * 1024
_LINE_BREAKS = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"


def _blocks(data):
    for start in range(0, len(data), _BLOCK_SIZE):
        yield data[start:start + _BLOCK_SIZE]


def _line_window(blocks, start_line: int, width: int) -> tuple[int, str]:
    """Count splitlines across chunks and retain at most width characters from start_line."""
    total = 0
    previous = ""
    window = []
    for block in blocks:
        # A continued line or a split CRLF belongs to the previous block's last row.
        first = total + 1
        if previous and (previous not in _LINE_BREAKS or previous == "\r" and block.startswith("\n")):
            first -= 1
        # Most logs use LF or CRLF. Count those without allocating skipped rows.
        if any(char in block for char in _LINE_BREAKS[2:]):
            count = len(block.splitlines())
        else:
            count = block.count("\n") + (block[-1] not in "\r\n")
            if "\r" in block:
                count += block.count("\r") - block.count("\r\n")
        total = first + count - 1
        if width and start_line <= total:
            section = block if start_line <= first else "".join(block.splitlines(keepends=True)[start_line - first:])
            window.append(section[:width])
            width -= len(window[-1])
        previous = block[-1]
    return total, "".join(window)


def file_line_window(raw: bytes, offset: int) -> tuple[int, list[str]]:
    """Number rows from one byte snapshot, keeping a bounded page of decoded text."""
    if len(raw) <= _BLOCK_SIZE:
        lines = raw.decode("utf-8", errors="replace").splitlines(keepends=True)
        return len(lines), lines[offset - 1:]
    blocks = codecs.iterdecode(_blocks(raw), "utf-8", errors="replace")
    total, page = _line_window(blocks, offset, MAX_BYTES + 1)
    return total, page.splitlines(keepends=True)


def save_output(text: str, cwd: Path, prefix: str, *, execution_context=None) -> OutputRecord:
    record, stream = open_output(cwd, prefix, execution_context=execution_context)
    try:
        with stream:
            for block in _blocks(text):
                stream.write(_encode(block))
    except BaseException:
        record.unlink(missing_ok=True)
        raise
    return record


def bound(text: str, cwd: Path, prefix: str, keep: str = "head", *, max_bytes: int = MAX_BYTES,
          execution_context=None) -> CommandOutput:
    """Bound in-memory text, spilling the full text to private storage when it is cut."""
    shown, cut = (truncate_tail if keep == "tail" else truncate_head)(text, max_bytes=max_bytes)
    record = save_output(text, cwd, prefix, execution_context=execution_context) if cut else None
    size = len(text) if text.isascii() else sum(len(_encode(block)) for block in _blocks(text))
    return CommandOutput(shown, record, cut, size)


def exceeds_budget(text: str) -> bool:
    return len(text) > MAX_BYTES or len(_encode(text)) > MAX_BYTES or len(text.splitlines()) > MAX_LINES


def budget(text: str, cwd: Path, prefix: str, keep: str = "head", *, t=None, execution_context=None) -> str:
    """Fit both the preview and its private output ID within the byte and line limits."""
    if not exceeds_budget(text):
        return text
    record = save_output(text, cwd, prefix, execution_context=execution_context)
    t = t or Translator()
    total, _ = _line_window(_blocks(text), 1, 0)
    where = t("tools.output.last" if keep == "tail" else "tools.output.first")

    def render(shown: str, count: int) -> str:
        return t("tools.output.budget", shown=shown, where=where, count=count, total=total, path=record)

    # Reserve space for the largest possible count, the separators and the actual ID.
    notice = render("", min(total, MAX_LINES))
    truncate = truncate_tail if keep == "tail" else truncate_head
    shown, _ = truncate(text, max_lines=MAX_LINES - len(notice.splitlines()),
                        max_bytes=MAX_BYTES - len(_encode(notice)))
    return render(shown, len(shown.splitlines()))


def open_output(cwd: Path, prefix: str, *, execution_context=None):
    if execution_context is not None:
        return execution_context.open_output(cwd, prefix)
    return private_output_store().create(prefix)


def read_output(record: OutputRecord, *, max_bytes: int = MAX_BYTES, max_lines: int = MAX_LINES,
                execution_context=None) -> CommandOutput:
    store = execution_context.outputs if execution_context is not None else record.store
    data, total, start = store.read(record, limit=max_bytes, tail=True)
    # Don't render the continuation bytes of a UTF-8 character cut by the seek.
    if start:
        data = data[leading_utf8_continuations(data, len(data)):]
    text, cut = truncate_tail(
        data.decode("utf-8", errors="replace"), max_bytes=max_bytes, max_lines=max_lines
    )
    return CommandOutput(text, record, start > 0 or cut, total)


def display_output(output: CommandOutput, *, max_bytes: int = MAX_BYTES, reserved_bytes: int = 0, t=None) -> str:
    """Render within the total preview budget, allowing for caller-supplied text."""
    t = t or Translator()
    available = max(0, max_bytes - reserved_bytes)
    text = output.text.rstrip() or t("tools.output.empty")
    if not output.truncated and len(_encode(text)) <= available:
        return text
    header = t(
        "tools.output.truncated",
        max_lines=MAX_LINES,
        max_kb=str(max_bytes / 1024).removesuffix(".0"),
        total=output.total_bytes,
        path=output.path,
    )
    # Include the pointer in the budget so the harness won't truncate the tail again.
    body_bytes = available - len(_encode(header))
    if body_bytes <= 0:
        return _encode(header)[:available].decode("utf-8", errors="ignore")
    text, _ = truncate_tail(text, max_bytes=body_bytes)
    return header + text


MAX_OUTPUT_CONTEXT = 20
MAX_OUTPUT_MATCHES = 500
DEFAULT_OUTPUT_MATCHES = 100
_SEARCH_LINE_CHARS = 500
_SCAN_CHUNK_BYTES = 64 * 1024
_MAX_SCAN_LINE_BYTES = 1024 * 1024


def search_excerpt(line: str, match: re.Match | None = None, *, max_bytes: int | None = None) -> str:
    """Keep the first hit and nearby text visible within a bounded line excerpt."""
    width = min(len(line), _SEARCH_LINE_CHARS)
    hit_start, hit_end = match.span() if match is not None else (0, 0)
    hit_width = min(hit_end - hit_start, width)
    while True:
        padding = (width - hit_width) // 2
        start = min(len(line) - width, max(0, hit_start - padding))
        end = start + width
        text = ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")
        if max_bytes is None or (size := len(_encode(text))) <= max_bytes:
            return text
        if width == hit_width:
            # A tiny page can fit the hit even when its ellipses would crowd it out.
            return _cut_bytes(line[hit_start:hit_start + hit_width], max_bytes, from_end=False)
        width = max(hit_width, min(width - 1, width * max_bytes // size))


def _limit_label(byte_limit: int) -> str:
    return (
        f"{byte_limit // 1024}KB"
        if byte_limit >= 1024 and byte_limit % 1024 == 0
        else f"{byte_limit} bytes"
    )


def _iter_bounded_lines(stream, start_line: int):
    """Yield whole lines or the byte range of a line too wide for regex search."""
    lineno = start_line - 1
    end = stream.tell()
    while True:
        start = end
        raw = stream.readline(_MAX_SCAN_LINE_BYTES + 1)
        if not raw:
            break
        lineno += 1
        end += len(raw)
        if len(raw) > _MAX_SCAN_LINE_BYTES:
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(_SCAN_CHUNK_BYTES)
                end += len(raw)
            yield lineno, None, start, end
        else:
            yield lineno, raw.decode("utf-8", errors="replace").rstrip("\r\n"), start, end


def _search_output(
    store,
    record: OutputRecord,
    *,
    pattern: str,
    fixed_strings: bool,
    ignore_case: bool,
    context_lines: int,
    max_matches: int,
    start_line: int,
    byte_limit: int,
    ctx,
):
    from ..agent import ToolResult

    flags = re.IGNORECASE if ignore_case else 0
    compiled = re.escape(pattern) if fixed_strings else pattern
    try:
        rx = re.compile(compiled, flags)
    except re.error as error:
        return ToolResult.error(ctx.t("tools.fs.regex", error=error))

    footer_reserve = len(
        _encode(
            ctx.t("tools.read_output.search_more", count=max_matches, line=999_999_999, next_line=1_000_000_000)
        )
    ) + 2
    body_budget = byte_limit - footer_reserve if byte_limit > footer_reserve else byte_limit

    out: list[str] = []
    out_bytes = 0
    matches = 0
    last_emitted = 0
    before: deque[tuple[int, str]] = deque(maxlen=context_lines)
    after_remaining = 0
    truncated = False
    stop_line = start_line

    def try_emit(lineno: int, sep: str, text: str) -> bool:
        nonlocal out_bytes, last_emitted
        if lineno <= last_emitted:
            return True
        row = f"{lineno}{sep}{text}"
        if out and context_lines and lineno > last_emitted + 1:
            row = "--\n" + row
        size = len(_encode(row)) + bool(out)
        if out and out_bytes + size > body_budget:
            return False
        if size > body_budget:
            row = _cut_bytes(row, max(1, body_budget), from_end=False)
            size = len(_encode(row))
        out.append(row)
        out_bytes += size
        last_emitted = lineno
        return True

    with store.open_read(record) as (raw_stream, total_bytes):
        try:
            _skip_to_line(raw_stream, start_line, ctx.signal)
        except InterruptedError:
            return ToolResult.error(ctx.t("tools.read_output.cancelled"), details={"cancelled": True})
        for lineno, line, start, end in _iter_bounded_lines(raw_stream, start_line):
            if lineno % 4096 == 0 and ctx.signal.is_set():
                return ToolResult.error(ctx.t("tools.read_output.cancelled"), details={"cancelled": True})
            if line is None:
                more = lineno + 1 if end < total_bytes else None
                notice = ctx.t("tools.read_output.search_gap", line=lineno, start=start, end=end)
                if more is not None:
                    notice += f" line_offset={more}"
                if out and out_bytes + 1 + len(_encode(notice)) > byte_limit:
                    truncated = True
                    stop_line = lineno - 1
                    break
                out.append(notice)
                return ToolResult.text("\n".join(out), details={
                    "output_id": record.id, "mode": "search", "matches": matches, "total_bytes": total_bytes,
                    "truncated": True, "unsearched_bytes": [start, end], "next_line_offset": more,
                })
            match = rx.search(line)
            if match is not None:
                if matches >= max_matches:
                    truncated = True
                    stop_line = lineno - 1
                    break
                for prev_no, prev_text in before:
                    if not try_emit(prev_no, "-", prev_text):
                        truncated = True
                        stop_line = prev_no - 1
                        break
                if truncated:
                    break
                before.clear()
                row_budget = max(0, body_budget - len(str(lineno)) - 1)
                if not try_emit(lineno, ":", search_excerpt(line, match, max_bytes=row_budget)):
                    truncated = True
                    stop_line = lineno - 1
                    break
                matches += 1
                after_remaining = context_lines
                stop_line = lineno
            elif after_remaining > 0:
                if not try_emit(lineno, "-", search_excerpt(line)):
                    truncated = True
                    stop_line = lineno - 1
                    break
                after_remaining -= 1
                stop_line = lineno
            elif context_lines > 0:
                before.append((lineno, search_excerpt(line)))

    if truncated:
        next_line = max(start_line, stop_line + 1)
        notice = ctx.t("tools.read_output.search_more", count=matches, line=stop_line, next_line=next_line)
        out.append(notice)
    else:
        next_line = None
    return ToolResult.text(
        "\n".join(out) or ctx.t("tools.fs.no_matches"),
        details={
            "output_id": record.id,
            "mode": "search",
            "matches": matches,
            "total_bytes": total_bytes,
            "truncated": truncated,
            "next_line_offset": next_line,
        },
    )


def _skip_to_line(stream, start_line: int, signal) -> tuple[bool, int]:
    """Advance ``stream`` to 1-based ``start_line`` in bounded chunks; return (reached, total_lines_if_eof)."""
    if start_line <= 1:
        return True, 0
    needed = start_line - 1
    seen = 0
    last_byte = b""
    chunks = 0
    while True:
        chunks += 1
        if chunks % 64 == 0 and signal.is_set():
            raise InterruptedError
        chunk = stream.read(_SCAN_CHUNK_BYTES)
        if not chunk:
            total = seen + (1 if last_byte and last_byte != b"\n" else 0)
            return False, total
        last_byte = chunk[-1:]
        count = chunk.count(b"\n")
        reached = min(needed, seen + count)
        if reached // 4096 != seen // 4096 and signal.is_set():
            raise InterruptedError
        if reached == needed:
            remaining = chunk.split(b"\n", needed - seen)[-1]
            stream.seek(-len(remaining), 1)
            return True, 0
        seen += count


def _read_output_lines(
    store,
    record: OutputRecord,
    *,
    start_line: int,
    max_lines: int,
    byte_limit: int,
    ctx,
):
    from ..agent import ToolResult

    def footer(end: int) -> str:
        return ctx.t("tools.read_output.lines_more", start=start_line, end=end, next_line=end + 1)

    chunk: list[str] = []
    size = 0
    with store.open_read(record) as (stream, total):
        details = {"output_id": record.id, "mode": "lines", "lines": [0, 0],
                   "next_line_offset": None, "total_bytes": total}
        if not total:
            return ToolResult.text(ctx.t("tools.output.empty"), details=details)
        try:
            reached, eof_total = _skip_to_line(stream, start_line, ctx.signal)
        except InterruptedError:
            return ToolResult.error(ctx.t("tools.read_output.cancelled"), details={"cancelled": True})
        position = stream.tell()
        if not reached or position >= total:
            total_lines = eof_total if not reached else start_line - 1
            return ToolResult.error(ctx.t("tools.fs.offset", offset=start_line, total=total_lines))

        has_more = False
        for number in range(start_line, start_line + max_lines):
            if (number - start_line) % 4096 == 0 and ctx.signal.is_set():
                return ToolResult.error(ctx.t("tools.read_output.cancelled"), details={"cancelled": True})
            raw = stream.readline(byte_limit + 1)
            if not raw:
                break
            more = position + len(raw) < total
            row = f"{number}|{raw.decode('utf-8', errors='replace')}"
            width = len(_encode(row))
            reserve = len(_encode(footer(number))) if more else 0
            if (more and not raw.endswith(b"\n")) or len(raw) > byte_limit or size + width + reserve > byte_limit:
                if chunk:
                    has_more = True
                    break
                return ToolResult.error(ctx.t("tools.read_output.long_line", line=number, limit=_limit_label(byte_limit)))
            chunk.append(row)
            size += width
            position += len(raw)
        else:
            has_more = position < total
    end = start_line + len(chunk) - 1
    text = "".join(chunk)
    if has_more:
        text += footer(end)
        details["next_line_offset"] = end + 1
    details["lines"] = [start_line, end]
    return ToolResult.text(text, details=details)


def _read_output_tail_lines(
    store,
    record: OutputRecord,
    *,
    line_limit: int,
    byte_limit: int,
    ctx,
):
    from ..agent import ToolResult

    with store.open_read(record) as (raw_stream, total_bytes):
        tail_start = max(0, total_bytes - byte_limit)
        lines_before = 0
        prev_byte_is_nl = True
        remaining = tail_start
        chunks = 0
        while remaining > 0:
            chunks += 1
            if chunks % 64 == 0 and ctx.signal.is_set():
                return ToolResult.error(ctx.t("tools.read_output.cancelled"), details={"cancelled": True})
            block = raw_stream.read(min(_SCAN_CHUNK_BYTES, remaining))
            if not block:
                break
            lines_before += block.count(b"\n")
            prev_byte_is_nl = block[-1:] == b"\n"
            remaining -= len(block)
        raw_window = raw_stream.read(total_bytes - tail_start)

    partial_first = tail_start > 0 and not prev_byte_is_nl
    if partial_first and raw_window:
        skip = leading_utf8_continuations(raw_window)
        if skip and skip < len(raw_window):
            raw_window = raw_window[skip:]

    window_lines = raw_window.decode("utf-8", errors="replace").splitlines(keepends=True)
    total_lines = lines_before + len(window_lines)
    start_idx = max(0, len(window_lines) - line_limit)
    selected: list[str] = []
    size = 0
    clipped_single = False
    for idx in range(len(window_lines) - 1, start_idx - 1, -1):
        lineno = lines_before + idx + 1
        raw_line = window_lines[idx]
        is_partial = partial_first and idx == 0
        needs_footer = lineno > 1 or is_partial
        footer = (
            ctx.t("tools.read_output.tail_lines", start=lineno, end=total_lines, total=total_lines)
            if needs_footer
            else ""
        )
        footer_bytes = len(_encode(footer))
        formatted = f"{lineno}|{raw_line}"
        line_bytes = len(_encode(formatted))
        if is_partial or size + line_bytes + footer_bytes > byte_limit:
            if selected:
                break
            available = byte_limit - footer_bytes
            if available <= 0:
                return ToolResult.error(
                    ctx.t("tools.read_output.long_line", line=lineno, limit=_limit_label(byte_limit))
                )
            prefix = f"{lineno}|…"
            prefix_bytes = len(_encode(prefix))
            if available > prefix_bytes:
                formatted = prefix + _cut_bytes(raw_line, available - prefix_bytes, from_end=True)
            else:
                formatted = _cut_bytes(formatted, available, from_end=True)
            line_bytes = len(_encode(formatted))
            clipped_single = True
        selected.append(formatted)
        size += line_bytes
        if clipped_single:
            break

    last_no = total_lines if selected else 0
    first_no = last_no - len(selected) + 1 if selected else 0
    text = "".join(reversed(selected)) or ctx.t("tools.output.empty")
    if first_no > 1 or clipped_single:
        text += ctx.t("tools.read_output.tail_lines", start=first_no, end=last_no, total=total_lines)
    return ToolResult.text(
        text,
        details={
            "output_id": record.id,
            "mode": "tail_lines",
            "lines": [first_no, last_no],
            "total_lines": total_lines,
            "total_bytes": total_bytes,
        },
    )


def make_read_output_tool(resolve_context):
    from ..agent import AgentTool, ToolResult
    from ..execution import FileAccessDenied

    def execute(arguments, context):
        access = resolve_context(context)
        try:
            record = access.outputs.lookup(arguments["output_id"])
            raw_limit = arguments.get("limit")
            raw_offset = arguments.get("offset")
            tail = bool(arguments.get("tail"))
            raw_line_offset = arguments.get("line_offset")
            raw_line_limit = arguments.get("line_limit")
            pattern = arguments.get("pattern")
            fixed_strings = bool(arguments.get("fixed_strings"))
            ignore_case = bool(arguments.get("ignore_case"))
            raw_context = arguments.get("context")
            raw_max_matches = arguments.get("max_matches")

            byte_limit = min(MAX_BYTES, max(1, MAX_BYTES if raw_limit is None else int(raw_limit)))

            if pattern is not None:
                if not isinstance(pattern, str) or not pattern:
                    return ToolResult.error(context.t("tools.read_output.empty_pattern"))
                if raw_offset is not None or tail or raw_line_limit is not None:
                    return ToolResult.error(context.t("tools.read_output.conflict_pattern"))
                start_line = 1 if raw_line_offset is None else max(1, int(raw_line_offset))
                ctxn = min(MAX_OUTPUT_CONTEXT, max(0, 0 if raw_context is None else int(raw_context)))
                max_matches = min(
                    MAX_OUTPUT_MATCHES,
                    max(1, DEFAULT_OUTPUT_MATCHES if raw_max_matches is None else int(raw_max_matches)),
                )
                return _search_output(
                    access.outputs,
                    record,
                    pattern=pattern,
                    fixed_strings=fixed_strings,
                    ignore_case=ignore_case,
                    context_lines=ctxn,
                    max_matches=max_matches,
                    start_line=start_line,
                    byte_limit=byte_limit,
                    ctx=context,
                )

            if fixed_strings or ignore_case or (raw_context is not None and int(raw_context) > 0) or raw_max_matches is not None:
                return ToolResult.error(context.t("tools.read_output.pattern_required"))
            if raw_offset is not None and (tail or raw_line_offset is not None or raw_line_limit is not None):
                return ToolResult.error(context.t("tools.read_output.conflict_offset"))
            if tail and raw_line_offset is not None:
                return ToolResult.error(context.t("tools.read_output.conflict_tail"))

            if tail and raw_line_limit is not None:
                line_limit = min(MAX_LINES, max(1, int(raw_line_limit)))
                return _read_output_tail_lines(
                    access.outputs, record, line_limit=line_limit, byte_limit=byte_limit, ctx=context
                )

            if raw_line_offset is not None or raw_line_limit is not None:
                start_line = 1 if raw_line_offset is None else max(1, int(raw_line_offset))
                line_limit = min(MAX_LINES, max(1, MAX_LINES if raw_line_limit is None else int(raw_line_limit)))
                return _read_output_lines(
                    access.outputs,
                    record,
                    start_line=start_line,
                    max_lines=line_limit,
                    byte_limit=byte_limit,
                    ctx=context,
                )

            offset = 0 if raw_offset is None else int(raw_offset)
            data, total, start = access.outputs.read(
                record, offset=offset, limit=byte_limit, tail=tail, align_utf8=True
            )
        except (FileAccessDenied, OSError, ValueError, TypeError) as error:
            return ToolResult.error(str(error))
        end = start + len(data)
        next_offset = end if end < total else None
        details = {"output_id": record.id, "offset": start, "next_offset": next_offset, "total_bytes": total}
        if tail:
            details["tail"] = True
        result = ToolResult.text(data.decode("utf-8", errors="replace"), details=details)
        if start or next_offset is not None:
            cursor = "null" if next_offset is None else str(next_offset)
            result.content.insert(0, TextContent(
                f"[read_output output_id={record.id} offset={start} end_offset={end} "
                f"total_bytes={total} next_offset={cursor}]"
            ))
        return result

    return AgentTool(
        name="read_output",
        label="Read output",
        execution_scope="broker",
        side_effect="read",
        description=(
            "Inspect a saved output_id from this session. Byte pages use offset (0-based) and limit. "
            "A partial byte page starts with its actual range [offset, end_offset), total_bytes and "
            "next_offset (null at EOF). Line pages use line_offset (1-based) and line_limit. "
            "tail=true returns the last bytes or lines. pattern searches lines and accepts line_offset and max_matches."
        ),
        parameters={
            "type": "object",
            "properties": {
                "output_id": {
                    "type": "string",
                    "description": "Opaque output_id from a background job or a saved tool result.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "0-based byte offset to start reading from.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_BYTES,
                    "description": "Byte budget for the body (default 50 KiB). A page can complete one UTF-8 character beyond a tiny limit.",
                },
                "tail": {
                    "type": "boolean",
                    "description": "Read from the end of the output (last limit bytes, or last line_limit lines).",
                },
                "line_offset": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "1-based line number to start reading or searching from.",
                },
                "line_limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_LINES,
                    "description": "Maximum number of lines to return.",
                },
                "pattern": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Search output lines with a Python regular expression (or literal string with fixed_strings=true).",
                },
                "fixed_strings": {
                    "type": "boolean",
                    "description": "Treat pattern as a literal string instead of a regular expression.",
                },
                "ignore_case": {
                    "type": "boolean",
                    "description": "Perform case-insensitive pattern matching.",
                },
                "context": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_OUTPUT_CONTEXT,
                    "description": "Lines of context before and after each match.",
                },
                "max_matches": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_OUTPUT_MATCHES,
                    "description": "Maximum number of matches to return when searching with pattern (default 100).",
                },
            },
            "required": ["output_id"],
            "additionalProperties": False,
        },
        execute=execute,
        i18n_key="tools.read_output",
    )
