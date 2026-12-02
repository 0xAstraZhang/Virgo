"""Read a page or search a saved Broker output using the calling runtime's store."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..agent import AgentTool, ToolContext, ToolResult
from ..ai.types import TextContent
from ..execution import FileAccessDenied
from ..i18n import english
from ..output_store import OutputRecord, OutputStore, leading_utf8_continuations
from .output_text import (
    DEFAULT_OUTPUT_MATCHES,
    MAX_BYTES,
    MAX_LINES,
    MAX_OUTPUT_CONTEXT,
    MAX_OUTPUT_MATCHES,
    SearchContext,
    _cut_bytes,
    _encode,
    compile_search,
    visible_byte_window,
)

_SCAN_CHUNK_BYTES = 64 * 1024
_MAX_SCAN_LINE_BYTES = 1024 * 1024
_TAIL_EXACT_COUNT_MAX_BYTES = 64 * 1024 * 1024


class _ScanCancelled(InterruptedError):
    pass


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


def _scan_chunks(stream, signal, remaining: int | None = None):
    """Scan a prefix in bounded reads, checking cancellation even on files with no newlines."""
    chunks = 0
    while remaining is None or remaining > 0:
        chunks += 1
        if chunks % 64 == 0 and signal.is_set():
            raise _ScanCancelled
        block = stream.read(_SCAN_CHUNK_BYTES if remaining is None else min(_SCAN_CHUNK_BYTES, remaining))
        if not block:
            return
        yield block
        if remaining is not None:
            remaining -= len(block)


def _skip_to_line(stream, start_line: int, signal) -> tuple[bool, int]:
    """Seek to the requested line, returning the line count when it lies beyond EOF."""
    if start_line <= 1:
        return True, 0
    needed = start_line - 1
    seen = 0
    last_byte = b""
    try:
        for chunk in _scan_chunks(stream, signal):
            last_byte = chunk[-1:]
            reached = min(needed, seen + chunk.count(b"\n"))
            if reached // 4096 != seen // 4096 and signal.is_set():
                raise InterruptedError
            if reached == needed:
                remaining = chunk.split(b"\n", needed - seen)[-1]
                stream.seek(-len(remaining), 1)
                return True, 0
            seen = reached
    except InterruptedError as error:
        raise _ScanCancelled from error
    return False, seen + int(bool(last_byte) and last_byte != b"\n")


@dataclass(frozen=True)
class _SavedOutput:
    store: OutputStore
    record: OutputRecord
    ctx: ToolContext
    byte_limit: int

    def long_line_error(self, number, offset):
        return ToolResult.error(english("tools.read_output.long_line", line=number, limit=_limit_label(self.byte_limit), offset=offset))

    def search(self, pattern, *, fixed_strings, ignore_case, context_lines, max_matches, start_line):
        try:
            rx = compile_search(pattern, fixed_strings=fixed_strings, ignore_case=ignore_case)
        except re.error as error:
            return ToolResult.error(english("tools.fs.regex", error=error))

        footer_reserve = len(
            _encode(
                english("tools.read_output.search_more", count=max_matches, line=999_999_999, next_line=1_000_000_000)
            )
        ) + 2
        body_budget = self.byte_limit - footer_reserve if self.byte_limit > footer_reserve else self.byte_limit

        out: list[str] = []
        out_bytes = 0
        matches = 0
        last_emitted = 0
        context = SearchContext(context_lines)
        next_line = None
        gap = None

        def try_emit(lineno: int, sep: str, text: str) -> bool:
            nonlocal out_bytes, last_emitted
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

        with self.store.open_read(self.record) as (raw_stream, total_bytes):
            _skip_to_line(raw_stream, start_line, self.ctx.signal)
            for lineno, line, start, end in _iter_bounded_lines(raw_stream, start_line):
                if lineno % 4096 == 0 and self.ctx.signal.is_set():
                    raise _ScanCancelled
                if line is None:
                    more = lineno + 1 if end < total_bytes else None
                    notice = english("tools.read_output.search_gap", line=lineno, start=start, end=end)
                    if more is not None:
                        notice += f" line_offset={more}"
                    if out and out_bytes + 1 + len(_encode(notice)) > self.byte_limit:
                        next_line = lineno
                        break
                    out.append(notice)
                    gap = [start, end]
                    next_line = more
                    break
                match = rx.search(line)
                if match is not None and matches >= max_matches:
                    next_line = lineno
                    break
                if match is None and not context_lines:
                    continue
                row_budget = max(0, body_budget - len(str(lineno)) - 1) if match else None
                for number, separator, excerpt in context.rows(lineno, line, match, max_bytes=row_budget):
                    if not try_emit(number, separator, excerpt):
                        next_line = number
                        break
                if next_line is not None:
                    break
                if match is not None:
                    matches += 1

        if next_line is not None and gap is None:
            out.append(english("tools.read_output.search_more", count=matches, line=next_line - 1, next_line=next_line))
        return ToolResult.text(
            "\n".join(out) or english("tools.fs.no_matches"),
            details={
                "output_id": self.record.id,
                "mode": "search",
                "matches": matches,
                "total_bytes": total_bytes,
                "truncated": next_line is not None or gap is not None,
                **({"unsearched_bytes": gap} if gap is not None else {}),
                "next_line_offset": next_line,
            },
        )

    def lines(self, start_line: int, max_lines: int):
        def footer(end: int) -> str:
            return english("tools.read_output.lines_more", start=start_line, end=end, next_line=end + 1)

        chunk: list[str] = []
        size = shown_lines = 0
        with self.store.open_read(self.record) as (stream, total):
            details = {"output_id": self.record.id, "mode": "lines", "lines": [0, 0],
                       "next_line_offset": None, "total_bytes": total}
            if not total:
                return ToolResult.text(english("tools.output.empty"), details=details)
            reached, eof_total = _skip_to_line(stream, start_line, self.ctx.signal)
            position = stream.tell()
            if not reached or position >= total:
                total_lines = eof_total if not reached else start_line - 1
                return ToolResult.error(english("tools.fs.offset", offset=start_line, total=total_lines))

            has_more = False
            for number in range(start_line, start_line + max_lines):
                if (number - start_line) % 4096 == 0 and self.ctx.signal.is_set():
                    raise _ScanCancelled
                raw = stream.readline(self.byte_limit + 1)
                if not raw:
                    break
                more = position + len(raw) < total
                row = f"{number}|{raw.decode('utf-8', errors='replace')}"
                width = len(_encode(row))
                notice = footer(number) if more else ""
                row_lines = len(row.splitlines())
                fits = (size + width + len(_encode(notice)) <= self.byte_limit
                        and shown_lines + row_lines + len(notice.splitlines()) <= MAX_LINES)
                partial_line = more and not raw.endswith(b"\n")
                if partial_line or not fits:
                    if chunk:
                        has_more = True
                        break
                    return self.long_line_error(number, position)
                chunk.append(row)
                size += width
                shown_lines += row_lines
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

    def tail_lines(self, line_limit: int):
        with self.store.open_read(self.record) as (raw_stream, total_bytes):
            tail_start = max(0, total_bytes - self.byte_limit)
            exact_lines = total_bytes <= _TAIL_EXACT_COUNT_MAX_BYTES
            lines_before: int | None = 0 if exact_lines else None
            prev_byte_is_nl = True
            if exact_lines:
                for block in _scan_chunks(raw_stream, self.ctx.signal, tail_start):
                    lines_before += block.count(b"\n")
                    prev_byte_is_nl = block.endswith(b"\n")
            elif tail_start > 0:
                raw_stream.seek(tail_start - 1)
                prev_byte_is_nl = raw_stream.read(1) == b"\n"
            raw_window = raw_stream.read(total_bytes - tail_start)

        partial_first = tail_start > 0 and not prev_byte_is_nl
        if partial_first and raw_window:
            skip = leading_utf8_continuations(raw_window)
            if skip and skip < len(raw_window):
                raw_window = raw_window[skip:]

        window_lines = raw_window.decode("utf-8", errors="replace").splitlines(keepends=True)
        if not exact_lines:
            if partial_first and len(window_lines) > 1:
                window_lines = window_lines[1:]
                partial_first = False
            start_idx = max(0, len(window_lines) - line_limit)
            selected: list[str] = []
            size = 0
            for idx in range(len(window_lines) - 1, start_idx - 1, -1):
                raw_line = window_lines[idx]
                footer = english("tools.read_output.tail_lines_partial", count=len(selected) + 1, total_bytes=total_bytes)
                footer_bytes = len(_encode(footer))
                line_bytes = len(_encode(raw_line))
                if (size + line_bytes + footer_bytes > self.byte_limit
                        or len(selected) + 1 + len(footer.splitlines()) > MAX_LINES):
                    if selected:
                        break
                    available = self.byte_limit - footer_bytes
                    if available <= 0:
                        return self.long_line_error(1, tail_start)
                    raw_line = "…" + _cut_bytes(raw_line, max(1, available - len("…".encode())), from_end=True)
                    selected.append(raw_line)
                    break
                selected.append(raw_line)
                size += line_bytes
            text = "".join(reversed(selected)) or english("tools.output.empty")
            if selected:
                text += english("tools.read_output.tail_lines_partial", count=len(selected), total_bytes=total_bytes)
            return ToolResult.text(
                text,
                details={
                    "output_id": self.record.id,
                    "mode": "tail_lines",
                    "lines": None,
                    "total_lines": None,
                    "total_bytes": total_bytes,
                },
            )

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
                english("tools.read_output.tail_lines", start=lineno, end=total_lines, total=total_lines)
                if needs_footer
                else ""
            )
            footer_bytes = len(_encode(footer))
            formatted = f"{lineno}|{raw_line}"
            line_bytes = len(_encode(formatted))
            if (is_partial or size + line_bytes + footer_bytes > self.byte_limit
                    or len(selected) + 1 + len(footer.splitlines()) > MAX_LINES):
                if selected:
                    break
                available = self.byte_limit - footer_bytes
                if available <= 0:
                    return self.long_line_error(lineno, tail_start)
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
        text = "".join(reversed(selected)) or english("tools.output.empty")
        if first_no > 1 or clipped_single:
            text += english("tools.read_output.tail_lines", start=first_no, end=last_no, total=total_lines)
        return ToolResult.text(
            text,
            details={
                "output_id": self.record.id,
                "mode": "tail_lines",
                "lines": [first_no, last_no],
                "total_lines": total_lines,
                "total_bytes": total_bytes,
            },
        )

    def bytes(self, offset: int, tail: bool):
        data, total, start = self.store.read(
            self.record, offset=offset, limit=self.byte_limit, tail=tail, align_utf8=True
        )
        visible = visible_byte_window(data, tail=tail)
        if tail:
            start += len(data) - len(visible)
        end = start + len(visible)
        next_offset = end if end < total else None
        details = {"output_id": self.record.id, "offset": start, "next_offset": next_offset, "total_bytes": total}
        if tail:
            details["tail"] = True
        result = ToolResult.text(visible.decode("utf-8", errors="replace"), details=details)
        if start or next_offset is not None:
            cursor = "null" if next_offset is None else str(next_offset)
            result.content.insert(0, TextContent(
                f"[read_output output_id={self.record.id} offset={start} end_offset={end} "
                f"total_bytes={total} next_offset={cursor}]"
            ))
        return result

    def read(self, args):
        pattern = args.get("pattern")
        offset = args.get("offset")
        line_offset, line_limit = args.get("line_offset"), args.get("line_limit")
        tail = bool(args.get("tail"))
        fixed, ignore_case = bool(args.get("fixed_strings")), bool(args.get("ignore_case"))
        context, max_matches = args.get("context"), args.get("max_matches")

        def error(key):
            return ToolResult.error(english("tools.read_output." + key))

        if pattern is not None:
            if not isinstance(pattern, str) or not pattern:
                return error("empty_pattern")
            if offset is not None or tail or line_limit is not None:
                return error("conflict_pattern")
            return self.search(
                pattern, fixed_strings=fixed, ignore_case=ignore_case,
                start_line=max(1, int(line_offset) if line_offset is not None else 1),
                context_lines=_bounded(context, 0, MAX_OUTPUT_CONTEXT, default=0),
                max_matches=_bounded(max_matches, 1, MAX_OUTPUT_MATCHES, default=DEFAULT_OUTPUT_MATCHES),
            )
        if fixed or ignore_case or (context is not None and int(context) > 0) or max_matches is not None:
            return error("pattern_required")
        if offset is not None and (tail or line_offset is not None or line_limit is not None):
            return error("conflict_offset")
        if tail and line_offset is not None:
            return error("conflict_tail")
        if tail and line_limit is not None:
            return self.tail_lines(_bounded(line_limit, 1, MAX_LINES, default=MAX_LINES))
        if line_offset is not None or line_limit is not None:
            start = max(1, int(line_offset) if line_offset is not None else 1)
            return self.lines(start, _bounded(line_limit, 1, MAX_LINES, default=MAX_LINES))
        return self.bytes(0 if offset is None else int(offset), tail)


def _bounded(value, minimum, maximum, *, default):
    return max(minimum, min(maximum, default if value is None else int(value)))


def make_reader(resolve_context):
    def execute(args, ctx):
        access = resolve_context(ctx)
        try:
            record = access.outputs.lookup(args["output_id"])
            limit = _bounded(args.get("limit"), 1, MAX_BYTES, default=MAX_BYTES)
            return _SavedOutput(access.outputs, record, ctx, limit).read(args)
        except _ScanCancelled:
            return ToolResult.error(english("tools.read_output.cancelled"), details={"cancelled": True})
        except (FileAccessDenied, OSError, ValueError, TypeError) as error:
            return ToolResult.error(str(error))

    return AgentTool.builtin(
        "read_output", execute,
        {
            "output_id": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_BYTES},
            "tail": {"type": "boolean"},
            "line_offset": {"type": "integer", "minimum": 1},
            "line_limit": {"type": "integer", "minimum": 1, "maximum": MAX_LINES},
            "pattern": {"type": "string", "minLength": 1},
            "fixed_strings": {"type": "boolean"},
            "ignore_case": {"type": "boolean"},
            "context": {"type": "integer", "minimum": 0, "maximum": MAX_OUTPUT_CONTEXT},
            "max_matches": {"type": "integer", "minimum": 1, "maximum": MAX_OUTPUT_MATCHES},
        },
        required=["output_id"],
        additional_properties=False,
        execution_scope="broker",
        side_effect="read",
    )
