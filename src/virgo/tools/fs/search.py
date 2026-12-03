"""Broker file discovery (glob) and content search (grep) tools."""

from __future__ import annotations

import bisect
import fnmatch
import hashlib
import heapq
import json
import re
import stat
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
from functools import cache
from itertools import chain, islice
from pathlib import Path
from typing import Literal

from ...agent.types import AgentTool, ToolContext, ToolResult
from ...execution import FileAccessDenied, HostContext
from ...file_access import IGNORE_DIRS, resolve_read_path
from ...i18n import english
from ..output_text import _encode, compile_search, search_excerpt
from ._common import MAX_GREP_FILE_BYTES, display_path, file_errors, get_max_walk_files
from ._regex_scan import RegexScan, RegexStopped

_REGEX_TIMEOUT = 0.5
_MAX_INLINE_CASELESS_LITERAL = 64
_REGEX_META = frozenset(r"\.^$*+?{}[]()|")
_MAX_BRACE_EXPANSIONS = 64
_DEFAULT_GLOB_LIMIT = 200
_MAX_GLOB_LIMIT = 2000
# Safety ceiling well above the 50KB inline prompt preview budget so normal
# multi-match results spill to OutputStore for paged read_output instead of
# dropping matches early, while pathological limits cannot exhaust memory.
_MAX_GREP_OUTPUT_BYTES = 2 * 1024 * 1024


def _expand_braces(pattern: str, *, limit: int = _MAX_BRACE_EXPANSIONS) -> tuple[str, ...]:
    """Expand balanced ``{a,b}`` brace groups safely with an expansion cap."""
    results = [pattern]
    while True:
        expanded_any = False
        next_results: list[str] = []
        for index, item in enumerate(results):
            # Find the first balanced {...} containing a top-level comma.
            start = -1
            depth = 0
            commas: list[int] = []
            end = -1
            for idx, ch in enumerate(item):
                if ch == "{":
                    if depth == 0:
                        start = idx
                        commas = []
                    depth += 1
                elif ch == "}" and depth > 0:
                    depth -= 1
                    if depth == 0:
                        if commas:
                            end = idx
                            break
                        start = -1
                elif ch == "," and depth == 1:
                    commas.append(idx)
            if start < 0 or end < 0:
                next_results.append(item)
                continue
            prefix, suffix = item[:start], item[end + 1 :]
            bounds = [start, *commas, end]
            parts = [item[bounds[i] + 1 : bounds[i + 1]] for i in range(len(bounds) - 1)]
            if len(next_results) + len(parts) + (len(results) - index - 1) > limit:
                raise ValueError(f"Glob exceeds the limit of {limit} brace expansions.")
            expanded_any = True
            for part in parts:
                next_results.append(prefix + part + suffix)
        results = next_results
        if not expanded_any:
            return tuple(dict.fromkeys(results))


def _collapse_glob_single(pattern: str) -> tuple[str, ...]:
    normalized = pattern.replace("\\", "/")
    anchored_root = normalized.startswith("./")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    if normalized.endswith("/") and len(normalized) > 1:
        normalized = normalized.rstrip("/")
    raw = normalized.split("/")
    if len(raw) == 1 and not anchored_root:
        raw = ["**", raw[0]]
    collapsed: list[str] = []
    for seg in raw:
        if seg == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(seg)
    return tuple(collapsed)


def _compile_glob(pattern: str) -> tuple[tuple[str, ...], ...]:
    return tuple(_collapse_glob_single(variant) for variant in _expand_braces(pattern))


def _match_segments(path: str, segments: tuple[str, ...]) -> bool:
    if segments == ("**",):
        return bool(path)
    if len(segments) == 1:
        return "/" not in path and fnmatch.fnmatchcase(path, segments[0])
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


def _match_variants(path: str, variants: tuple[tuple[str, ...], ...]) -> bool:
    return any(_match_segments(path, segs) for segs in variants)


def glob_match(path: str, pattern: str) -> bool:
    """Match a ``/``-separated path against a glob in O(N*M) time.

    Supports ``**`` (collapsed), ``{a,b}`` brace expansion, ``\\`` normalization,
    and leading ``./`` for root-only matching. A bare pattern without ``/``
    matches the file name at any depth.
    """
    return _match_variants(path.replace("\\", "/"), _compile_glob(pattern))


def _dir_pruner(variants: tuple[tuple[str, ...], ...], *, include_directories: bool = False):
    """Return a directory predicate pruning subtrees that cannot match any variant."""
    if not variants or any(segs and segs[0] == "**" for segs in variants):
        return None

    def can_contain(rel_dir: str) -> bool:
        parts = rel_dir.split("/")
        for segs in variants:
            ok = True
            for idx, part in enumerate(parts):
                if idx >= len(segs):
                    ok = False
                    break
                if segs[idx] == "**":
                    return True
                if not fnmatch.fnmatchcase(part, segs[idx]):
                    ok = False
                    break
            if ok:
                # A directory matches if more segments remain for children, or if
                # directory entries themselves are requested at this exact depth.
                if len(parts) < len(segs) or (include_directories and len(parts) == len(segs)):
                    return True
        return False

    return can_contain


@dataclass
class _Scan:
    unreadable_dirs: int = 0
    reached_limit: int | None = None

    def directory_error(self, _error):
        self.unreadable_dirs += 1

    def notices(self):
        notes = []
        if self.unreadable_dirs:
            notes.append(english("tools.fs.scan_unreadable_dirs", count=self.unreadable_dirs))
        if self.reached_limit is not None:
            notes.append(english("tools.fs.scan_incomplete", limit=self.reached_limit))
        return notes


def _walk(
    access,
    base: Path,
    args: dict,
    scan: _Scan,
    *,
    max_depth: int | None = None,
    include_directories: bool = False,
    need_stat: bool | Literal["entry"] = False,
    dir_filter=None,
    signal=None,
):
    include_ignored = bool(args.get("include_ignored"))
    max_walk = get_max_walk_files()
    entries = iter(
        access.walk_files(
            base,
            {".git"} if include_ignored else IGNORE_DIRS,
            max_depth=max_depth,
            max_files=max_walk + 1,
            respect_gitignore=not include_ignored,
            include_directories=include_directories,
            need_stat=need_stat,
            dir_filter=dir_filter,
            on_directory_error=scan.directory_error,
            signal=signal,
        )
    )
    yield from islice(entries, max_walk)
    if (signal is None or not signal.is_set()) and next(entries, None) is not None:
        scan.reached_limit = max_walk


@file_errors
def _glob(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    if ctx.signal.is_set():
        return ToolResult.error(english("tools.fs.cancelled"), details={"cancelled": True})
    access = access or HostContext(ctx.cwd)
    try:
        base = resolve_read_path(args.get("path") or ".", ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    access.check_read(base)
    try:
        mode = base.stat().st_mode
    except FileNotFoundError:
        return ToolResult.error(english("tools.fs.file_missing", path=args.get("path") or "."))
    if not stat.S_ISDIR(mode):
        return ToolResult.error(english("tools.fs.not_directory", path=args.get("path") or "."))

    entry_type = args.get("type") or "files"
    include_dirs = entry_type in {"directories", "all"}
    only_dirs = entry_type == "directories"
    max_depth = args.get("max_depth")
    limit = max(1, min(int(args.get("limit") or _DEFAULT_GLOB_LIMIT), _MAX_GLOB_LIMIT))
    try:
        variants = _compile_glob(args["pattern"])
    except ValueError as error:
        return ToolResult.error(str(error))
    pruner = _dir_pruner(variants, include_directories=include_dirs)

    scan = _Scan()
    hits = []
    count = 0
    for path, entry in _walk(
        access,
        base,
        args,
        scan,
        max_depth=max_depth,
        include_directories=include_dirs,
        need_stat="entry",
        dir_filter=pruner,
        signal=ctx.signal,
    ):
        if ctx.signal.is_set():
            return ToolResult.error(english("tools.fs.cancelled"), details={"cancelled": True})
        rel = path.relative_to(base).as_posix()
        if not _match_variants(rel, variants):
            continue
        try:
            st = entry.stat(follow_symlinks=access.policy.unrestricted)
        except OSError:
            st = None
        is_dir = bool(st is not None and stat.S_ISDIR(st.st_mode)) if include_dirs else False
        if only_dirs and not is_dir:
            continue
        if not include_dirs and is_dir:
            continue
        hit = (st.st_mtime if st is not None else 0.0, -count, path, is_dir)
        count += 1
        if len(hits) < limit:
            heapq.heappush(hits, hit)
        elif hit > hits[0]:
            heapq.heapreplace(hits, hit)

    if ctx.signal.is_set():
        return ToolResult.error(english("tools.fs.cancelled"), details={"cancelled": True})

    cwd = Path(ctx.cwd).resolve()
    lines = [
        display_path(path, cwd) + ("/" if is_dir else "")
        for _, _, path, is_dir in sorted(hits, reverse=True)
    ]
    if not lines:
        lines.append(english("tools.fs.no_matches"))
    if count > limit:
        lines.append(english("tools.fs.more_matches", count=count - limit))
    return ToolResult.text("\n".join(scan.notices() + lines), details={"count": count})


GLOB = AgentTool.builtin(
    "glob",
    _glob,
    {
        "pattern": {"type": "string", "minLength": 1},
        "path": {"type": "string", "minLength": 1},
        "include_ignored": {"type": "boolean"},
        "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_GLOB_LIMIT},
        "max_depth": {"type": "integer", "minimum": 1},
        "type": {"type": "string", "enum": ["files", "directories", "all"]},
    },
    required=["pattern"],
    additional_properties=False,
    side_effect="read",
    execution_scope="file",
)


def _contains_literal(raw: bytes, needle: bytes | None, insensitive: re.Pattern[bytes] | None) -> bool | None:
    """None requires decoded regex matching (including Unicode case folding)."""
    if needle is None or (insensitive is not None and not raw.isascii()):
        return None
    if insensitive is not None:
        return insensitive.search(raw) is not None
    return needle in raw


def _line_blocks(stream, size, header):
    """Yield LF-aligned blocks up to the observed extent without rereading the binary probe."""
    block = header
    remaining = size - len(header)
    while block:
        if remaining and not block.endswith(b"\n"):
            # A full page can end here, before a very long trailing line.
            end = block.rfind(b"\n") + 1
            if end:
                yield block[:end]
                block = block[end:]
            tail = stream.readline(remaining)
            block += tail
            remaining -= len(tail)
        yield block
        block = stream.read(min(64 * 1024, remaining))
        remaining -= len(block)


def _literal_search_bytes(
    pattern: str, *, fixed_strings: bool, ignore_case: bool, multiline: bool
) -> bytes | None:
    """Return a needle only when byte containment is equivalent to the text search."""
    if (ignore_case and (not pattern.isascii() or len(pattern) > _MAX_INLINE_CASELESS_LITERAL)) or not pattern or "\ufffd" in pattern:
        # Decoding malformed input can introduce a replacement character.
        return None
    if not fixed_strings and not _REGEX_META.isdisjoint(pattern):
        return None
    if not multiline and pattern.splitlines() != [pattern]:
        return None
    try:
        return pattern.encode("utf-8")
    except UnicodeEncodeError:
        return None


def _required_prefix(pattern: str) -> bytes | None:
    # Only a leading ASCII word, optionally anchored. An alternative could omit
    # the entire prefix, and a quantifier could make its last character optional.
    prefix = re.match(r"(?:\^|\\[Ab])?([A-Za-z0-9_]+)", pattern)
    if prefix is None or "|" in pattern:
        return None
    word = prefix[1]
    if pattern.startswith(("*", "?", "{"), prefix.end()):
        word = word[:-1]
    return word.encode() or None


def _matched_rows(blocks, rx, get_worker, probe, insensitive, *, mode, context, signal):
    """Yield hits and the rows needed for context, keeping source line numbers."""
    number = 0
    for block in blocks:
        if signal.is_set():
            return
        miss = _contains_literal(block, probe, insensitive) is False
        if miss and mode != "content":
            continue
        lines = block.decode("utf-8", errors="replace").splitlines()
        if miss:
            if context:
                for i, line in enumerate(lines[:context], 1):
                    yield number + i, line, None
                start = max(context, len(lines) - context)
                for i in range(start, len(lines)):
                    yield number + i + 1, lines[i], None
            number += len(lines)
            continue
        if get_worker:
            hits = get_worker().hits("lines", block, batch=4096 if mode == "count" else 1)
        else:
            hits = ((i, m.span()) for i, line in enumerate(lines) if (m := rx.search(line)))
        previous = 0
        for index, span in hits:
            if context:
                for i in range(previous, index):
                    yield number + i + 1, lines[i], None
            yield number + index + 1, lines[index], span
            previous = index + 1
        if context:
            for i in range(previous, len(lines)):
                yield number + i + 1, lines[i], None
        number += len(lines)


def _matching_line_spans(lines, hits, signal):
    """Yield the first matched span of each distinct source line in order."""
    starts = []
    position = 0
    for line in lines:
        starts.append(position)
        position += len(line)
    last = 0
    for start_pos, end_pos in hits:
        if signal.is_set():
            return
        first = bisect.bisect_right(starts, start_pos)
        # Only real line starts are indexed: even a zero-width hit at EOF belongs to the last line.
        end = bisect.bisect_right(starts, max(start_pos, end_pos - 1))
        for number in range(max(first, last + 1), end + 1):
            start = starts[number - 1]
            yield number, (max(0, start_pos - start), min(len(lines[number - 1]), end_pos - start))
        last = end
        if last == len(lines):
            break


def _append_multiline_page(text, hits, path, context, offset, limit, append_row, signal):
    """Append one file's rows and report matching lines seen, shown and held for the next page."""
    lines = text.splitlines(keepends=True)
    # Keep their original lengths for regex offsets; only strip terminators for display.
    line_ends = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"
    seen = shown = 0
    last_hit = last_shown = 0
    context_cut = False

    def show_context(first, end, reserve=0):
        nonlocal last_shown
        first = max(last_shown + 1, first, 1)
        end = min(end, len(lines))
        if first > end:
            return True
        for n in range(first, end + 1):
            excerpt = search_excerpt(lines[n - 1].rstrip(line_ends))
            if not append_row(f"{path}-{n}-{excerpt}", separator=0 < last_shown < n - 1,
                              reserve=reserve, context_row=True):
                return False
            last_shown = n
        return True

    for number, span in _matching_line_spans(lines, hits, signal):
        if signal.is_set():
            return seen, shown, True
        seen += 1
        if seen <= offset:
            last_shown = number
            continue
        if shown >= limit or context_cut:
            if last_hit and context and not context_cut:
                show_context(last_hit + 1, min(last_hit + context, number - 1))
            return seen, shown, True
        line = lines[number - 1].rstrip(line_ends)
        excerpt = search_excerpt(line, span=(min(len(line), span[0]), min(len(line), span[1])))
        row = f"{path}:{number}:{excerpt}"
        if context:
            reserve = len(_encode(row)) + 1
            # Defer after-context until we know which following rows are real hits.
            context_cut = ((last_hit and not show_context(last_hit + 1, min(number - 1, last_hit + context), reserve))
                           or not show_context(number - context, number - 1, reserve))
            if context_cut and shown:
                return seen, shown, True
        if not append_row(row):
            return seen, shown, True
        shown += 1
        last_hit = last_shown = number
    if last_hit and context and not context_cut:
        show_context(last_hit + 1, last_hit + context)
    return seen, shown, False


def _append_singleline_page(rows, path, context, offset, limit, append_row, signal):
    """Stream one file's rows, reserving space for the match ahead of its before-context."""
    before = deque(maxlen=context)
    seen = shown = after = last_shown = 0
    context_cut = False
    for number, line, span in rows:
        if signal.is_set():
            return seen, shown, True
        if span is None:
            if after and not context_cut:
                context_cut = not append_row(f"{path}-{number}-{search_excerpt(line)}", context_row=True)
                if not context_cut:
                    last_shown = number
                after -= 1
            elif context and not context_cut:
                before.append((number, search_excerpt(line)))
            continue
        seen += 1
        if seen <= offset:
            if context:
                before.append((number, search_excerpt(line)))
            continue
        if shown >= limit or context_cut:
            return seen, shown, True
        row = f"{path}:{number}:{search_excerpt(line, span=span)}"
        reserve = len(_encode(row)) + 1 if before else 0
        for n, excerpt in before:
            if not append_row(f"{path}-{n}-{excerpt}", separator=0 < last_shown < n - 1,
                              reserve=reserve, context_row=True):
                context_cut = True
                break
            last_shown = n
        if context_cut and shown:
            return seen, shown, True
        if not append_row(row, separator=bool(context) and not context_cut and 0 < last_shown < number - 1):
            return seen, shown, True
        shown += 1
        last_shown = number
        after = context
        before.clear()
    return seen, shown, False


def _grep(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    with ExitStack() as cleanup:
        try:
            return _grep_page(args, ctx, access, cleanup)
        except RegexStopped as error:
            if ctx.signal.is_set():
                return ToolResult.error(english("tools.fs.cancelled"), details={"cancelled": True})
            return ToolResult.error(str(error))


def _grep_page(args, ctx, access, cleanup):
    if ctx.signal.is_set():
        return ToolResult.error(english("tools.fs.cancelled"), details={"cancelled": True})
    access = access or HostContext(ctx.cwd)
    fixed_strings = bool(args.get("fixed_strings"))
    ignore_case = bool(args.get("ignore_case"))
    multiline = bool(args.get("multiline"))
    try:
        if multiline:
            flags = re.MULTILINE | re.DOTALL | (re.IGNORECASE if ignore_case else 0)
            rx = re.compile(re.escape(args["pattern"]) if fixed_strings else args["pattern"], flags)
        else:
            rx = compile_search(args["pattern"], fixed_strings=fixed_strings, ignore_case=ignore_case)
    except re.error as e:
        return ToolResult.error(english("tools.fs.regex", error=e))

    mode = args.get("mode") or "content"
    if mode not in {"content", "files", "count"}:
        return ToolResult.error(english("tools.fs.invalid_mode", mode=mode))
    target = args.get("path") or "."
    try:
        base = resolve_read_path(target, ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    access.check_read(base)
    try:
        base_mode = base.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return ToolResult.error(english("tools.fs.file_missing", path=target))
    except OSError as error:
        return ToolResult.error(str(error))
    base_is_dir = stat.S_ISDIR(base_mode)
    if not base_is_dir and not stat.S_ISREG(base_mode):
        return ToolResult.error(english("tools.fs.grep_unsupported_target", path=target))

    if args.get("context") and mode != "content":
        return ToolResult.error("context requires mode=content.")
    if not base_is_dir and (args.get("glob") or args.get("exclude_glob")):
        return ToolResult.error("glob and exclude_glob require a directory path. Omit the filter for a single file.")
    try:
        glob_variants = _compile_glob(args["glob"]) if args.get("glob") else ()
        exclude_variants = _compile_glob(args["exclude_glob"]) if args.get("exclude_glob") else ()
    except ValueError as error:
        return ToolResult.error(str(error))
    pruner = _dir_pruner(glob_variants) if glob_variants else None
    scan = _Scan()
    files = (
        [base]
        if not base_is_dir
        else (
            path
            for path, _ in _walk(
                access,
                base,
                args,
                scan,
                need_stat=False,
                dir_filter=pruner,
                signal=ctx.signal,
            )
        )
    )
    cwd = Path(ctx.cwd).resolve()
    ctxn = max(0, min(100, int(args.get("context") or 0)))
    limit = int(args.get("limit") or 100)
    needle = _literal_search_bytes(
        args["pattern"], fixed_strings=fixed_strings, ignore_case=ignore_case, multiline=multiline
    )

    needs_worker = (
        not fixed_strings and not _REGEX_META.isdisjoint(args["pattern"])
        or ignore_case and len(args["pattern"]) > _MAX_INLINE_CASELESS_LITERAL
    )
    prefix = _required_prefix(args["pattern"]) if needs_worker and not ignore_case else None
    worker = None

    def get_worker():
        nonlocal worker
        if ctx.signal.is_set():
            raise RegexStopped(english("tools.fs.cancelled"))
        if worker is None:
            try:
                worker = RegexScan(rx.pattern, rx.flags, ctx.signal, _REGEX_TIMEOUT)
            except (OSError, RuntimeError) as error:
                raise RegexStopped(f"Could not start the regex worker: {error}") from error
            cleanup.callback(worker.close)
        return worker

    out: list[str] = []
    out_bytes = 0
    context_omitted = False
    more_matches = False
    cursor = args.get("cursor")
    offset = max(0, int(args.get("offset") or 0))
    resume_entry = None
    resume_skip = 0
    if cursor is not None:
        if offset:
            return ToolResult.error("Omit the nonzero offset to continue with cursor.")
        match = re.fullmatch(r"(\d{1,16}):(\d{1,16}):(\d{1,16}):[0-9a-f]{16}", cursor, re.ASCII)
        if match is None:
            return ToolResult.error(english("tools.fs.grep_stale"))
        resume_entry, resume_skip, offset = map(int, match.groups())
    remaining_offset = 0 if cursor else offset

    def checkpoint(entry, file, skip, delivered):
        # Validate the boundary against the live, permission-filtered walk on each call.
        identity = [str(base), str(file), args["pattern"], mode, fixed_strings, ignore_case, multiline,
                    args.get("glob"), args.get("exclude_glob"), bool(args.get("include_ignored")), entry, skip, delivered]
        check = hashlib.blake2s(json.dumps(identity).encode(), digest_size=8).hexdigest()
        return f"{entry}:{skip}:{delivered}:{check}"

    insensitive_needle = re.compile(re.escape(needle), re.I) if ignore_case and needle else None
    skipped_examples = {"large": [], "binary": [], "unreadable": []}
    emitted_matches = 0
    emitted_files = 0
    skipped_large = 0
    skipped_binary = 0
    unreadable = 0

    def append_row(row: str, *, separator: bool = False, reserve: int = 0, context_row: bool = False) -> bool:
        nonlocal out_bytes, context_omitted
        row_bytes = len(_encode(row)) + bool(out) + (3 if separator else 0)
        if out_bytes + row_bytes + reserve > _MAX_GREP_OUTPUT_BYTES:
            context_omitted |= context_row
            return False
        if separator:
            out.append("--")
        out.append(row)
        out_bytes += row_bytes
        return True

    def append_file(path, remaining_hits=()):
        nonlocal remaining_offset, emitted_files, emitted_matches
        if remaining_offset:
            remaining_offset -= 1
            return True
        if emitted_files >= limit:
            return False
        count = 1 + sum(1 for _ in remaining_hits) if mode == "count" else 0
        if not append_row(f"{path}:{count}" if mode == "count" else path):
            return False
        emitted_files += 1
        emitted_matches += count
        return True

    for entry, f in enumerate(files):
        if ctx.signal.is_set():
            return ToolResult.error(english("tools.fs.cancelled"), details={"cancelled": True})
        skip_in_file = remaining_offset
        if resume_entry is not None:
            if entry < resume_entry:
                continue
            skip_in_file = resume_skip
            if checkpoint(entry, f, skip_in_file, offset) != cursor:
                return ToolResult.error(english("tools.fs.grep_stale"))
            resume_entry = None
        file_skip = 0
        if glob_variants or exclude_variants:
            rel = f.relative_to(base).as_posix() if base_is_dir else f.name
            if glob_variants and not _match_variants(rel, glob_variants):
                continue
            if exclude_variants and _match_variants(rel, exclude_variants):
                continue
        try:
            with access.open_read(f, resolved_parent=base_is_dir) as (stream, size):
                if size > MAX_GREP_FILE_BYTES:
                    if not base_is_dir:
                        return ToolResult.error(english("tools.fs.grep_file_large", path=target,
                                                        mib=MAX_GREP_FILE_BYTES // (1024 * 1024)))
                    skipped_large += 1
                    if len(skipped_examples["large"]) < 3:
                        skipped_examples["large"].append(display_path(f, cwd))
                    continue
                header = stream.read(min(size, 8192))
                if b"\x00" in header:
                    if not base_is_dir:
                        return ToolResult.error(english("tools.fs.binary", path=target))
                    skipped_binary += 1
                    if len(skipped_examples["binary"]) < 3:
                        skipped_examples["binary"].append(display_path(f, cwd))
                    continue
                if multiline or size <= 64 * 1024:
                    raw = header + stream.read(size - len(header))
                else:
                    raw = None
                if raw == b"":
                    continue
                literal_match = _contains_literal(raw, needle, insensitive_needle) if raw is not None else None
                if literal_match is False:
                    continue

                path = display_path(f, cwd)
                if raw is not None and prefix and prefix not in raw:
                    continue
                if mode == "files" and literal_match:
                    if not append_file(path):
                        more_matches = True
                        break
                    continue

                if multiline:
                    text = raw.decode("utf-8", errors="replace")
                    if needs_worker:
                        operation = "covered" if mode == "content" else "text"
                        found_iter = get_worker().hits(operation, text, batch=4096 if mode == "count" else 1)
                    else:
                        found_iter = (m.span() for m in rx.finditer(text))
                    first_hit = next(found_iter, None)
                    if first_hit is None:
                        continue
                    if mode != "content":
                        if not append_file(path, found_iter):
                            more_matches = True
                            break
                        continue
                    seen, shown, more_matches = _append_multiline_page(
                        text, chain((first_hit,), found_iter), path, ctxn, skip_in_file, limit - emitted_matches,
                        append_row, ctx.signal,
                    )
                else:
                    blocks = (raw,) if raw is not None else _line_blocks(stream, size, header)
                    matched_rows = _matched_rows(blocks, rx, get_worker if needs_worker else None,
                                                 (needle or prefix) if raw is None else None, insensitive_needle,
                                                 mode=mode, context=ctxn, signal=ctx.signal)
                    if mode != "content":
                        if next(matched_rows, None) is not None and not append_file(path, matched_rows):
                            more_matches = True
                            break
                        continue
                    seen, shown, more_matches = _append_singleline_page(
                        matched_rows, path, ctxn, skip_in_file, limit - emitted_matches,
                        append_row, ctx.signal,
                    )

        except OSError as error:
            if not base_is_dir:
                if isinstance(error, FileAccessDenied):
                    raise
                return ToolResult.error(str(error))
            unreadable += 1
            if len(skipped_examples["unreadable"]) < 3:
                skipped_examples["unreadable"].append(display_path(f, cwd))
            continue
        file_skip = skip_in_file + shown
        remaining_offset = max(0, remaining_offset - seen)
        emitted_matches += shown
        if more_matches:
            break

    if ctx.signal.is_set():
        return ToolResult.error(english("tools.fs.cancelled"), details={"cancelled": True})

    if resume_entry is not None:
        return ToolResult.error(english("tools.fs.grep_stale"))
    notices = scan.notices()
    details = {"mode": mode}
    if mode != "content":
        details["files"] = emitted_files
    if mode != "files":
        details["matches"] = emitted_matches
    shown = emitted_matches if mode == "content" else emitted_files
    if more_matches:
        if not shown:
            return ToolResult.error(english("tools.fs.grep_row_too_large"), details=details)
        details["next_offset"] = offset + shown
        # The harness can shorten this page to its prefix and save the rest for read_output.
        next_cursor = checkpoint(entry, f, file_skip, offset + shown)
        details["next_cursor"] = next_cursor
        notices.insert(0, english("tools.fs.grep_page", next_offset=offset + shown,
                                  cursor=next_cursor))
    if not out:
        out.append(english("tools.fs.no_matches"))
    if context_omitted:
        notices.append(english("tools.fs.grep_context_omitted"))
    if skipped_binary:
        notices.append(english("tools.fs.grep_skipped_binary", count=skipped_binary))
        details["skipped_binary"] = skipped_binary
    if skipped_large:
        notices.append(english("tools.fs.grep_skipped_large", count=skipped_large, mib=MAX_GREP_FILE_BYTES // (1024 * 1024)))
        details["skipped_large"] = skipped_large
    if unreadable:
        notices.append(english("tools.fs.grep_unreadable", count=unreadable))
        details["unreadable_files"] = unreadable
    for reason, examples in skipped_examples.items():
        if examples:
            notices.append(f"Skipped ({reason}): " + ", ".join(examples))
    return ToolResult.text("\n".join(notices + out), details=details)


GREP = AgentTool.builtin(
    "grep",
    _grep,
    {
        "pattern": {"type": "string", "minLength": 1},
        "path": {"type": "string", "minLength": 1},
        "glob": {"type": "string"},
        "exclude_glob": {"type": "string"},
        "mode": {"type": "string", "enum": ["content", "files", "count"]},
        "fixed_strings": {"type": "boolean"},
        "ignore_case": {"type": "boolean"},
        "multiline": {"type": "boolean"},
        "context": {"type": "integer", "minimum": 0, "maximum": 100},
        "cursor": {"type": "string", "minLength": 1, "maxLength": 96},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 10000},
        "include_ignored": {"type": "boolean"},
    },
    required=["pattern"],
    additional_properties=False,
    side_effect="read",
    execution_scope="file",
)
