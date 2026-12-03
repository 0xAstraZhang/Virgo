"""User-directed path completion; never grants the agent file access."""

from __future__ import annotations

import heapq
import json
import os
import re
import stat
from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import islice, zip_longest
from pathlib import Path
from threading import Event

from ...execution_policy import PathRule, PermissionPolicy, default_private_paths, lexical_path
from ...file_access import IGNORE_DIRS, MAX_WALK_FILES, check_read, walk_files

# Do not interpret email addresses or identifiers containing @ as mentions.
_MENTION = re.compile(r'(?<![\w@])@(?:"(?:\\.|[^"\\])*"?|[^\s"]*)')
MAX_CHOICES = 100
_SEARCH_BLOCK_SIZE = 64


@dataclass(frozen=True)
class Mention:
    row: int
    start: int
    end: int
    query: str


def mention_at(line: str, row: int, column: int) -> Mention | None:
    """Find the mention at the cursor, including the suffix to be replaced."""
    for match in _MENTION.finditer(line):
        if not match.start() < column <= match.end():
            continue
        query = line[match.start() + 1:column]
        if query.startswith('"'):
            # Navigation can leave the cursor inside the closing quote.
            for value in (query, query + '"'):
                try:
                    query = json.loads(value)
                    break
                except ValueError:
                    continue
            else:
                query = query[1:]
        return Mention(row, match.start(), match.end(), query)
    return None


def quote_path(path: str, *, force: bool = False) -> str:
    """Keep a path with whitespace or quotes unambiguous in a chat message."""
    if force or path.startswith("@") or any(c.isspace() or c in '"\\' or ord(c) < 32 for c in path):
        return json.dumps(path, ensure_ascii=False)
    return path


def display_path(path: Path, cwd: Path, is_dir: bool) -> str:
    try:
        value = path.relative_to(cwd).as_posix()
    except ValueError:
        value = path.as_posix()
    return value + "/" if is_dir and not value.endswith("/") else value


@dataclass(frozen=True)
class SearchScope:
    directory: Path
    recursive: bool = False


def search_scope(cwd: Path, query: str) -> tuple[SearchScope, str]:
    """Bare names search the workspace; explicit paths browse one level."""
    if os.name == "nt":
        query = query.replace("\\", "/")
    if query in {".", "..", "~"}:
        return SearchScope(lexical_path(query, cwd)), ""
    if "/" in query:
        parent, _, name = query.rpartition("/")
        return SearchScope(lexical_path(parent + "/", cwd)), name
    return SearchScope(cwd, recursive=bool(query)), query


@dataclass(frozen=True, slots=True)
class PathChoice:
    directory: Path
    is_dir: bool
    relative: str

    @property
    def path(self) -> Path:
        return self.directory / self.relative


def _subsequence(needle: str, value: str) -> bool:
    chars = iter(value)
    return all(char in chars for char in needle)


class _SearchColumn:
    """Blocks of folded names or paths in tie-break order."""

    def __init__(self, values: list[str]):
        self.blocks: list[tuple[int, str, str]] = []
        for start in range(0, len(values), _SEARCH_BLOCK_SIZE):
            block = values[start:start + _SEARCH_BLOCK_SIZE]
            # Each record is a subsequence of the summary: all characters at
            # position n precede those at n+1. A miss rules out the whole block.
            summary = "".join("".join(dict.fromkeys(column)) for column in zip_longest(*block, fillvalue=""))
            # NUL cannot occur in a filename and marks the start of each record.
            self.blocks.append((start, "\0" + "\0".join(block), summary))

    def containing(self, needle: str, *, prefix: bool = False) -> Iterator[int]:
        pattern = "\0" + needle if prefix else needle
        matches = str.startswith if prefix else str.__contains__
        for start, records, _ in self.blocks:
            if pattern in records:
                for rank, value in enumerate(records[1:].split("\0"), start):
                    if matches(value, needle):
                        yield rank

    def subsequences(self, needle: str) -> Iterator[int]:
        for start, records, summary in self.blocks:
            if _subsequence(needle, summary):
                for rank, value in enumerate(records[1:].split("\0"), start):
                    if _subsequence(needle, value):
                        yield rank


class _PathIndex:
    def __init__(self, entries: list[PathChoice]):
        def order(choice: PathChoice):
            folded = choice.relative.casefold()
            return (folded.count("/"), len(folded), folded, choice.relative)

        entries.sort(key=order)
        self.entries = tuple(entries)
        names = [entry.relative.rpartition("/")[2].casefold() for entry in entries]
        self.names = _SearchColumn(names)
        paths = [entry.relative.casefold() for entry in entries]
        self.paths = self.names if paths == names else _SearchColumn(paths)
        self.alphabet = {char for _, _, summary in self.paths.blocks for char in summary}
        # A basename prefix occupies one lexical range. Keep each block's
        # tie-break ranks sorted so even a broad prefix only merges its top hits.
        self.by_name = sorted((name, rank) for rank, name in enumerate(names))
        self.name_ranks = [
            sorted(rank for _, rank in self.by_name[start:start + _SEARCH_BLOCK_SIZE])
            for start in range(0, len(names), _SEARCH_BLOCK_SIZE)
        ]

    def _name_matches(self, needle: str) -> Iterator[int]:
        start = bisect_left(self.by_name, (needle,))
        while start < len(self.by_name) and self.by_name[start][0] == needle:
            yield self.by_name[start][1]
            start += 1
        end = bisect_right(self.by_name, needle, lo=start, key=lambda item: item[0][:len(needle)])
        groups = []
        while start < end:
            block, offset = divmod(start, _SEARCH_BLOCK_SIZE)
            stop = min(end, (block + 1) * _SEARCH_BLOCK_SIZE)
            if offset == 0 and stop - start == len(self.name_ranks[block]):
                groups.append(self.name_ranks[block])
            else:
                groups.append(sorted(rank for _, rank in self.by_name[start:stop]))
            start = stop
        yield from heapq.merge(*groups)

    def matches(self, query: str) -> Iterator[PathChoice]:
        if not query:
            for directories in (True, False):
                yield from (entry for entry in self.entries if entry.is_dir == directories)
            return
        needle = query.casefold()
        if not self.alphabet.issuperset(needle):
            return
        # search_scope splits off explicit directories, so equality against a
        # relative path is already covered by basename equality.
        tiers = (
            self._name_matches(needle), self.paths.containing(needle, prefix=True),
            self.names.containing(needle), self.paths.containing(needle),
            self.names.subsequences(needle), self.paths.subsequences(needle),
        )
        seen = set()
        for tier in tiers:
            for rank in tier:
                if rank not in seen:
                    seen.add(rank)
                    yield self.entries[rank]


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


class _TreeSnapshot:
    """Filesystem inputs to one recursive name scan, observed before enumeration."""

    def __init__(self, root: Path, private: tuple[Path, ...]):
        self.root = root
        self.private = private
        self.files: dict[Path, tuple[int, ...] | None] = {}
        self.reusable = True

    def record(self, path: Path) -> bool:
        try:
            info = path.lstat()
        except FileNotFoundError:
            # A new ignore file can appear before its parent's timestamp changes.
            self.files[path] = None
            return False
        except OSError:
            self.reusable = False
            return False
        is_reparse_point = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if stat.S_ISLNK(info.st_mode) or is_reparse_point:
            self.reusable = False
            return False
        self.files[path] = _stamp(info)
        return stat.S_ISDIR(info.st_mode)

    def directory(self, path: Path, policy: PermissionPolicy) -> None:
        if self.reusable and self.record(path):
            ignore = path / ".gitignore"
            if not policy.denied(ignore, "read"):
                self.record(ignore)

    def git_exclude(self, policy: PermissionPolicy) -> None:
        path = self.root
        for component in (".git", "info", "exclude"):
            path = path / component
            if policy.denied(path, "read") or not self.record(path):
                break

    def current(self, root: Path, private: tuple[Path, ...], cancel: Event) -> bool:
        if (root, private) != (self.root, self.private):
            return False
        for path, expected in self.files.items():
            if cancel.is_set():
                return False
            try:
                actual = _stamp(path.lstat())
            except FileNotFoundError:
                actual = None
            except OSError:
                return False
            if actual != expected:
                return False
        return True


@dataclass(frozen=True)
class ScanResult:
    index: _PathIndex | None = None
    available: bool = True
    limited: bool = False
    snapshot: _TreeSnapshot | None = None

    @property
    def entries(self) -> tuple[PathChoice, ...]:
        return self.index.entries if self.index is not None else ()


def scan_paths(scope: SearchScope, cwd: Path, user_dir: Path, cancel: Event,
               previous: ScanResult | None = None) -> ScanResult:
    """Collect names using the Broker's ignore-aware, policy-checked traversal."""
    try:
        root = scope.directory.resolve(strict=True)
        if not root.is_dir():
            return ScanResult(available=False)
        in_workspace = root.is_relative_to(cwd)
        private = default_private_paths(user_dir)
        policy = PermissionPolicy((
            PathRule(cwd if in_workspace else root, "read"),
            *(PathRule(path, "read", "deny") for path in private),
        ), False)
        check_read(root, policy)
        # The walker skips unreadable roots; distinguish them from empty ones.
        with os.scandir(root):
            pass
        snapshot = None
        if scope.recursive and root == cwd == scope.directory:
            if previous and previous.snapshot and previous.snapshot.current(root, private, cancel):
                return previous
            snapshot = _TreeSnapshot(root, private)
            snapshot.directory(root, policy)
            snapshot.git_exclude(policy)
        prefix = root.as_posix().rstrip("/") + "/"
        entries = []
        scanned = 0
        for path, info in walk_files(
            root, policy, IGNORE_DIRS if in_workspace else set(),
            max_depth=None if scope.recursive else 1,
            respect_gitignore=in_workspace, gitignore_root=cwd if in_workspace else root,
            include_directories=True, signal=cancel,
        ):
            scanned += 1
            if info is None or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                continue
            is_dir = stat.S_ISDIR(info.st_mode)
            if is_dir and snapshot:
                snapshot.directory(path, policy)
            relative = path.as_posix()[len(prefix):]
            entries.append(PathChoice(scope.directory, is_dir, relative))
        if cancel.is_set():
            return ScanResult()
        limited = scanned >= MAX_WALK_FILES
        # The bounded walk may not have observed every directory dependency.
        return ScanResult(_PathIndex(entries), limited=limited,
                          snapshot=snapshot if snapshot and snapshot.reusable and not limited else None)
    except (OSError, ValueError, RuntimeError):
        return ScanResult(available=False)


def matching_paths(result: ScanResult, scope: SearchScope, query: str) -> list[PathChoice]:
    if not result.available or result.index is None:
        return []
    matches = list(islice(result.index.matches(query), MAX_CHOICES))
    if not query and not scope.recursive:
        matches.insert(0, PathChoice(scope.directory, True, "."))
    return matches


@dataclass
class PathCompletion:
    mention: Mention
    scope: SearchScope | None = None
    choices: list[PathChoice] = field(default_factory=list)
    cache: dict[SearchScope, ScanResult] = field(default_factory=dict)
    pending: set[SearchScope] = field(default_factory=set)
    restore: Path | None = None
    cancel: Event = field(default_factory=Event)
