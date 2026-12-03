"""Read a page or search a saved Broker output using the calling runtime's store."""

from __future__ import annotations

import re
from contextlib import ExitStack
from dataclasses import dataclass
from io import BytesIO

from ..agent import AgentTool, ToolContext, ToolResult
from ..ai.types import TextContent
from ..execution import FileAccessDenied
from ..i18n import english
from ..output_store import OutputRecord, OutputStore, leading_utf8_continuations
from ._regex_scan import RegexStopped, needs_regex_worker, regex_worker
from .output_text import (
    DEFAULT_OUTPUT_MATCHES,
    MAX_BYTES,
    MAX_LINES,
    MAX_OUTPUT_CONTEXT,
    MAX_OUTPUT_MATCHES,
    SearchContext,
    _encode,
    compile_search,
    truncate_tail,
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


def _matched_batch(worker, rows):
    # Ask for one hit at a time so a full page never waits for a later match.
    hits = worker.hits("log_lines", [line for _, line, _, _ in rows], batch=1)
    hit = next(hits, None)
    for index, row in enumerate(rows):
        if hit is not None and index == hit[0]:
            yield (*row, hit[1])
            hit = next(hits, None)
        else:
            yield (*row, None)


def _matched_lines(stream, start_line: int, total: int, signal, rx, worker):
    """Search complete LF rows, keeping at most one bounded batch of source text."""
    batch = []
    lineno = start_line - 1
    end = stream.tell()
    while end < total:
        start = end
        line_limit = min(total - start, _MAX_SCAN_LINE_BYTES + 1)
        limit = min(line_limit, _SCAN_CHUNK_BYTES - (start - batch[0][2])) if batch else line_limit
        raw = stream.readline(limit)
        if not raw:
            break
        if signal.is_set():
            raise _ScanCancelled
        if limit < line_limit and len(raw) == limit and not raw.endswith(b"\n"):
            # The next row crosses the batch boundary. Finish the current page before reading further.
            yield from _matched_batch(worker, batch)
            batch.clear()
            raw += stream.readline(line_limit - len(raw))
        lineno += 1
        end += len(raw)
        if len(raw) > _MAX_SCAN_LINE_BYTES:
            while raw and end < total and not raw.endswith(b"\n"):
                if signal.is_set():
                    raise _ScanCancelled
                raw = stream.readline(min(total - end, _SCAN_CHUNK_BYTES))
                end += len(raw)
            yield lineno, None, start, end, None
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if worker is None:
            match = rx.search(line)
            yield lineno, line, start, end, match.span() if match else None
        else:
            batch.append((lineno, line, start, end))
            if len(batch) >= 256 or end - batch[0][2] >= _SCAN_CHUNK_BYTES:
                yield from _matched_batch(worker, batch)
                batch.clear()
    if batch:
        yield from _matched_batch(worker, batch)


def _scan_chunks(stream, signal, remaining: int):
    """Scan a prefix in bounded reads, checking cancellation even on files with no newlines."""
    chunks = 0
    while remaining > 0:
        chunks += 1
        if chunks % 64 == 0 and signal.is_set():
            raise _ScanCancelled
        block = stream.read(min(_SCAN_CHUNK_BYTES, remaining))
        if not block:
            return
        yield block
        remaining -= len(block)


def _skip_to_line(stream, start_line: int, signal, total: int) -> int | None:
    """Seek within the captured extent. Return the line count if the requested line is past EOF."""
    if start_line <= 1:
        return None
    needed = start_line - 1
    seen = 0
    last_byte = b""
    for chunk in _scan_chunks(stream, signal, total):
        last_byte = chunk[-1:]
        reached = min(needed, seen + chunk.count(b"\n"))
        if reached // 4096 != seen // 4096 and signal.is_set():
            raise _ScanCancelled
        if reached == needed:
            remaining = chunk.split(b"\n", needed - seen)[-1]
            stream.seek(-len(remaining), 1)
            return None if stream.tell() < total else needed
        seen = reached
    return seen + int(bool(last_byte) and last_byte != b"\n")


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

        context_notice = "[Context omitted.]"
        out: list[str] = []
        out_bytes = out_lines = 0
        matches = 0
        last_emitted = 0
        context = SearchContext(context_lines)
        next_line = None
        gap = None
        context_omitted = False

        def continuation(count: int, line: int, *, compact=False) -> str:
            if compact:
                return f"line_offset={line}"
            return english("tools.read_output.search_more", count=count, next_line=line)

        def try_emit(lineno: int, sep: str, text: str) -> bool:
            nonlocal out_bytes, out_lines, last_emitted
            row = f"{lineno}{sep}{text}"
            if out and context_lines and lineno > last_emitted + 1:
                row = "--\n" + row
            size = len(_encode(row)) + bool(out)
            height = len((row + "\n").splitlines())
            if out_bytes + size > body_budget or out_lines + height > line_budget:
                return False
            out.append(row)
            out_bytes += size
            out_lines += height
            last_emitted = lineno
            return True

        with self.store.open_read(self.record) as (raw_stream, total_bytes), ExitStack() as cleanup:
            # At most one source row per byte. Reserve space for both possible notices.
            last_line = total_bytes + 1
            # Even tiny pages keep their recovery cursor. Allow a row label and one UTF-8 scalar.
            minimum_row = len(str(last_line)) + 1 + 4
            context_reserve = len(_encode(context_notice)) + 1 if context_lines else 0
            available = self.byte_limit - context_reserve - 1
            compact_cursor = available - len(_encode(continuation(max_matches, last_line))) < minimum_row
            cursor_width = len(_encode(continuation(max_matches, last_line, compact=compact_cursor)))
            body_budget = min(self.byte_limit, max(minimum_row, available - cursor_width))
            line_budget = MAX_LINES - 1 - bool(context_lines)
            eof = _skip_to_line(raw_stream, start_line, self.ctx.signal, total_bytes)
            if eof is not None:
                return ToolResult.error(english("tools.read_output.line_past_end", offset=start_line, total=eof))
            worker = None
            if total_bytes and needs_regex_worker(pattern, fixed_strings, ignore_case):
                worker = cleanup.enter_context(regex_worker(rx, self.ctx.signal))
            for lineno, line, start, end, span in _matched_lines(
                raw_stream, start_line, total_bytes, self.ctx.signal, rx, worker
            ):
                if line is None:
                    more = lineno + 1 if end < total_bytes else None
                    notice = english("tools.read_output.search_gap", line=lineno, start=start, end=end)
                    if more is not None:
                        notice += f" line_offset={more}"
                    notice_size = 1 + len(_encode(notice))
                    if context_omitted:
                        notice_size += 1 + len(_encode(context_notice))
                    if out and out_bytes + notice_size > self.byte_limit:
                        next_line = lineno
                        break
                    out.append(notice)
                    gap = [start, end]
                    next_line = more
                    break
                if span is not None and matches >= max_matches:
                    next_line = lineno
                    break
                if span is None and not context_lines:
                    continue
                row_budget = max(0, body_budget - len(str(lineno)) - 1) if span is not None else None
                if span is not None:
                    hit_char = line[span[0]:min(span[0] + 1, span[1])]
                    if len(str(lineno)) + 1 + len(_encode(hit_char)) > body_budget:
                        if out:
                            next_line = lineno
                        else:
                            out.append(english("tools.read_output.small_match_page", line=lineno, offset=start))
                            matches = 1
                            next_line = lineno + 1 if end < total_bytes else None
                        break
                rows = list(context.rows(lineno, line, span, max_bytes=row_budget))
                checkpoint = len(out), out_bytes, out_lines, last_emitted
                for row in rows:
                    if try_emit(*row):
                        continue
                    if span is None:
                        context_omitted = True
                    else:
                        length, out_bytes, out_lines, last_emitted = checkpoint
                        del out[length:]
                        if try_emit(*rows[-1]):
                            context_omitted |= len(rows) > 1
                        else:
                            next_line = lineno
                    break
                if next_line is not None:
                    break
                if span is not None:
                    matches += 1

        if context_omitted:
            out.append(context_notice)
        if next_line is not None and gap is None:
            out.append(continuation(matches, next_line, compact=compact_cursor))
        return ToolResult.text(
            "\n".join(out) or english("tools.fs.no_matches"),
            details={
                "output_id": self.record.id,
                "mode": "search",
                "matches": matches,
                "total_bytes": total_bytes,
                "truncated": next_line is not None or gap is not None or context_omitted,
                "context_omitted": context_omitted,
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
            eof = _skip_to_line(stream, start_line, self.ctx.signal, total)
            if eof is not None:
                return ToolResult.error(english("tools.read_output.line_past_end", offset=start_line, total=eof))
            if not total:
                return ToolResult.text(english("tools.read_output.empty"), details=details)
            position = stream.tell()

            has_more = False
            for number in range(start_line, start_line + max_lines):
                if (number - start_line) % 4096 == 0 and self.ctx.signal.is_set():
                    raise _ScanCancelled
                raw = stream.readline(min(total - position, self.byte_limit + 1))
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

        # Use the same LF-delimited source rows as forward reads and regex searches.
        window_lines = [line.decode("utf-8", errors="replace") for line in BytesIO(raw_window)]
        total_lines = lines_before + len(window_lines) if exact_lines else None
        selected: list[str] = []
        size = display_lines = 0
        notice = ""
        first = max(0, len(window_lines) - line_limit)
        for idx in range(len(window_lines) - 1, first - 1, -1):
            raw_line = window_lines[idx]
            partial = partial_first and idx == 0
            if exact_lines:
                lineno = lines_before + idx + 1
                prefix = f"{lineno}|"
                footer = english("tools.read_output.tail_lines", start=lineno, end=total_lines, total=total_lines)
                needs_footer = lineno > 1 or partial
            else:
                prefix = ""
                footer = english("tools.read_output.tail_lines_partial", count=len(selected) + 1, total_bytes=total_bytes)
                needs_footer = True
            row = prefix + raw_line
            width, height = len(_encode(row)), len(row.splitlines())
            available = self.byte_limit - (len(_encode(footer)) if needs_footer else 0)
            line_budget = MAX_LINES - (len(footer.splitlines()) if needs_footer else 0)
            if partial or size + width > available or display_lines + height > line_budget:
                if selected:
                    break
                if not exact_lines:
                    footer = english("tools.read_output.partial_last_line", total_bytes=total_bytes)
                prefix += "…"
                available = self.byte_limit - len(_encode(footer)) - len(_encode(prefix))
                if available <= 0:
                    if exact_lines:
                        return self.long_line_error(lineno, tail_start)
                    return ToolResult.error(english("tools.read_output.last_line_tail"))
                suffix, _ = truncate_tail(raw_line, max_bytes=available, max_lines=MAX_LINES - len(footer.splitlines()))
                selected.append(prefix + suffix)
                notice = footer
                break
            selected.append(row)
            size += width
            display_lines += height
            notice = footer if needs_footer else ""

        text = "".join(reversed(selected)) + notice
        lines = None
        if exact_lines:
            lines = [total_lines - len(selected) + 1, total_lines] if selected else [0, 0]
        return ToolResult.text(
            text or english("tools.read_output.empty"),
            details={
                "output_id": self.record.id,
                "mode": "tail_lines",
                "lines": lines,
                "total_lines": total_lines,
                "total_bytes": total_bytes,
            },
        )

    def bytes(self, offset: int, tail: bool):
        data, total, start = self.store.read(
            self.record, offset=offset, limit=self.byte_limit, tail=tail, align_utf8=True
        )
        if not tail and offset > total:
            return ToolResult.error(english("tools.read_output.byte_past_end", offset=offset, total=total))
        visible = visible_byte_window(data, tail=tail, max_bytes=self.byte_limit)
        if data and not visible:
            # Complete a valid scalar on tiny pages. A malformed byte needs a 3-byte display budget.
            chars = data.decode("utf-8", errors="surrogateescape")
            first = chars[-1] if tail else chars[0]
            if 0xdc80 <= ord(first) <= 0xdcff:
                return ToolResult.error("Malformed UTF-8 at this byte position. Use byte_limit of at least 3.")
            visible = first.encode("utf-8")
        if tail:
            start += len(data) - len(visible)
        end = start + len(visible)
        next_offset = end if end < total else None
        details = {"output_id": self.record.id, "offset": start, "end_offset": end, "next_offset": next_offset, "total_bytes": total}
        if tail:
            details["tail"] = True
        body = visible.decode("utf-8", errors="replace")
        if not total:
            body = english("tools.read_output.empty")
        elif not body and start == total and not tail:
            body = english("tools.read_output.eof", total=total)
        result = ToolResult.text(body, details=details)
        cursor = "null" if next_offset is None else str(next_offset)
        result.content.insert(0, TextContent(
            f"[read_output output_id={self.record.id} offset={start} end_offset={end} "
            f"total_bytes={total} next_offset={cursor}]"
        ))
        return result

    def read(self, args):
        pattern = args.get("pattern")
        offset = args.get("byte_offset")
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
        if fixed or ignore_case or context or max_matches not in (None, DEFAULT_OUTPUT_MATCHES):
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
    def prepare(args):
        if "offset" in args or "limit" in args:
            raise ValueError("Use byte_offset/byte_limit for bytes or line_offset/line_limit for lines.")
        return args

    def execute(args, ctx):
        try:
            if ctx.signal.is_set():
                raise _ScanCancelled
            prepare(args)
            access = resolve_context(ctx)
            record = access.outputs.lookup(args["output_id"])
            limit = _bounded(args.get("byte_limit"), 1, MAX_BYTES, default=MAX_BYTES)
            result = _SavedOutput(access.outputs, record, ctx, limit).read(args)
            if not ctx.signal.is_set():
                return result
        except _ScanCancelled:
            pass
        except RegexStopped as error:
            if not ctx.signal.is_set():
                return ToolResult.error(str(error))
        except (FileAccessDenied, OSError, ValueError, TypeError) as error:
            return ToolResult.error(str(error))
        return ToolResult.error(english("tools.read_output.cancelled"), details={"cancelled": True})

    return AgentTool.builtin(
        "read_output", execute,
        {
            "output_id": {"type": "string", "minLength": 1},
            "byte_offset": {"type": "integer", "minimum": 0},
            "byte_limit": {"type": "integer", "minimum": 1, "maximum": MAX_BYTES},
            "tail": {"type": "boolean"},
            "line_offset": {"type": "integer", "minimum": 1},
            "line_limit": {"type": "integer", "minimum": 1, "maximum": MAX_LINES},
            "pattern": {"type": "string", "minLength": 1},
            "fixed_strings": {"type": "boolean"},
            "ignore_case": {"type": "boolean"},
            "context": {"type": "integer", "minimum": 0, "maximum": MAX_OUTPUT_CONTEXT},
            "max_matches": {"type": "integer", "minimum": 1, "maximum": MAX_OUTPUT_MATCHES},
        },
        required=["output_id"], prepare_arguments=prepare,
        additional_properties=False,
        execution_scope="broker",
        side_effect="read",
    )
