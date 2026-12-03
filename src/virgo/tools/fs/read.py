"""Broker file read, presentation, and atomic write tools."""

from __future__ import annotations

import base64
import codecs
import re
import struct
from itertools import chain
from pathlib import Path

from ...agent.types import AgentTool, ToolContext, ToolResult, image_result
from ...ai.types import TextContent
from ...execution import FileAccessDenied, HostContext
from ...file_access import resolve_read_path, resolve_write_path
from ...i18n import english
from ...output_store import seek_utf8_boundary
from ..images import IMAGE_TYPES, MAX_IMAGE_BYTES
from ..output_text import MAX_BYTES, MAX_LINES, _line_window, file_line_page, visible_byte_window
from ._common import display_path, file_errors, get_file_lock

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
    visible = visible_byte_window(data, max_bytes=byte_limit)
    if data and not visible:
        first = data.decode("utf-8", errors="surrogateescape")[0]
        if 0xdc80 <= ord(first) <= 0xdcff:
            return ToolResult.error("Malformed UTF-8 at this byte position. Use byte_limit of at least 3.")
        visible = first.encode("utf-8")
    data = visible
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


class _ReadCancelled(Exception):
    pass


def _read_blocks(stream, signal, remaining: int | None = None):
    while remaining is None or remaining > 0:
        if signal.is_set():
            raise _ReadCancelled
        block = stream.read(64 * 1024 if remaining is None else min(64 * 1024, remaining))
        if signal.is_set():
            raise _ReadCancelled
        if not block:
            break
        yield block
        if remaining is not None:
            remaining -= len(block)


def _read_tail(stream, file_size: int, p: Path, raw_path: str, limit: int, signal) -> ToolResult:
    head = stream.read(8192)
    if b"\x00" in head:
        return ToolResult.error(english("tools.fs.binary", path=raw_path))
    if file_size == 0:
        return ToolResult.text(english("tools.fs.empty"), details={"path": str(p), "lines": [1, 0], "total": 0})

    tail_start = max(0, file_size - MAX_BYTES)
    exact_numbers = file_size <= _TAIL_EXACT_COUNT_MAX_BYTES
    total_lines = None
    if exact_numbers and tail_start:
        # Count with the forward reader's Unicode and split-CRLF rules, within the observed extent.
        stream.seek(0)
        blocks = _read_blocks(stream, signal, file_size)
        total_lines, _ = _line_window(codecs.iterdecode(blocks, "utf-8", errors="replace"), 1, 0)
    stream.seek(max(0, tail_start - 1))
    partial_first = tail_start > 0 and stream.read(1) != b"\n"
    raw_window = stream.read(file_size - tail_start)
    if partial_first and raw_window:
        skip = _leading_utf8_cont(raw_window)
        if skip and skip < len(raw_window):
            raw_window = raw_window[skip:]

    window_lines = raw_window.decode("utf-8", errors="surrogateescape").splitlines(keepends=True)
    if partial_first and len(window_lines) > 1:
        window_lines = window_lines[1:]
        partial_first = False

    if exact_numbers and not tail_start:
        total_lines = len(window_lines)
    lines_before = total_lines - len(window_lines) if total_lines is not None else None
    start_idx = max(0, len(window_lines) - limit)
    selected: list[str] = []
    size = 0
    source_start = file_size
    for idx in range(len(window_lines) - 1, start_idx - 1, -1):
        source = window_lines[idx].encode("utf-8", errors="surrogateescape")
        line = source.decode("utf-8", errors="replace")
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
            footer = english("tools.fs.page_tail_partial", count=len(selected) + 1, total_bytes=file_size, start=source_start - len(source))
        footer_bytes = len(footer.encode("utf-8"))
        line_bytes = len(formatted.encode("utf-8"))
        if size + line_bytes + footer_bytes > MAX_BYTES:
            if selected:
                break
            return ToolResult.error(
                english(
                    "tools.fs.last_line_tail" if total_lines is None else "tools.fs.long_line",
                    line=total_lines,
                    max_kb=MAX_BYTES // 1024, max_bytes=MAX_BYTES,
                    path=raw_path,
                    start=file_size - len(source),
                )
            )
        selected.append(formatted)
        source_start -= len(source)
        size += line_bytes

    text = "".join(reversed(selected))
    if lines_before is not None and total_lines is not None:
        end_no = total_lines
        start_no = end_no - len(selected) + 1
        result = ToolResult.text(text, details={"path": str(p), "lines": [start_no, end_no], "total": total_lines})
        if start_no > 1 or partial_first:
            return _page_footer(result, english("tools.fs.page_tail", start=start_no, end=end_no, total=total_lines))
        return result
    result = ToolResult.text(text, details={"path": str(p), "lines": None, "total": None, "total_bytes": file_size, "byte_offset": source_start})
    return _page_footer(result, english("tools.fs.page_tail_partial", count=len(selected), total_bytes=file_size, start=source_start))


def _image_dimensions(raw):
    """Read declared dimensions from supported image headers without decoding pixels."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and raw[12:16] == b"IHDR" and len(raw) >= 24:
        return struct.unpack_from(">II", raw, 16)
    if raw[:6] in (b"GIF87a", b"GIF89a") and len(raw) >= 10:
        return struct.unpack_from("<HH", raw, 6)
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" and len(raw) >= 30:
        if raw[12:16] == b"VP8X":
            return (1 + int.from_bytes(raw[24:27], "little"), 1 + int.from_bytes(raw[27:30], "little"))
        if raw[12:16] == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
            return tuple(n & 0x3fff for n in struct.unpack_from("<HH", raw, 26))
        if raw[12:16] == b"VP8L" and raw[20] == 0x2f:
            bits = int.from_bytes(raw[21:25], "little")
            return (1 + (bits & 0x3fff), 1 + ((bits >> 14) & 0x3fff))
    if raw.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 4 <= len(raw) and raw[pos] == 0xff:
            marker = raw[pos + 1]
            if marker == 0xff:
                pos += 1
                continue
            length = int.from_bytes(raw[pos + 2:pos + 4], "big")
            if length < 2 or marker in (0xd9, 0xda) or pos + 2 + length > len(raw):
                break
            if 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc) and length >= 7:
                height, width = struct.unpack_from(">HH", raw, pos + 5)
                return width, height
            pos += 2 + length
    return None


@file_errors
def _read(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    if not ctx.signal.is_set():
        try:
            result = _read_file(args, ctx, access)
        except _ReadCancelled:
            pass
        else:
            if not ctx.signal.is_set():
                return result
    return ToolResult.error(english("tools.fs.read_cancelled"), details={"cancelled": True})


def _read_file(args, ctx, access):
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
            if has_line_args or tail or byte_offset is not None or byte_limit is not None:
                access.check_read(p)
                return ToolResult.error("Image reads return the whole image. Call read with only its path.")
            raw = access.read_bytes(p, max_bytes=MAX_IMAGE_BYTES)
            if raw is None or len(raw) > MAX_IMAGE_BYTES:
                return ToolResult.error(english("tools.fs.large_image"))
            dimensions = _image_dimensions(raw)
            signature = {"image/png": b"\x89PNG", "image/jpeg": b"\xff\xd8", "image/gif": b"GIF",
                         "image/webp": b"RIFF"}[mime]
            if not dimensions or not all(dimensions) or not raw.startswith(signature):
                return ToolResult.error(f"Invalid {mime} header in {args['path']}.")
            size = f", {dimensions[0]}x{dimensions[1]}"
            note = english("tools.fs.image", name=p.name) + f" ({mime}, {len(raw)} bytes{size})"
            result = image_result(base64.b64encode(raw).decode(), mime, note)
            result.details = {"path": str(p), "mime_type": mime, "bytes": len(raw),
                              "dimensions": list(dimensions) if dimensions else None}
            return result

        if byte_offset is not None or byte_limit is not None:
            b_off = max(0, int(byte_offset or 0))
            b_lim = max(1, min(int(byte_limit or MAX_BYTES), MAX_BYTES))
            with access.open_read(p) as (stream, file_size):
                return _read_byte_slice(stream, file_size, p, args["path"], b_off, b_lim)

        if tail:
            limit = max(1, min(int(args.get("limit") or MAX_LINES), MAX_LINES))
            with access.open_read(p) as (stream, file_size):
                return _read_tail(stream, file_size, p, args["path"], limit, ctx.signal)

        offset = max(1, int(args.get("offset") or 1))
        limit = min(int(args.get("limit") or MAX_LINES), MAX_LINES)
        with access.open_read(p) as (stream, file_size):
            first = stream.read(8192)
            if ctx.signal.is_set():
                raise _ReadCancelled
            if b"\x00" in first:
                return ToolResult.error(english("tools.fs.binary", path=args["path"]))
            if len(first) < 8192:
                total, lines, line_start = file_line_page(first, offset)
            else:
                blocks = chain((first,), _read_blocks(stream, ctx.signal))
                total, lines, line_start = file_line_page(blocks, offset, limit if limit > 0 else None)
    except FileNotFoundError:
        return ToolResult.error(english("tools.fs.file_missing", path=args["path"]))
    except IsADirectoryError:
        return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
    if total is not None and offset > max(total, 1):
        return ToolResult.error(english("tools.fs.offset", offset=offset, total=total))

    def footer(end: int) -> str:
        key = "tools.fs.page_partial" if total is None else "tools.fs.page"
        return english(key, offset=offset, end=end, total=total, total_bytes=file_size, next_offset=end + 1)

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
            english("tools.fs.long_line", line=offset, max_kb=MAX_BYTES // 1024, max_bytes=MAX_BYTES, path=args["path"], start=line_start)
        )
    text = "".join(chunk)
    end = offset + len(chunk) - 1
    result = ToolResult.text(
        text or english("tools.fs.empty"), details={"path": str(p), "lines": [offset, end], "total": total, "total_bytes": file_size}
    )
    return _page_footer(result, footer(end)) if total is None or end < total else result


READ = AgentTool.builtin(
    "read",
    _read,
    {
        "path": {"type": "string", "minLength": 1},
        "offset": {"type": "integer", "minimum": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LINES},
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
    except FileNotFoundError:
        return ToolResult.error(english("tools.fs.file_missing", path=args["path"]))
    except IsADirectoryError:
        return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
    except (OSError, ValueError) as error:
        reason = error.strerror if isinstance(error, OSError) else str(error)
        return ToolResult.error(english("tools.present_file.failed", error=f"{args['path']}: {reason}"))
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
        except FileAccessDenied:
            raise
        except OSError as error:
            return ToolResult.error(str(error))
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
        "path": {"type": "string", "minLength": 1},
        "content": {"type": "string"},
    },
    required=["path", "content"],
    additional_properties=False,
    execution_scope="file",
)
