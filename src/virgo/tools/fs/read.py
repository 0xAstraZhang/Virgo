"""Broker file read, presentation, and atomic write tools."""

from __future__ import annotations

import base64
import re
from functools import partial
from itertools import chain
from pathlib import Path

from ...agent.types import AgentTool, ToolContext, ToolResult, image_result
from ...ai.types import TextContent
from ...execution import FileAccessDenied, HostContext
from ...file_access import resolve_read_path, resolve_write_path
from ...i18n import english
from ...output_store import seek_utf8_boundary
from ..output_text import MAX_BYTES, MAX_LINES, file_line_page, visible_byte_window
from ._common import IMAGE_TYPES, display_path, get_file_lock

_TAIL_EXACT_COUNT_MAX_BYTES = 10 * 1024 * 1024
_UTF8_CONT_RE = re.compile(rb"[\x80-\xbf]*")
_INCOMPLETE_UTF8_RE = re.compile(
    rb"(?:[\xc0-\xdf]|[\xe0-\xef][\x80-\xbf]?|[\xf0-\xf7][\x80-\xbf]{0,2})\Z"
)


def _leading_utf8_cont(data: bytes, limit: int = 3) -> int:
    return _UTF8_CONT_RE.match(data, 0, limit).end()


def _trim_utf8_tail(data: bytes) -> bytes:
    suffix = _INCOMPLETE_UTF8_RE.search(data, max(0, len(data) - 3))
    return data[: suffix.start()] if suffix else data


def _page_footer(result: ToolResult, footer: str) -> ToolResult:
    # The harness bounds each text block. Keep the cursor visible even when the body fills its budget.
    result.content.append(TextContent(footer.lstrip("\n")))
    return result


def _read_byte_slice(stream, file_size: int, p: Path, raw_path: str, byte_offset: int, byte_limit: int) -> ToolResult:
    head = stream.read(8192)
    if b"\x00" in head:
        return ToolResult.error(english("tools.fs.binary", path=raw_path))
    if byte_offset > file_size:
        return ToolResult.error(english("tools.fs.byte_past_end", offset=byte_offset, total=file_size))
    start = seek_utf8_boundary(stream, byte_offset, file_size)
    data = stream.read(byte_limit)
    if not data and start < file_size:
        return ToolResult.error("The file changed while reading this byte range. Read again to obtain its current size.")
    if start + len(data) < file_size:
        trimmed = _trim_utf8_tail(data)
        if trimmed:
            data = trimmed
        elif byte_limit < 4:
            extra = stream.read(4 - len(data))
            for extra_len in range(1, len(extra) + 1):
                candidate = data + extra[:extra_len]
                try:
                    candidate.decode("utf-8")
                    data = candidate
                    break
                except UnicodeDecodeError:
                    continue
    data = visible_byte_window(data)
    end = start + len(data)
    next_offset = end if end < file_size else None
    text = data.decode("utf-8", errors="replace")
    if not data:
        text = english("tools.fs.byte_eof", total=file_size) if file_size else "(empty file, 0 bytes)"
    result = ToolResult.text(
        text,
        details={
            "path": str(p),
            "byte_range": [start, end],
            "total_bytes": file_size,
            "next_byte_offset": next_offset,
        },
    )
    if next_offset is not None:
        footer = english("tools.fs.byte_page", start=start, end=end, total=file_size, next_offset=next_offset)
        return _page_footer(result, footer)
    return result


def _read_tail(stream, file_size: int, p: Path, raw_path: str, limit: int) -> ToolResult:
    head = stream.read(8192)
    if b"\x00" in head:
        return ToolResult.error(english("tools.fs.binary", path=raw_path))
    if file_size == 0:
        return ToolResult.text(english("tools.fs.empty"), details={"path": str(p), "lines": [1, 0], "total": 0})

    tail_start = max(0, file_size - MAX_BYTES)
    exact_numbers = file_size <= _TAIL_EXACT_COUNT_MAX_BYTES
    lines_before: int | None = 0 if exact_numbers else None
    prev_byte_is_nl = True

    if exact_numbers:
        stream.seek(0)
        remaining = tail_start
        while remaining > 0:
            block = stream.read(min(64 * 1024, remaining))
            if not block:
                break
            lines_before += block.count(b"\n")
            prev_byte_is_nl = block.endswith(b"\n")
            remaining -= len(block)
        raw_window = stream.read(file_size - tail_start)
    else:
        if tail_start > 0:
            stream.seek(tail_start - 1)
            prev_byte_is_nl = stream.read(1) == b"\n"
        else:
            stream.seek(0)
        raw_window = stream.read(file_size - tail_start)

    partial_first = tail_start > 0 and not prev_byte_is_nl
    if partial_first and raw_window:
        skip = _leading_utf8_cont(raw_window)
        if skip and skip < len(raw_window):
            raw_window = raw_window[skip:]

    window_lines = raw_window.decode("utf-8", errors="replace").splitlines(keepends=True)
    if partial_first and len(window_lines) > 1:
        window_lines = window_lines[1:]
        if lines_before is not None:
            lines_before += 1
        partial_first = False

    total_lines = (lines_before + len(window_lines)) if lines_before is not None else None
    start_idx = max(0, len(window_lines) - limit)
    selected: list[str] = []
    size = 0
    for idx in range(len(window_lines) - 1, start_idx - 1, -1):
        line = window_lines[idx]
        if lines_before is not None:
            lineno = lines_before + idx + 1
            formatted = f"{lineno}|{line}"
            needs_footer = lineno > 1 or partial_first
            footer = (
                english("tools.fs.page_tail", start=lineno, end=total_lines, total=total_lines)
                if needs_footer
                else ""
            )
        else:
            formatted = line
            footer = english("tools.fs.page_tail_partial", count=len(selected) + 1, total_bytes=file_size)
        footer_bytes = len(footer.encode("utf-8"))
        line_bytes = len(formatted.encode("utf-8"))
        if size + line_bytes + footer_bytes > MAX_BYTES:
            if selected:
                break
            return ToolResult.error(
                english(
                    "tools.fs.long_line",
                    line=total_lines if total_lines is not None else 1,
                    max_kb=MAX_BYTES // 1024,
                    path=raw_path,
                    start=max(0, file_size - 4096),
                )
            )
        selected.append(formatted)
        size += line_bytes

    text = "".join(reversed(selected))
    if lines_before is not None and total_lines is not None:
        end_no = total_lines
        start_no = end_no - len(selected) + 1
        result = ToolResult.text(text, details={"path": str(p), "lines": [start_no, end_no], "total": total_lines})
        if start_no > 1 or partial_first:
            return _page_footer(result, english("tools.fs.page_tail", start=start_no, end=end_no, total=total_lines))
        return result
    result = ToolResult.text(text, details={"path": str(p), "lines": None, "total": None, "total_bytes": file_size})
    return _page_footer(result, english("tools.fs.page_tail_partial", count=len(selected), total_bytes=file_size))


def _read(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        p = resolve_read_path(args["path"], ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))

    byte_offset = args.get("byte_offset")
    byte_limit = args.get("byte_limit")
    tail = bool(args.get("tail"))
    has_line_args = args.get("offset") is not None or args.get("limit") is not None
    if byte_offset is not None or byte_limit is not None:
        if has_line_args or tail:
            return ToolResult.error(english("tools.fs.conflict_byte_slice"))
    if tail and args.get("offset") is not None:
        return ToolResult.error(english("tools.fs.conflict_tail"))

    try:
        mime = IMAGE_TYPES.get(p.suffix.lower())
        if mime:
            limit = 5 * 1024 * 1024
            raw = access.read_bytes(p, max_bytes=limit)
            if raw is None or len(raw) > limit:
                return ToolResult.error(english("tools.fs.large_image"))
            result = image_result(base64.b64encode(raw).decode(), mime, english("tools.fs.image", name=p.name))
            result.details = {"path": str(p)}
            return result

        if byte_offset is not None or byte_limit is not None:
            b_off = max(0, int(byte_offset or 0))
            b_lim = max(1, min(int(byte_limit or MAX_BYTES), MAX_BYTES))
            with access.open_read(p) as (stream, file_size):
                return _read_byte_slice(stream, file_size, p, args["path"], b_off, b_lim)

        if tail:
            limit = max(1, min(int(args.get("limit") or MAX_LINES), MAX_LINES))
            with access.open_read(p) as (stream, file_size):
                return _read_tail(stream, file_size, p, args["path"], limit)

        offset = max(1, int(args.get("offset") or 1))
        limit = min(int(args.get("limit") or MAX_LINES), MAX_LINES)
        with access.open_read(p) as (stream, _):
            first = stream.read(8192)
            if b"\x00" in first:
                return ToolResult.error(english("tools.fs.binary", path=args["path"]))
            if len(first) < 8192:
                total, lines, line_start = file_line_page(first, offset)
            else:
                blocks = chain((first,), iter(partial(stream.read, 64 * 1024), b""))
                total, lines, line_start = file_line_page(blocks, offset, limit if limit > 0 else None)
    except FileNotFoundError:
        return ToolResult.error(english("tools.fs.file_missing", path=args["path"]))
    except IsADirectoryError:
        return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
    if total is not None and offset > max(total, 1):
        return ToolResult.error(english("tools.fs.offset", offset=offset, total=total))

    def footer(end: int) -> str:
        key = "tools.fs.page_partial" if total is None else "tools.fs.page"
        return english(key, offset=offset, end=end, total=total, next_offset=end + 1)

    footer_bytes = len(footer(offset + len(lines) - 1).encode("utf-8"))
    chunk, size = [], 0
    # Preserve slice semantics for programmatic callers that pass a negative limit.
    if limit < 0:
        limit = len(range(total)[offset - 1 : offset - 1 + limit])
    for lineno, line in enumerate(lines[:limit], offset):
        formatted = f"{lineno}|{line}"
        line_bytes = len(formatted.encode("utf-8"))
        reserve = footer_bytes if total is None or lineno < total else 0
        if size + line_bytes + reserve > MAX_BYTES:
            break
        size += line_bytes
        chunk.append(formatted)
    if not chunk and total != 0:
        return ToolResult.error(
            english("tools.fs.long_line", line=offset, max_kb=MAX_BYTES // 1024, path=args["path"], start=line_start)
        )
    text = "".join(chunk)
    end = offset + len(chunk) - 1
    result = ToolResult.text(
        text or english("tools.fs.empty"), details={"path": str(p), "lines": [offset, end], "total": total}
    )
    return _page_footer(result, footer(end)) if total is None or end < total else result


READ = AgentTool.builtin(
    "read",
    _read,
    {
        "path": {"type": "string"},
        "offset": {"type": "integer", "minimum": 1},
        "limit": {"type": "integer", "minimum": 1},
        "tail": {"type": "boolean"},
        "byte_offset": {"type": "integer", "minimum": 0},
        "byte_limit": {"type": "integer", "minimum": 1, "maximum": MAX_BYTES},
    },
    required=["path"],
    additional_properties=False,
    side_effect="read",
    execution_scope="file",
)


def _present_file(args: dict, ctx: ToolContext, *, access) -> ToolResult:
    try:
        path = resolve_read_path(args["path"], ctx.cwd)
        if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in str(path)):
            return ToolResult.error(english("tools.present_file.control"))
        # A zero-byte budget still opens and checks the regular file, including empty files.
        access.read_bytes(path, max_bytes=0)
    except FileAccessDenied:
        raise
    except (OSError, ValueError) as error:
        return ToolResult.error(english("tools.present_file.failed", error=error))
    return ToolResult.text(str(path), details={"presented_file": str(path)})


PRESENT_FILE = AgentTool.builtin(
    "present_file",
    _present_file,
    {
        "path": {"type": "string", "minLength": 1},
    },
    required=["path"],
    additional_properties=False,
    side_effect="read",
    execution_scope="file",
)


def _write(args: dict, ctx: ToolContext, *, access=None, exclusive: bool = False) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        p = resolve_write_path(args["path"], ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    data = args["content"].encode("utf-8", errors="replace")
    with get_file_lock()(p):
        try:
            with access.open_mutation(p, create=True) as (stream, existed, commit):
                if exclusive and existed:
                    raise FileExistsError(f"Create target already exists: {p}")
                stream.write(data)
                stream.truncate()
                if exclusive:
                    commit(exclusive=True)
                else:
                    commit()
        except IsADirectoryError:
            return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
    n = len(data)
    verb = english("tools.fs.overwrite") if existed else english("tools.fs.create")
    return ToolResult.text(
        english("tools.fs.written", verb=verb, path=display_path(p, Path(ctx.cwd).resolve()), size=n),
        details={"path": str(p), "created": not existed},
    )


WRITE = AgentTool.builtin(
    "write",
    _write,
    {
        "path": {"type": "string"},
        "content": {"type": "string"},
    },
    required=["path", "content"],
    additional_properties=False,
    execution_scope="file",
)
