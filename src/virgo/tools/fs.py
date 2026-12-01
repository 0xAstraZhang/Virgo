"""Broker file and delivery tools (pure Python, enforced by PermissionPolicy)."""

from __future__ import annotations

import base64
import difflib
import fnmatch
import re
from contextlib import ExitStack
from dataclasses import replace
from functools import cache, partial
from itertools import chain, islice, pairwise
from pathlib import Path

from ..agent.types import AgentTool, ToolContext, ToolResult, image_result
from ..execution import FileAccessDenied, HostContext
from ..file_access import IGNORE_DIRS, MAX_WALK_FILES, resolve_read_path, resolve_write_path
from ..i18n import english
from ..paths import file_lock
from .output_text import MAX_BYTES, MAX_LINES, SearchContext, compile_search, file_line_window, literal_bytes

BOM = "\ufeff"
MAX_GREP_FILE_BYTES = 5 * 1024 * 1024
MAX_EDIT_BYTES = 20 * 1024 * 1024
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

def _display(p: Path, cwd: Path) -> str:
    try:
        return str(p.relative_to(cwd))
    except ValueError:
        return str(p)


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


def _read(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        p = resolve_read_path(args["path"], ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    access.check_read(p)
    if not p.exists():
        return ToolResult.error(english("tools.fs.file_missing", path=args["path"]))
    if p.is_dir():
        return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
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
        offset = max(1, int(args.get("offset") or 1))
        limit = min(int(args.get("limit") or MAX_LINES), MAX_LINES)
        with access.open_read(p) as (stream, _):
            first = stream.read(8192)
            if b"\x00" in first:
                return ToolResult.error(english("tools.fs.binary", path=args["path"]))
            if len(first) < 8192:
                total, lines = file_line_window(first, offset)
            else:
                blocks = chain((first,), iter(partial(stream.read, 64 * 1024), b""))
                total, lines = file_line_window(blocks, offset, limit if limit > 0 else None)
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
        limit = len(range(total)[offset - 1:offset - 1 + limit])
    for lineno, line in enumerate(lines[:limit], offset):
        formatted = f"{lineno}|{line}"
        line_bytes = len(formatted.encode("utf-8"))
        reserve = footer_bytes if total is None or lineno < total else 0
        if size + line_bytes + reserve > MAX_BYTES:
            break
        size += line_bytes
        chunk.append(formatted)
    if not chunk and total != 0:
        return ToolResult.error(english("tools.fs.long_line", line=offset, max_kb=MAX_BYTES // 1024, path=args["path"]))
    text = "".join(chunk)
    end = offset + len(chunk) - 1
    if total is None or end < total:
        text += footer(end)
    return ToolResult.text(
        text or english("tools.fs.empty"), details={"path": str(p), "lines": [offset, end], "total": total}
    )


READ = AgentTool.builtin(
    "read", _read,
    {
        "path": {"type": "string"},
        "offset": {"type": "integer", "minimum": 1},
        "limit": {"type": "integer", "minimum": 1},
    },
    required=["path"],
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
    "present_file", _present_file,
    {
        "path": {"type": "string", "minLength": 1},
    },
    required=["path"],
    additional_properties=False,
    side_effect="read",
    execution_scope="file",
)


# ---------------------------------------------------------------------------
# write
# ---------------------------------------------------------------------------


def _write(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        p = resolve_write_path(args["path"], ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    data = args["content"].encode("utf-8", errors="replace")
    with file_lock(p):
        try:
            with access.open_mutation(p, create=True) as (stream, existed, commit):
                stream.write(data)
                stream.truncate()
                commit()
        except IsADirectoryError:
            return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
    n = len(data)
    verb = english("tools.fs.overwrite") if existed else english("tools.fs.create")
    return ToolResult.text(
        english("tools.fs.written", verb=verb, path=_display(p, Path(ctx.cwd).resolve()), size=n),
        details={"path": str(p), "created": not existed},
    )


WRITE = AgentTool.builtin(
    "write", _write,
    {
        "path": {"type": "string"},
        "content": {"type": "string"},
    },
    required=["path", "content"],
    execution_scope="file",
)

# ---------------------------------------------------------------------------
# edit
# ---------------------------------------------------------------------------

_CHAR_MAP = str.maketrans({
    char: normal
    for normal, variants in {
        "'": "‘’‚‛",
        '"': "“”„",
        "-": "–—−",
        " ": "\u00a0\u2009\u202f\u3000",
    }.items()
    for char in variants
})


def _matching_spans(text: str, needle: str) -> list[tuple[int, int]]:
    spans = []
    start = text.find(needle)
    while start >= 0:
        spans.append((start, start + len(needle)))
        start = text.find(needle, start + 1)
    return spans


def _locate(content: str, old: str) -> tuple[list[tuple[int, int]], str]:
    """Find spans of `old` in `content`. Exact first, then tolerant matching."""
    spans = _matching_spans(content, old)
    if spans:
        return spans, "exact"
    # 1:1 character normalization keeps offsets aligned
    nc, no = content.translate(_CHAR_MAP), old.translate(_CHAR_MAP)
    spans = _matching_spans(nc, no)
    if spans:
        return spans, "normalized"
    # line-based match ignoring trailing whitespace
    c_lines = nc.split("\n")
    ends_with_newline = no.endswith("\n")
    key = [line.rstrip() for line in no.removesuffix("\n").split("\n")]
    starts = [0]
    for line in c_lines:
        starts.append(starts[-1] + len(line) + 1)
    norm = [line.rstrip() for line in c_lines]
    for i in range(len(c_lines) - len(key) + 1):
        if norm[i] == key[0] and norm[i : i + len(key)] == key:
            end = starts[i + len(key)] - 1  # the newline ending the last matched line, or end of file
            if ends_with_newline and end < len(content):
                end += 1  # old_text covered that newline too; new_text supplies its own
            spans.append((starts[i], end))
    return spans, "whitespace" if spans else ""


def _prepare_edit(args: dict) -> dict:
    import json

    a = dict(args)
    if isinstance(a.get("edits"), str):
        try:
            a["edits"] = json.loads(a["edits"])
        except json.JSONDecodeError:
            pass
    aliases = {"oldText": "old_text", "newText": "new_text"}
    top = {key: a.pop(key) for key in (*aliases, *aliases.values()) if key in a}
    if top and "edits" not in a:
        a["edits"] = [top]
    if isinstance(a.get("edits"), list):
        def canonical(edit):
            if not isinstance(edit, dict):
                return edit
            fields = dict(edit)
            for alias, key in aliases.items():
                if alias in fields:
                    fields.setdefault(key, fields.pop(alias))
            return fields

        a["edits"] = [canonical(edit) for edit in a["edits"]]
    return a


def _raw_offsets(raw: str, offsets):
    """Map sorted LF-normalized boundaries back to offsets in the original file."""
    crlfs = (m.start() for m in re.finditer("\r\n", raw))
    cr = next(crlfs, None)
    removed = 0
    for offset in offsets:
        while cr is not None and cr - removed < offset:
            removed += 1
            cr = next(crlfs, None)
        yield offset + removed


def _edit_diff(raw: str, updated: str, name: str) -> str:
    before, after = raw.splitlines(keepends=True), updated.splitlines(keepends=True)
    common = min(len(before), len(after))
    first = 0
    while first < common and before[first] == after[first]:
        first += 1
    last = 0
    while last < common - first and before[-1 - last] == after[-1 - last]:
        last += 1
    # Only changed lines and their two lines of context need sequence alignment.
    start = max(0, first - 2)
    trim = max(0, last - 2)
    diff = difflib.unified_diff(before[start:len(before) - trim], after[start:len(after) - trim],
                                "a/" + name, "b/" + name, n=2)
    pieces = []
    remaining = 20_000
    for line in diff:
        if start and line.startswith("@@ "):
            line = re.sub(r"([+-])(\d+)", lambda m: m[1] + str(start + int(m[2])), line)
        pieces.append(line[:remaining])
        remaining -= len(pieces[-1])
        if not remaining:
            break
    return "".join(pieces)


def _edit(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        p = resolve_write_path(args["path"], ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    access.check_write(p)
    with file_lock(p), ExitStack() as stack:
        try:
            stream, _, commit = stack.enter_context(
                access.open_mutation(p, create=False, max_read_bytes=MAX_EDIT_BYTES)
            )
        except FileNotFoundError:
            return ToolResult.error(english("tools.fs.file_missing", path=args["path"]))
        except IsADirectoryError:
            return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
        except ValueError as error:
            return ToolResult.error(str(error))
        raw = stream.read().decode("utf-8")
        bom = raw.startswith(BOM)
        if bom:
            raw = raw[1:]
        content = raw.replace("\r\n", "\n")
        spans: list[tuple[int, int, str]] = []
        fallback_notes = []
        for n, e in enumerate(args["edits"], 1):
            old = (e.get("old_text") or "").replace("\r\n", "\n")
            new = e["new_text"].replace("\r\n", "\n")
            if not old:
                return ToolResult.error(english("tools.fs.edit_empty", index=n))
            found, how = _locate(content, old)
            if not found:
                return ToolResult.error(english("tools.fs.edit_missing", index=n, path=args["path"]))
            if len(found) > 1:
                lines = [str(content.count("\n", 0, start) + 1) for start, _ in found[:5]]
                if len(found) > len(lines):
                    lines.append("…")
                return ToolResult.error(
                    english("tools.fs.edit_ambiguous", index=n, count=len(found), path=args["path"], lines=", ".join(lines))
                )
            start, end = found[0]
            if how != "exact":
                first = content.count("\n", 0, start) + 1
                last = first + content.count("\n", start, end - 1)
                fallback_notes.append(english("tools.fs.edit_match_" + how, index=n, first=first, last=last))
            spans.append((start, end, new))
        spans.sort()
        if any(left[1] > right[0] for left, right in pairwise(spans)):
            return ToolResult.error(english("tools.fs.edit_overlap"))
        offsets = _raw_offsets(raw, (pos for start, end, _ in spans for pos in (start, end)))
        pieces = []
        previous_end = 0
        for start, end, replacement in spans:
            raw_start, raw_end = next(offsets), next(offsets)
            if replacement == content[start:end]:
                replacement = raw[raw_start:raw_end]
            elif "\n" in replacement:
                # Use the first affected line's terminator, or the preceding one at EOF.
                newline = raw.find("\n", raw_start)
                if newline < 0:
                    newline = raw.rfind("\n", 0, raw_start)
                if newline > 0 and raw[newline - 1] == "\r":
                    replacement = replacement.replace("\n", "\r\n")
            pieces.extend((raw[previous_end:raw_start], replacement))
            previous_end = raw_end
        pieces.append(raw[previous_end:])
        updated = "".join(pieces)
        if updated == raw:
            return ToolResult.error(english("tools.fs.edit_unchanged"))
        final = (BOM if bom else "") + updated
        stream.seek(0)
        stream.write(final.encode("utf-8", errors="replace"))
        stream.truncate()
        commit()
    return ToolResult.text(
        english(
            "tools.fs.edited",
            path=_display(p, Path(ctx.cwd).resolve()),
            count=len(spans),
            replacements=english("tools.fs.replacements" if len(spans) > 1 else "tools.fs.replacement"),
        ) + "".join("\n" + note for note in fallback_notes),
        details={"path": str(p), "diff": _edit_diff(raw, updated, p.name)},
    )


EDIT = AgentTool.builtin(
    "edit", _edit,
    {
        "path": {"type": "string"},
        "edits": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["old_text", "new_text"],
            },
        },
    },
    required=["path", "edits"],
    execution_scope="file",
    prepare_arguments=_prepare_edit,
)


def make_file_tool(tool: AgentTool, execution) -> AgentTool:
    """Bind file operations to an immutable caller-owned execution context."""
    def execute(args, ctx):
        access = execution(ctx)
        try:
            result = tool.execute(args, ctx, access=access)
        except FileAccessDenied as error:
            facts = {**access.describe(), "kind": "resource_denied", "dimension": error.dimension,
                     "target": error.target, "payload_started": False,
                     "side_effects": "unknown" if tool.name in {"write", "edit"} else "none"}
            return ToolResult.error(str(error), details={"status": "resource_denied", "boundary": facts})
        result.details = {**(result.details or {}), "boundary": {
            **access.describe(), "payload_started": True,
            "side_effects": "possible" if tool.name in {"write", "edit"} else "none",
        }}
        return result

    return replace(tool, execute=execute, execution_scope="file")

# ---------------------------------------------------------------------------
# glob / grep
# ---------------------------------------------------------------------------


def _collapse_glob(pattern: str) -> tuple[str, ...]:
    raw = pattern.split("/")
    if len(raw) == 1:
        raw = ["**", pattern]
    collapsed: list[str] = []
    for seg in raw:
        if seg == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(seg)
    return tuple(collapsed)


def glob_match(path: str, pattern: str) -> bool:
    """Match a ``/``-separated path against a glob in O(N*M) time.

    ``*``, ``?`` and ``[...]`` stay within one path segment; consecutive ``**``
    segments are collapsed to prevent exponential backtracking. A pattern without
    ``/`` matches the file name at any depth.
    """
    return _match_segments(path, _collapse_glob(pattern))


def _match_segments(path: str, segments: tuple[str, ...]) -> bool:
    if len(segments) == 2 and segments[0] == "**":
        return fnmatch.fnmatchcase(path.rpartition("/")[2], segments[1])
    parts = path.split("/")

    @cache
    def match(pi: int, si: int) -> bool:
        if si == len(segments):
            return pi == len(parts)
        head = segments[si]
        if head == "**":
            if si + 1 == len(segments):
                return pi < len(parts)
            return match(pi, si + 1) or (pi < len(parts) and match(pi + 1, si))
        return pi < len(parts) and fnmatch.fnmatchcase(parts[pi], head) and match(pi + 1, si + 1)

    return match(0, 0)


def _walk(access, base: Path, args: dict, notices: list[str]):
    include_ignored = bool(args.get("include_ignored"))
    entries = iter(access.walk_files(base, {".git"} if include_ignored else IGNORE_DIRS,
                                     max_files=MAX_WALK_FILES + 1, respect_gitignore=not include_ignored))
    yield from islice(entries, MAX_WALK_FILES)
    if next(entries, None) is not None:
        notices.append(english("tools.fs.scan_incomplete", limit=MAX_WALK_FILES))


def _glob(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        base = resolve_read_path(args.get("path") or ".", ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    access.check_read(base)
    if not base.is_dir():
        return ToolResult.error(english("tools.fs.not_directory", path=args.get("path")))
    segments = _collapse_glob(args["pattern"])
    notices = []
    basename_only = len(segments) == 2 and segments[0] == "**"
    hits = []
    for path, info in _walk(access, base, args, notices):
        candidate = path.name if basename_only else path.relative_to(base).as_posix()
        if _match_segments(candidate, segments):
            hits.append((path, info.st_mtime if info is not None else 0))
    hits.sort(key=lambda hit: hit[1], reverse=True)
    limit = 200
    cwd = Path(ctx.cwd).resolve()
    lines = [_display(path, cwd) for path, _ in hits[:limit]]
    if not lines:
        lines.append(english("tools.fs.no_matches"))
    if len(hits) > limit:
        lines.append(english("tools.fs.more_matches", count=len(hits) - limit))
    return ToolResult.text("\n".join(notices + lines), details={"count": len(hits)})


GLOB = AgentTool.builtin(
    "glob", _glob,
    {
        "pattern": {"type": "string"},
        "path": {"type": "string"},
        "include_ignored": {"type": "boolean"},
    },
    required=["pattern"],
    side_effect="read",
    execution_scope="file",
)


def _grep_lines(raw: bytes):
    """Split complete chunks lazily, preserving Unicode and CRLF line boundaries."""
    start = 0
    while start < len(raw):
        # LF terminates a line even after CR and never splits a UTF-8 code point.
        newline = raw.find(b"\n", start + 16 * 1024)
        stop = len(raw) if newline < 0 else newline + 1
        yield from raw[start:stop].decode("utf-8", errors="replace").splitlines()
        start = stop


def _grep(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        rx = compile_search(args["pattern"], fixed_strings=bool(args.get("fixed_strings")),
                            ignore_case=bool(args.get("ignore_case")))
    except re.error as e:
        return ToolResult.error(english("tools.fs.regex", error=e))
    mode = args.get("mode") or "content"
    if mode not in {"content", "files", "count"}:
        return ToolResult.error(english("tools.fs.invalid_mode", mode=mode))
    try:
        base = resolve_read_path(args.get("path") or ".", ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    access.check_read(base)
    base_is_dir = base.is_dir()
    if not base_is_dir and not base.exists():
        return ToolResult.error(english("tools.fs.file_missing", path=args.get("path") or "."))
    notices = []
    files = [base] if base.is_file() else (path for path, _ in _walk(access, base, args, notices))
    cwd = Path(ctx.cwd).resolve()
    glob_segments = _collapse_glob(args["glob"]) if args.get("glob") else ()
    ctxn = int(args.get("context") or 0)
    limit = int(args.get("limit") or 100)
    out: list[str] = []
    matches = 0
    file_hits = 0
    skipped_large = 0
    needle = literal_bytes(args["pattern"], fixed_strings=bool(args.get("fixed_strings")),
                           ignore_case=bool(args.get("ignore_case")))
    unreadable = 0
    for f in files:
        if glob_segments:
            rel = f.relative_to(base).as_posix() if base_is_dir else f.name
            if not _match_segments(rel, glob_segments):
                continue
        try:
            raw = access.read_bytes(f, max_bytes=MAX_GREP_FILE_BYTES)
            if raw is None or len(raw) > MAX_GREP_FILE_BYTES:
                skipped_large += 1
                continue
        except FileAccessDenied:
            raise
        except OSError as error:
            if not base_is_dir:
                return ToolResult.error(str(error))
            unreadable += 1
            continue
        if b"\x00" in raw[:8192] or (needle is not None and needle not in raw):
            continue
        lines = _grep_lines(raw)
        path = _display(f, cwd)
        if mode in {"files", "count"}:
            matching = (line for line in lines if rx.search(line))
            if next(matching, None) is not None:
                file_hits += 1
                if file_hits > limit:
                    break
                if mode == "count":
                    count = 1 + sum(1 for _ in matching)
                    matches += count
                    out.append(f"{path}:{count}")
                else:
                    out.append(path)
            continue
        context = SearchContext(max(0, min(ctxn, len(raw))))
        for number, line in enumerate(lines, 1):
            match = rx.search(line)
            if match is not None:
                matches += 1
                if matches > limit:
                    break
            elif not ctxn:
                continue
            out.extend(f"{path}{sep}{n}{sep}{text}" for n, sep, text in context.rows(number, line, match))
        if matches > limit:
            break
    if not out:
        out.append(english("tools.fs.no_matches"))
    if mode in {"files", "count"}:
        if file_hits > limit:
            out.append(english("tools.fs.file_limit", limit=limit))
        details = {"files": min(file_hits, limit), "mode": mode}
        if mode == "count":
            details["matches"] = matches
    else:
        if matches > limit:
            out.append(english("tools.fs.match_limit", limit=limit))
        details = {"matches": min(matches, limit), "mode": "content"}
    if skipped_large:
        out.append(english("tools.fs.grep_skipped_large", count=skipped_large, mib=MAX_GREP_FILE_BYTES // (1024 * 1024)))
    if unreadable:
        out.append(english("tools.fs.grep_unreadable", count=unreadable))
        details["unreadable_files"] = unreadable
    return ToolResult.text("\n".join(notices + out), details=details)


GREP = AgentTool.builtin(
    "grep", _grep,
    {
        "pattern": {"type": "string"},
        "path": {"type": "string"},
        "glob": {"type": "string"},
        "mode": {"type": "string", "enum": ["content", "files", "count"]},
        "fixed_strings": {"type": "boolean"},
        "ignore_case": {"type": "boolean"},
        "context": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1},
        "include_ignored": {"type": "boolean"},
    },
    required=["pattern"],
    side_effect="read",
    execution_scope="file",
)
