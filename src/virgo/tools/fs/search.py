"""File discovery and Hashline search with ripgrep and Broker walk backends."""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import threading
from collections import Counter, deque
from contextlib import closing, contextmanager
from functools import cache, lru_cache

from ...agent.types import AgentTool, ToolResult
from ...execution import HostContext
from ...file_access import IGNORE_DIRS, resolve_read_path
from ...i18n import english
from ..output_text import compile_search, search_excerpt
from ._common import MAX_GREP_FILE_BYTES, display_path, file_errors, get_max_walk_files, line_hash

_LF_ROW = re.compile(r"[^\n]*\n|[^\n]+")
_LF_ROW_BYTES = re.compile(rb"[^\n]*\n|[^\n]+")


@lru_cache(maxsize=256)
def _variants(pattern):
    pending, result = [pattern.replace("\\", "/")], []
    while pending:
        item = pending.pop()
        group = re.search(r"\{([^{}]*,[^{}]*)\}", item)
        if group:
            pending.extend(item[:group.start()] + part + item[group.end():] for part in group[1].split(","))
            if len(pending) + len(result) > 64:
                raise ValueError("Glob exceeds 64 brace expansions.")
        else:
            parts = tuple(item.removeprefix("./").strip("/").split("/"))
            result.append(("**", *parts) if len(parts) == 1 and not item.startswith("./") else parts)
    return result


def glob_match(path: str, pattern: str) -> bool:
    parts = path.replace("\\", "/").split("/")

    @cache
    def match(i, segments):
        if not segments:
            return i == len(parts)
        if segments[0] == "**":
            if len(segments) == 1:
                return i < len(parts)
            return match(i, segments[1:]) or (i < len(parts) and match(i + 1, segments))
        return i < len(parts) and fnmatch.fnmatchcase(parts[i], segments[0]) and match(i + 1, segments[1:])

    return any(match(0, variant) for variant in _variants(pattern))


def _can_use_rg(base, access):
    if base.is_dir() and (access.policy.unrestricted or not any(
        root.is_relative_to(base) for root in access.policy.deny_roots("read")
    )):
        return shutil.which("rg")
    return None


@contextmanager
def _rg(executable, base, args, flags, signal):
    cmd = [executable, "--no-config", "--no-follow", "--hidden", "--glob", "!.git"]
    if args.get("include_ignored"):
        cmd += ["--no-ignore"]
    else:
        cmd += ["--no-require-git"]
        for name in sorted(IGNORE_DIRS - {".git"}):
            cmd += ["--glob", f"!**/{name}/**"]
    process = subprocess.Popen(cmd + flags, cwd=base, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    done = threading.Event()

    def cancel():
        while not done.wait(0.025):
            if signal.is_set():
                process.kill()
                return

    watcher = threading.Thread(target=cancel, daemon=True)
    watcher.start()
    try:
        def output():
            if "--null" in flags:
                pending = b""
                while block := process.stdout.read1(65536):
                    *entries, pending = (pending + block).split(b"\0")
                    yield from entries
            else:
                yield from process.stdout
            if process.wait() == 2:
                raise OSError("ripgrep could not complete the search")
        yield output()
    finally:
        done.set()
        process.kill()
        process.stdout.close()
        process.wait()
        watcher.join()


def _walk(base, args, access, ctx, notices, dirs=False):
    ignored = args.get("include_ignored", False)
    maximum = get_max_walk_files()
    paths = access.walk_files(base, {".git"} if ignored else IGNORE_DIRS, max_files=maximum + 1,
                              max_depth=args.get("max_depth"), need_stat="entry", include_directories=dirs,
                              respect_gitignore=not ignored, signal=ctx.signal,
                              on_directory_error=lambda _: notices.update(["directories"]))
    for i, (path, entry) in enumerate(paths):
        if i >= maximum:
            notices["limit"] = maximum
            break
        try:
            if entry is not None:
                regular = entry.is_file(follow_symlinks=False)
                directory = dirs and entry.is_dir(follow_symlinks=False)
            else:
                mode = path.lstat().st_mode
                regular = stat.S_ISREG(mode)
                directory = dirs and stat.S_ISDIR(mode)
        except OSError:
            continue
        if regular or directory:
            yield path


def _with_notices(result, notices):
    notes = []
    if limit := notices["limit"]:
        notes.append(english("tools.fs.scan_incomplete", limit=limit))
    if count := notices["directories"]:
        notes.append(f"[Search incomplete. Directories that could not be scanned: {count}]")
    if count := notices["files"]:
        notes.append(f"[Search incomplete. Files that could not be read: {count}]")
    if notes:
        return ToolResult.text("\n".join([*notes, result.as_text()]), details=result.details)
    return result


def _cancelled():
    return ToolResult.error(english("tools.fs.cancelled"), details={"cancelled": True})


def _glob_page(paths, base, args, ctx):
    hits = []
    maximum = get_max_walk_files()
    incomplete = False
    for i, path in enumerate(paths):
        if ctx.signal.is_set():
            return _cancelled()
        if i == maximum:
            incomplete = True
            break
        if glob_match(path.relative_to(base).as_posix(), args["pattern"]):
            info = path.lstat()
            directory = stat.S_ISDIR(info.st_mode)
            if (directory or stat.S_ISREG(info.st_mode)) and (directory or args.get("type") != "directories"):
                name = display_path(path, ctx.cwd)
                if directory:
                    sep = "/" if path.is_relative_to(ctx.cwd) else os.sep
                    if not name.endswith(sep):
                        name += sep
                hits.append((-info.st_mtime_ns, name))
    limit = args.get("limit", 200)
    rows = [name for _, name in sorted(hits)[:limit]] or [english("tools.fs.no_matches")]
    if len(hits) > limit:
        rows.append(english("tools.fs.more_matches", count=len(hits) - limit))
    if incomplete:
        rows.append(english("tools.fs.scan_incomplete", limit=maximum))
    return ToolResult.text("\n".join(rows), details={"count": len(hits)})


@file_errors
def _glob(args, ctx, *, access=None):
    if ctx.signal.is_set():
        return _cancelled()
    access = access or HostContext(ctx.cwd)
    try:
        base = resolve_read_path(args.get("path", "."), ctx.cwd)
        access.check_read(base)
        if not stat.S_ISDIR(base.stat().st_mode):
            return ToolResult.error(english("tools.fs.not_directory", path=base))
        _variants(args["pattern"])
        dirs = args.get("type", "files") != "files"
        if not dirs and (rg := _can_use_rg(base, access)):
            flags = ["--files", "--null"]
            if "max_depth" in args:
                flags += ["--max-depth", str(args["max_depth"])]
            try:
                with _rg(rg, base, args, flags, ctx.signal) as rows:
                    result = _glob_page((base / os.fsdecode(row) for row in rows), base, args, ctx)
                return _cancelled() if ctx.signal.is_set() else result
            except OSError:
                pass
        notices = Counter()
        result = _with_notices(_glob_page(_walk(base, args, access, ctx, notices, dirs), base, args, ctx), notices)
        return _cancelled() if ctx.signal.is_set() else result
    except ValueError as error:
        return ToolResult.error(str(error))


def _json_bytes(field):
    return field["text"].encode() if "text" in field else base64.b64decode(field["bytes"])


def _rg_rows(stream, base, args, ctx):
    for raw in stream:
        if ctx.signal.is_set():
            break
        event = json.loads(raw)
        kind, data = event["type"], event["data"]
        if kind not in {"context", "match", "end"}:
            continue
        path = base / os.fsdecode(_json_bytes(data["path"]))
        if args.get("glob") and not glob_match(path.relative_to(base).as_posix(), args["glob"]):
            continue
        if kind == "end":
            yield path, 0, "", None
            continue
        pos = 0
        matches = iter(data["submatches"])
        hit = next(matches, None)
        payload = _json_bytes(data["lines"])
        for n, m in enumerate(_LF_ROW_BYTES.finditer(payload), data["line_number"]):
            line = m.group(0)
            raw_line = line.removesuffix(b"\n").removesuffix(b"\r")
            span = None
            if hit and hit["start"] <= pos + len(line):
                left, right = max(0, hit["start"] - pos), min(len(raw_line), hit["end"] - pos)
                span = tuple(len(raw_line[:i].decode(errors="replace")) for i in (left, right))
            yield path, n, raw_line.decode(errors="replace"), span
            pos += len(line)
            while hit and hit["end"] <= pos:
                hit = next(matches, None)


def _python_rows(base, directory, access, args, ctx, rx, notices):
    paths = sorted(_walk(base, args, access, ctx, notices)) if directory else [base]
    for path in paths:
        if ctx.signal.is_set():
            break
        rel = path.relative_to(base).as_posix() if directory else path.name
        if args.get("glob") and not glob_match(rel, args["glob"]):
            continue
        try:
            raw = access.read_bytes(path, max_bytes=MAX_GREP_FILE_BYTES, resolved_parent=directory)
        except OSError:
            if directory:
                notices["files"] += 1
                continue
            raise
        large = raw is None or len(raw) > MAX_GREP_FILE_BYTES
        if large or b"\0" in raw:
            if directory:
                continue
            raise ValueError(english("tools.fs.grep_file_large", path=path, mib=5) if large
                             else english("tools.fs.binary", path=path))
        text = raw.decode("utf-8-sig", errors="replace")
        multiline = args.get("multiline")
        hits = rx.finditer(text) if multiline else iter(())
        hit, pos = next(hits, None), 0
        for n, row_match in enumerate(_LF_ROW.finditer(text), 1):
            if ctx.signal.is_set():
                return
            row = row_match.group(0)
            line = row.removesuffix("\n").removesuffix("\r")
            if not multiline:
                hit = rx.search(line)
            span = None
            if hit and (not multiline or hit.start() < pos + len(row) or pos + len(row) == hit.start() == len(text)):
                span = ((max(0, hit.start() - pos), min(len(line), hit.end() - pos)) if multiline else hit.span())
            yield path, n, line, span
            pos += len(row)
            while multiline and hit and hit.start() < pos and hit.end() <= pos:
                if ctx.signal.is_set():
                    return
                hit = next(hits, None)
            if span is not None and args.get("mode") == "files":
                break
        yield path, 0, "", None


def _page(rows, args, ctx):
    mode = args.get("mode", "content")
    context, offset, limit = args.get("context", 0), args.get("offset", 0), args.get("limit", 100)
    before = deque(maxlen=context)
    output = []
    seen = matches = files = per_file = last = after = 0
    for path, n, line, span in rows:
        if ctx.signal.is_set():
            return _cancelled()
        if n == 0:
            if mode == "count" and per_file:
                seen += 1
                if seen > offset:
                    output.append(f"{display_path(path, ctx.cwd)}:{per_file}")
                    matches += per_file
                    files += 1
            per_file = last = after = 0
            before.clear()
        elif mode == "files" and span is not None and not per_file:
            per_file = 1
            seen += 1
            if seen > offset:
                output.append(display_path(path, ctx.cwd))
                files += 1
        elif mode == "count":
            per_file += int(span is not None)
        elif mode == "content":
            if span is None and not context:
                continue
            name = display_path(path, ctx.cwd)
            if span is not None:
                seen += 1
            if span is not None and seen > offset and matches < limit:
                if context and output and (not last or n - context > last + 1):
                    output.append("--")
                output.extend(row for i, row in before if last < i and i >= n - context)
                output.append(f"{name}:{n}:{line_hash(line)}|{search_excerpt(line, span=span)}")
                matches += 1
                last, after = n, n + context
            elif context:
                row = f"{name}-{n}-{search_excerpt(line)}"
                if n <= after:
                    output.append(row)
                    last = n
                before.append((n, row))
        if files == limit or (matches == limit and mode == "content" and (not n or n >= after)):
            break
    details = {"mode": mode}
    if mode != "files":
        details["matches"] = matches
    if mode != "content":
        details["files"] = files
    return ToolResult.text("\n".join(output) or english("tools.fs.no_matches"), details=details)


@file_errors
def _grep(args, ctx, *, access=None):
    access = access or HostContext(ctx.cwd)
    if ctx.signal.is_set():
        return _cancelled()
    try:
        base = resolve_read_path(args.get("path", "."), ctx.cwd)
        access.check_read(base)
        mode = base.stat().st_mode
        directory = stat.S_ISDIR(mode)
        if not directory and not stat.S_ISREG(mode):
            return ToolResult.error(english("tools.fs.grep_unsupported_target", path=base))
        if args.get("mode", "content") not in {"content", "files", "count"}:
            return ToolResult.error(english("tools.fs.invalid_mode", mode=args["mode"]))
        if args.get("context") and args.get("mode", "content") != "content":
            return ToolResult.error("context requires content mode.")
        if rg := _can_use_rg(base, access):
            flags = ["--json", "--line-buffered", "--sort", "path", "--max-filesize", "5M", "--encoding", "utf-8", "--crlf"]
            if args.get("fixed_strings"):
                flags.append("-F")
            if args.get("ignore_case"):
                flags.append("-i")
            if args.get("multiline"):
                flags += ["-U", "--multiline-dotall"]
            if args.get("mode") == "files":
                flags += ["--max-count", "1"]
            flags += ["-C", str(args.get("context", 0)), "-e", args["pattern"], "."]
            try:
                with _rg(rg, base, args, flags, ctx.signal) as stream:
                    result = _page(_rg_rows(stream, base, args, ctx), args, ctx)
                return _cancelled() if ctx.signal.is_set() else result
            except OSError:
                pass
        rx = compile_search(args["pattern"], fixed_strings=args.get("fixed_strings"), ignore_case=args.get("ignore_case"),
                            multiline=args.get("multiline"))
        notices = Counter()
        with closing(_python_rows(base, directory, access, args, ctx, rx, notices)) as rows:
            result = _with_notices(_page(rows, args, ctx), notices)
        return _cancelled() if ctx.signal.is_set() else result
    except (re.error, ValueError) as error:
        return ToolResult.error(str(error))


GLOB = AgentTool.builtin(
    "glob",
    _glob,
    {
        "pattern": {"type": "string", "minLength": 1},
        "path": {"type": "string", "minLength": 1},
        "include_ignored": {"type": "boolean"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
        "max_depth": {"type": "integer", "minimum": 1},
        "type": {"type": "string", "enum": ["files", "directories", "all"]},
    },
    required=["pattern"],
    additional_properties=False,
    side_effect="read",
    execution_scope="file",
)


GREP = AgentTool.builtin(
    "grep",
    _grep,
    {
        "pattern": {"type": "string", "minLength": 1},
        "path": {"type": "string", "minLength": 1},
        "glob": {"type": "string"},
        "mode": {"type": "string", "enum": ["content", "files", "count"]},
        "fixed_strings": {"type": "boolean"},
        "ignore_case": {"type": "boolean"},
        "multiline": {"type": "boolean"},
        "context": {"type": "integer", "minimum": 0, "maximum": 100},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
        "include_ignored": {"type": "boolean"},
    },
    required=["pattern"],
    additional_properties=False,
    side_effect="read",
    execution_scope="file",
)
