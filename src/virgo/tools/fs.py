"""Broker file and delivery tools (pure Python, enforced by PermissionPolicy)."""

from __future__ import annotations

import base64
import difflib
import fnmatch
import re
import threading
from collections import deque
from contextlib import ExitStack
from dataclasses import replace
from functools import cache
from pathlib import Path

from ..agent.types import AgentTool, ToolContext, ToolResult, image_result
from ..execution import FileAccessDenied, HostContext
from ..file_access import IGNORE_DIRS, MAX_WALK_FILES, resolve_read_path, resolve_write_path
from .output import MAX_BYTES, MAX_LINES, search_excerpt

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

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def file_lock(path: Path) -> threading.Lock:
    """Serialize mutations of the same file when tools run in parallel."""
    with _locks_guard:
        return _locks.setdefault(str(path), threading.Lock())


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
        return ToolResult.error(ctx.t("tools.fs.file_missing", path=args["path"]))
    if p.is_dir():
        return ToolResult.error(ctx.t("tools.fs.is_directory", path=args["path"]))
    try:
        mime = IMAGE_TYPES.get(p.suffix.lower())
        if mime:
            limit = 5 * 1024 * 1024
            raw = access.read_bytes(p, max_bytes=limit)
            if raw is None or len(raw) > limit:
                return ToolResult.error(ctx.t("tools.fs.large_image"))
            return image_result(base64.b64encode(raw).decode(), mime, ctx.t("tools.fs.image", name=p.name))
        raw = access.read_bytes(p)
    except FileNotFoundError:
        return ToolResult.error(ctx.t("tools.fs.file_missing", path=args["path"]))
    except IsADirectoryError:
        return ToolResult.error(ctx.t("tools.fs.is_directory", path=args["path"]))
    if b"\x00" in raw[:8192]:
        return ToolResult.error(ctx.t("tools.fs.binary", path=args["path"]))
    lines = raw.decode("utf-8", errors="replace").splitlines(keepends=True)
    total = len(lines)
    offset = max(1, int(args.get("offset") or 1))
    limit = int(args.get("limit") or MAX_LINES)
    if offset > max(total, 1):
        return ToolResult.error(ctx.t("tools.fs.offset", offset=offset, total=total))
    footer_bytes = (
        len(ctx.t("tools.fs.page", offset=offset, end=total, total=total, next_offset=total + 1).encode("utf-8"))
        if offset <= total
        else 0
    )
    chunk, size = [], 0
    for idx, line in enumerate(lines[offset - 1 : offset - 1 + min(limit, MAX_LINES)]):
        lineno = offset + idx
        formatted = f"{lineno}|{line}"
        line_bytes = len(formatted.encode("utf-8"))
        reserve = footer_bytes if lineno < total else 0
        if size + line_bytes + reserve > MAX_BYTES:
            break
        size += line_bytes
        chunk.append(formatted)
    if not chunk and lines:
        n = offset
        return ToolResult.error(
            ctx.t("tools.fs.long_line", line=n, max_kb=MAX_BYTES // 1024, path=args["path"])
        )
    text = "".join(chunk)
    end = offset + len(chunk) - 1
    if end < total:
        text += ctx.t("tools.fs.page", offset=offset, end=end, total=total, next_offset=end + 1)
    return ToolResult.text(
        text or ctx.t("tools.fs.empty"), details={"path": str(p), "lines": [offset, end], "total": total}
    )


READ = AgentTool(
    name="read",
    label="Read",
    description=(
        "Read a text file (or an image). Prefixes each text line with '<line>|' (omit this prefix in edit). "
        f"Returns at most {MAX_LINES} lines / {MAX_BYTES // 1024}KB per call; "
        "use offset (1-based line number) and limit to page through larger files."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "File path, relative to the working directory or absolute",
            },
            "offset": {"type": "integer", "minimum": 1, "description": "1-based line to start from"},
            "limit": {"type": "integer", "minimum": 1, "description": "Maximum number of lines"},
        },
        "required": ["path"],
    },
    execute=_read,
    side_effect="read",
    execution_scope="file",
    i18n_key="tools.read",
)


def _present_file(args: dict, ctx: ToolContext, *, access) -> ToolResult:
    try:
        path = resolve_read_path(args["path"], ctx.cwd)
        if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in str(path)):
            return ToolResult.error(ctx.t("tools.present_file.control"))
        # A zero-byte budget still opens and checks the regular file, including empty files.
        access.read_bytes(path, max_bytes=0)
    except FileAccessDenied:
        raise
    except (OSError, ValueError) as error:
        return ToolResult.error(ctx.t("tools.present_file.failed", error=error))
    return ToolResult.text(str(path), details={"presented_file": str(path)})


PRESENT_FILE = AgentTool(
    name="present_file",
    label="Present file",
    description="Present a finished local file to the user. Pass its exact path after saving and verifying it. The UI displays the confirmed absolute path.",
    parameters={"type": "object", "properties": {"path": {"type": "string", "minLength": 1}},
                "required": ["path"], "additionalProperties": False},
    execute=_present_file,
    side_effect="read",
    execution_scope="file",
    i18n_key="tools.present_file",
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
            return ToolResult.error(ctx.t("tools.fs.is_directory", path=args["path"]))
    n = len(data)
    verb = ctx.t("tools.fs.overwrite") if existed else ctx.t("tools.fs.create")
    return ToolResult.text(
        ctx.t("tools.fs.written", verb=verb, path=_display(p, Path(ctx.cwd).resolve()), size=n),
        details={"path": str(p), "created": not existed},
    )


WRITE = AgentTool(
    name="write",
    label="Write",
    description="Create or overwrite a file with the given content. Parent directories are created.",
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
        "required": ["path", "content"],
    },
    execute=_write,
    execution_scope="file",
    i18n_key="tools.write",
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
    old = a.pop("old_text", a.pop("oldText", None))
    new = a.pop("new_text", a.pop("newText", None))
    if old is not None and "edits" not in a:
        a["edits"] = [{"old_text": old, "new_text": new or ""}]
    if isinstance(a.get("edits"), list):
        a["edits"] = [
            {
                "old_text": e.get("old_text", e.get("oldText")),
                "new_text": e.get("new_text", e.get("newText", "")),
            }
            if isinstance(e, dict)
            else e
            for e in a["edits"]
        ]
    return a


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
            return ToolResult.error(ctx.t("tools.fs.file_missing", path=args["path"]))
        except IsADirectoryError:
            return ToolResult.error(ctx.t("tools.fs.is_directory", path=args["path"]))
        except ValueError as error:
            return ToolResult.error(str(error))
        raw = stream.read().decode("utf-8")
        # No newline translation: CRLF is preserved explicitly.
        bom = raw.startswith(BOM)
        if bom:
            raw = raw[1:]
        crlf = "\r\n" in raw
        content = raw.replace("\r\n", "\n")
        spans: list[tuple[int, int, str]] = []
        fallback_notes = []
        for n, e in enumerate(args["edits"], 1):
            old = (e.get("old_text") or "").replace("\r\n", "\n")
            new = (e.get("new_text") or "").replace("\r\n", "\n")
            if not old:
                return ToolResult.error(ctx.t("tools.fs.edit_empty", index=n))
            found, how = _locate(content, old)
            if not found:
                return ToolResult.error(ctx.t("tools.fs.edit_missing", index=n, path=args["path"]))
            if len(found) > 1:
                return ToolResult.error(
                    ctx.t("tools.fs.edit_ambiguous", index=n, count=len(found), path=args["path"])
                )
            start, end = found[0]
            if how != "exact":
                first = content.count("\n", 0, start) + 1
                last = first + content.count("\n", start, end - 1)
                fallback_notes.append(ctx.t("tools.fs.edit_match_" + how, index=n, first=first, last=last))
            spans.append((start, end, new))
        spans.sort()
        pieces = []
        previous_end = 0
        for start, end, replacement in spans:
            if start < previous_end:
                return ToolResult.error(ctx.t("tools.fs.edit_overlap"))
            pieces.extend((content[previous_end:start], replacement))
            previous_end = end
        pieces.append(content[previous_end:])
        updated = "".join(pieces)
        if updated == content:
            return ToolResult.error(ctx.t("tools.fs.edit_unchanged"))
        final = updated.replace("\n", "\r\n") if crlf else updated
        final = (BOM if bom else "") + final
        stream.seek(0)
        stream.write(final.encode("utf-8", errors="replace"))
        stream.truncate()
        commit()
    diff = "".join(
        difflib.unified_diff(
            content.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            "a/" + p.name,
            "b/" + p.name,
            n=2,
        )
    )
    return ToolResult.text(
        ctx.t(
            "tools.fs.edited",
            path=_display(p, Path(ctx.cwd).resolve()),
            count=len(spans),
            replacements=ctx.t("tools.fs.replacements" if len(spans) > 1 else "tools.fs.replacement"),
        ) + "".join("\n" + note for note in fallback_notes),
        details={"path": str(p), "diff": diff[:20000]},
    )


EDIT = AgentTool(
    name="edit",
    label="Edit",
    description=(
        "Replace unique, non-overlapping spans in one file. Matches exact text first, then normalizes "
        "selected punctuation and spaces, then ignores trailing whitespace on whole lines. "
        "Fallback matches report the original line range."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "edits": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {"old_text": {"type": "string"}, "new_text": {"type": "string"}},
                    "required": ["old_text", "new_text"],
                },
            },
        },
        "required": ["path", "edits"],
    },
    execute=_edit,
    execution_scope="file",
    prepare_arguments=_prepare_edit,
    i18n_key="tools.edit",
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


def _walk(access, base: Path, args: dict):
    include_ignored = bool(args.get("include_ignored"))
    return access.walk_files(base, {".git"} if include_ignored else IGNORE_DIRS,
                             max_files=MAX_WALK_FILES, respect_gitignore=not include_ignored)


def _glob(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        base = resolve_read_path(args.get("path") or ".", ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    access.check_read(base)
    if not base.is_dir():
        return ToolResult.error(ctx.t("tools.fs.not_directory", path=args.get("path")))
    segments = _collapse_glob(args["pattern"])
    hits = [
        (path, info.st_mtime if info is not None else 0)
        for path, info in _walk(access, base, args)
        if _match_segments(path.relative_to(base).as_posix(), segments)
    ]
    hits.sort(key=lambda hit: hit[1], reverse=True)
    limit = 200
    cwd = Path(ctx.cwd).resolve()
    lines = [_display(path, cwd) for path, _ in hits[:limit]]
    if not lines:
        return ToolResult.text(ctx.t("tools.fs.no_matches"))
    if len(hits) > limit:
        lines.append(ctx.t("tools.fs.more_matches", count=len(hits) - limit))
    return ToolResult.text("\n".join(lines), details={"count": len(hits)})


GLOB = AgentTool(
    name="glob",
    label="Glob",
    description="Find files by glob pattern (e.g. '**/*.py', 'src/**/test_*.ts'), newest first. "
    "Returns up to 200 paths. Respects .gitignore by default and always skips .git.",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string", "description": "Directory to search"},
            "include_ignored": {
                "type": "boolean",
                "description": "Include files ignored by .gitignore and default skip directories (still skips .git)",
            },
        },
        "required": ["pattern"],
    },
    execute=_glob,
    side_effect="read",
    execution_scope="file",
    i18n_key="tools.glob",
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
    flags = re.IGNORECASE if args.get("ignore_case") else 0
    raw_pattern = args["pattern"]
    pattern_text = re.escape(raw_pattern) if args.get("fixed_strings") else raw_pattern
    try:
        rx = re.compile(pattern_text, flags)
    except re.error as e:
        return ToolResult.error(ctx.t("tools.fs.regex", error=e))
    mode = args.get("mode") or "content"
    if mode not in {"content", "files", "count"}:
        return ToolResult.error(ctx.t("tools.fs.invalid_mode", mode=mode))
    try:
        base = resolve_read_path(args.get("path") or ".", ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    access.check_read(base)
    base_is_dir = base.is_dir()
    if not base_is_dir and not base.exists():
        return ToolResult.error(ctx.t("tools.fs.file_missing", path=args.get("path") or "."))
    files = [base] if base.is_file() else (path for path, _ in _walk(access, base, args))
    cwd = Path(ctx.cwd).resolve()
    glob_segments = _collapse_glob(args["glob"]) if args.get("glob") else ()
    ctxn = int(args.get("context") or 0)
    limit = int(args.get("limit") or 100)
    out: list[str] = []
    matches = 0
    file_hits = 0
    skipped_large = 0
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
            continue
        if b"\x00" in raw[:8192]:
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
        before = deque(maxlen=max(0, min(ctxn, len(raw))))
        after = 0
        for number, line in enumerate(lines, 1):
            match = rx.search(line)
            if match is not None:
                matches += 1
                if matches > limit:
                    break
                out.extend(f"{path}-{n}-{search_excerpt(text)}" for n, text in before)
                before.clear()
                out.append(f"{path}:{number}:{search_excerpt(line, match)}")
                after = ctxn
            elif after > 0:
                out.append(f"{path}-{number}-{search_excerpt(line)}")
                after -= 1
            elif ctxn > 0:
                before.append((number, line))
        if matches > limit:
            break
    if not out:
        out.append(ctx.t("tools.fs.no_matches"))
    if mode in {"files", "count"}:
        if file_hits > limit:
            out.append(ctx.t("tools.fs.file_limit", limit=limit))
        details = {"files": min(file_hits, limit), "mode": mode}
        if mode == "count":
            details["matches"] = matches
    else:
        if matches > limit:
            out.append(ctx.t("tools.fs.match_limit", limit=limit))
        details = {"matches": min(matches, limit), "mode": "content"}
    if skipped_large:
        out.append(ctx.t("tools.fs.grep_skipped_large", count=skipped_large, mib=MAX_GREP_FILE_BYTES // (1024 * 1024)))
    return ToolResult.text("\n".join(out), details=details)


GREP = AgentTool(
    name="grep",
    label="Grep",
    description="Search file contents with a Python regular expression (or literal string when fixed_strings=true). "
    "Skips binary files and files over 5 MiB. Directory searches respect .gitignore by default. Output depends on mode: 'content' ('path:line:text', default), "
    "'files' (matching paths), or 'count' ('path:count').",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string", "description": "File or directory (default: working directory)"},
            "glob": {"type": "string", "description": "Only search files matching this glob, e.g. '*.py'"},
            "mode": {
                "type": "string",
                "enum": ["content", "files", "count"],
                "description": "Output mode: 'content' (matching lines, default), 'files' (matching file paths), or 'count' (match count per file)",
            },
            "fixed_strings": {
                "type": "boolean",
                "description": "Treat pattern as a literal string instead of a regular expression",
            },
            "ignore_case": {"type": "boolean"},
            "context": {"type": "integer", "minimum": 0, "description": "Lines of context around matches"},
            "limit": {
                "type": "integer", "minimum": 1,
                "description": "Maximum matching lines in content mode or matching files in files/count mode (default 100).",
            },
            "include_ignored": {
                "type": "boolean",
                "description": "Include files ignored by .gitignore and default skip directories (still skips .git)",
            },
        },
        "required": ["pattern"],
    },
    execute=_grep,
    side_effect="read",
    execution_scope="file",
    i18n_key="tools.grep",
)
