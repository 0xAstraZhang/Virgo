"""Read Hashline pages or whole images, write files, and present file paths."""

from __future__ import annotations

import base64
from collections import deque
from pathlib import Path

from ...agent.types import AgentTool, ToolContext, ToolResult, image_result
from ...execution import FileAccessDenied, HostContext
from ...file_access import resolve_read_path, resolve_write_path
from ...i18n import english
from ..images import IMAGE_TYPES, MAX_IMAGE_BYTES
from ..output_text import MAX_BYTES, MAX_LINES, truncate_tail
from ._common import display_path, file_errors, format_hashline, get_file_lock, split_lines


def _image(path, mime, access):
    raw = access.read_bytes(path, max_bytes=MAX_IMAGE_BYTES)
    if raw is None or len(raw) > MAX_IMAGE_BYTES:
        return ToolResult.error(english("tools.fs.large_image"))
    magic = {"image/png": b"\x89PNG", "image/jpeg": b"\xff\xd8", "image/gif": b"GIF", "image/webp": b"RIFF"}
    if not raw.startswith(magic[mime]) or (mime == "image/webp" and raw[8:12] != b"WEBP"):
        return ToolResult.error(f"Invalid {mime} header in {path.name}.")
    result = image_result(base64.b64encode(raw).decode(), mime, f"Image: {path.name} ({mime}, {len(raw)} bytes)")
    result.details = {"path": str(path), "mime_type": mime, "bytes": len(raw)}
    return result


def _read_page(stream, size, path, args, signal):
    offset, limit, tail = args.get("offset", 1), args.get("limit", MAX_LINES), args.get("tail", False)
    if b"\0" in stream.read(8192):
        return ToolResult.error(english("tools.fs.binary", path=path))
    if tail and size > 10 * 1024 * 1024:
        stream.seek(size - MAX_BYTES)
        rows = split_lines(stream.read(MAX_BYTES).decode(errors="replace"))
        footer = f"[Showing the tail of a {size}-byte file. Line numbers unavailable.]"
        body, _ = truncate_tail("\n".join(rows[-limit:]), max_lines=MAX_LINES - 1,
                                max_bytes=MAX_BYTES - len(footer) - 1)
        return ToolResult.text(body + "\n" + footer, details={"path": str(path), "total_bytes": size})
    stream.seek(0)
    page = deque()
    used = seen = 0
    more = False
    for seen, raw in enumerate(stream, 1):
        if signal.is_set():
            return ToolResult.error(english("tools.fs.read_cancelled"), details={"cancelled": True})
        if seen < offset:
            continue
        text = raw.decode("utf-8-sig" if seen == 1 else "utf-8", errors="replace")
        row = format_hashline(seen, text.removesuffix("\n").removesuffix("\r"))
        width = len(row.encode()) + 1
        if not tail and (len(page) == limit or used + width > MAX_BYTES + 1):
            more = True
            break
        page.append((row, width))
        used += width
        while len(page) > limit or used > MAX_BYTES + 1:
            used -= page.popleft()[1]
    total = None if more else seen
    if total is not None and offset > max(1, total):
        return ToolResult.error(english("tools.fs.offset", offset=offset, total=total))
    start = seen - len(page) + 1 if tail else offset
    end = start + len(page) - 1
    footer = ""
    if more or (tail and start > 1) or (total is not None and end < total):
        while page:
            if tail:
                footer = english("tools.fs.page_tail", start=start, end=end, total=total)
            elif total is None:
                footer = english("tools.fs.page_partial", offset=start, end=end, total_bytes=size, next_offset=end + 1)
            else:
                footer = english("tools.fs.page", offset=start, end=end, total=total, next_offset=end + 1)
            if used - 1 + len(footer.encode()) <= MAX_BYTES and len(page) < MAX_LINES:
                break
            used -= (page.popleft() if tail else page.pop())[1]
            start += int(tail)
            end -= int(not tail)
    body = "\n".join(row for row, _ in page) if page else english("tools.fs.empty")
    return ToolResult.text(body + footer, details={"path": str(path), "lines": [start, end],
                                                  "total": total, "total_bytes": size})


@file_errors
def _read(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    if ctx.signal.is_set():
        return ToolResult.error(english("tools.fs.read_cancelled"), details={"cancelled": True})
    try:
        path = resolve_read_path(args["path"], ctx.cwd)
        access.check_read(path)
        if path.is_dir():
            raise IsADirectoryError
        if mime := IMAGE_TYPES.get(path.suffix.lower()):
            if args.keys() - {"path"}:
                return ToolResult.error("Image reads return the whole image. Call read with only its path.")
            return _image(path, mime, access)
        if args.get("tail") and "offset" in args:
            return ToolResult.error(english("tools.fs.conflict_tail"))
        with access.open_read(path) as (stream, size):
            return _read_page(stream, size, path, args, ctx.signal)
    except IsADirectoryError:
        return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
    except FileNotFoundError:
        return ToolResult.error(english("tools.fs.file_missing", path=args["path"]))
    except ValueError as error:
        return ToolResult.error(str(error))


READ = AgentTool.builtin(
    "read",
    _read,
    {
        "path": {"type": "string", "minLength": 1},
        "offset": {"type": "integer", "minimum": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LINES},
        "tail": {"type": "boolean"},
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


def _write(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        p = resolve_write_path(args["path"], ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    data = args["content"].encode("utf-8", errors="replace")
    with get_file_lock()(p):
        try:
            with access.open_mutation(p, create=True) as (stream, existed, commit):
                stream.write(data)
                stream.truncate()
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
