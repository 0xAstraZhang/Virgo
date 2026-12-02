"""Lightweight, policy-safe .gitignore matching for Broker file traversal.

Pure Python with zero external subprocesses so Broker file tools enforce
PermissionPolicy directly and never execute untrusted repository hooks/config.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

MAX_GITIGNORE_BYTES = 512 * 1024


@dataclass(frozen=True)
class GitIgnoreRule:
    regex: re.Pattern[str]
    negated: bool
    dir_only: bool
    anchored: bool
    literal: str | None = None
    suffix: str | None = None


def _fast_matcher(pattern: str) -> tuple[str | None, str | None]:
    """Extract O(1) literal or suffix matcher for common glob-free or ``*.ext`` rules."""
    if not any(ch in pattern for ch in "*?[\\"):
        return pattern, None
    if pattern.startswith("*") and not any(ch in pattern[1:] for ch in "*?[\\"):
        return None, pattern[1:]
    return None, None


class _RuleSet(tuple):
    """Tuple of GitIgnoreRule with precomputed fast-path indices (zero per-file hashing)."""

    def __new__(cls, rules: list[GitIgnoreRule]):
        obj = super().__new__(cls, rules)
        last_neg = -1
        for idx in range(len(rules) - 1, -1, -1):
            if rules[idx].negated:
                last_neg = idx
                break
        obj.last_neg_idx = last_neg
        if last_neg < 0:
            names: set[str] = set()
            suffixes: list[str] = []
            dir_names: set[str] = set()
            dir_suffixes: list[str] = []
            unanchored_rx: list[GitIgnoreRule] = []
            anchored: list[GitIgnoreRule] = []
            for rule in rules:
                if rule.anchored:
                    anchored.append(rule)
                elif rule.literal is not None:
                    (dir_names if rule.dir_only else names).add(rule.literal)
                elif rule.suffix is not None:
                    (dir_suffixes if rule.dir_only else suffixes).append(rule.suffix)
                else:
                    unanchored_rx.append(rule)
            obj.fast_unanchored_names = frozenset(names)
            obj.fast_unanchored_suffixes = tuple(suffixes)
            obj.fast_unanchored_dir_names = frozenset(dir_names)
            obj.fast_unanchored_dir_suffixes = tuple(dir_suffixes)
            obj.fast_unanchored_regexes = tuple(unanchored_rx)
            obj.fast_anchored_rules = tuple(anchored)
        else:
            obj.fast_unanchored_names = None
            obj.fast_unanchored_suffixes = None
            obj.fast_unanchored_dir_names = None
            obj.fast_unanchored_dir_suffixes = None
            obj.fast_unanchored_regexes = None
            obj.fast_anchored_rules = None
        return obj


def _last_negation_index(rules: tuple[GitIgnoreRule, ...]) -> int:
    if isinstance(rules, _RuleSet):
        return rules.last_neg_idx
    for idx in range(len(rules) - 1, -1, -1):
        if rules[idx].negated:
            return idx
    return -1


def _relative_posix(path: Path, base_dir: Path) -> str | None:
    path_str = str(path)
    base_str = str(base_dir)
    if base_str.endswith(os.sep):
        prefix = base_str
    else:
        prefix = base_str + os.sep
    if path_str.startswith(prefix):
        rel = path_str[len(prefix):]
        return rel.replace("\\", "/") if os.sep == "\\" else rel
    try:
        return path.relative_to(base_dir).as_posix()
    except ValueError:
        return None


def _escaped_after(text: str) -> bool:
    """Whether a character following the trailing backslashes would be escaped."""
    return (len(text) - len(text.rstrip("\\"))) % 2 == 1


_GLOBSTAR = re.compile(r"\*{2,}(?:/\*{2,})*(?=/|$)")
_STARS = re.compile(r"\*+")


_POSIX_CLASSES: dict[str, str] = {
    "[:alnum:]": "0-9A-Za-z",
    "[:alpha:]": "A-Za-z",
    "[:blank:]": " \t",
    "[:cntrl:]": r"\x00-\x1f\x7f",
    "[:digit:]": "0-9",
    "[:graph:]": r"\x21-\x7e",
    "[:lower:]": "a-z",
    "[:print:]": r"\x20-\x7e",
    "[:punct:]": r"!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~",
    "[:space:]": r" \t\r\n\f\v",
    "[:upper:]": "A-Z",
    "[:xdigit:]": "0-9A-Fa-f",
}


def _compile_glob(pattern: str) -> re.Pattern[str] | None:
    """Translate a gitignore glob pattern into a bounded-backtracking regex."""
    out: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        if ch == "*":
            # Only entire ** segments span directories. Collapse successive ones
            # so a long chain cannot introduce nested optional path matches.
            globstar = _GLOBSTAR.match(pattern, i) if i == 0 or pattern[i - 1] == "/" else None
            if globstar is None:
                out.append("[^/]*")
                i = _STARS.match(pattern, i).end()
            elif globstar.end() == n:
                out.append(".*" if i == 0 else ".+")
                i = n
            else:
                out.append("(?:.+/)?")
                i = globstar.end() + 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        if ch == "[":
            # Parse character class safely; fall back to literal `[` if unclosed.
            j = i + 1
            negate = False
            if j < n and pattern[j] in ("!", "^"):
                negate = True
                j += 1
            body: list[str] = []
            if j < n and pattern[j] == "]":
                body.append(r"\]")
                j += 1
            closed = False
            while j < n:
                c = pattern[j]
                if c == "\\" and j + 1 < n:
                    body.append(re.escape(pattern[j + 1]))
                    j += 2
                    continue
                if pattern.startswith("[:", j):
                    end = pattern.find(":]", j + 2)
                    if end >= 0:
                        named = _POSIX_CLASSES.get(pattern[j:end + 2])
                        if named is None:
                            return None
                        body.append(named)
                        j = end + 2
                        continue
                if c == "]":
                    closed = True
                    j += 1
                    break
                if c == "[":
                    body.append(r"\[")
                else:
                    body.append(c)
                j += 1
            if closed and body:
                inner = "".join(body)
                if negate:
                    out.append(f"(?!/)[^{inner}]")
                else:
                    out.append(f"(?!/)[{inner}]")
                i = j
                continue
            out.append(r"\[")
            i += 1
            continue
        out.append(re.escape(ch))
        i += 1
    out.append(r"\Z")
    try:
        return re.compile("".join(out), re.DOTALL)
    except re.error:
        return None


def parse_gitignore(text: str) -> tuple[GitIgnoreRule, ...]:
    """Parse the contents of a .gitignore or .git/info/exclude file."""
    rules: list[GitIgnoreRule] = []
    for raw in text.removeprefix("\ufeff").split("\n"):
        raw = raw.removesuffix("\r")
        line = raw.rstrip(" ")
        if len(line) < len(raw) and _escaped_after(line):
            line += " "
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        line = line.removeprefix("!")
        dir_only = line.endswith("/") and not _escaped_after(line[:-1])
        if dir_only:
            line = line[:-1]
        anchored = "/" in line
        line = line.removeprefix("/")
        if not line:
            continue
        regex = _compile_glob(line)
        if regex is not None:
            literal, suffix = _fast_matcher(line)
            rules.append(
                GitIgnoreRule(
                    regex=regex,
                    negated=negated,
                    dir_only=dir_only,
                    anchored=anchored,
                    literal=literal,
                    # A leading star may consume only one path component.
                    suffix=None if anchored else suffix,
                )
            )
    return _RuleSet(rules)


def _match_rule(rule: GitIgnoreRule, target: str) -> bool:
    if rule.literal is not None:
        return target == rule.literal
    if rule.suffix is not None:
        return target.endswith(rule.suffix)
    return rule.regex.match(target) is not None


def matches_scopes(
    path: Path,
    is_dir: bool,
    scopes: list[tuple[Path, tuple[GitIgnoreRule, ...]]],
) -> bool:
    """Return True if ``path`` is ignored by the ordered ``(base_dir, rules)`` scopes."""
    if not scopes:
        return False
    name = path.name
    ignored = False
    num_scopes = len(scopes)
    # Track whether any subsequent scope contains a negation rule so we can short-circuit.
    later_scope_has_neg = [False] * num_scopes
    has_neg = False
    for s_idx in range(num_scopes - 1, -1, -1):
        later_scope_has_neg[s_idx] = has_neg
        if _last_negation_index(scopes[s_idx][1]) >= 0:
            has_neg = True

    for s_idx, (base_dir, rules) in enumerate(scopes):
        last_neg = _last_negation_index(rules)
        future_neg = later_scope_has_neg[s_idx]
        if ignored and last_neg < 0 and not future_neg:
            return True
        # Fast path for positive-only _RuleSet scopes (the common case).
        if not ignored and isinstance(rules, _RuleSet) and last_neg < 0:
            if name in rules.fast_unanchored_names or (
                rules.fast_unanchored_suffixes and name.endswith(rules.fast_unanchored_suffixes)
            ):
                ignored = True
            elif is_dir and (
                name in rules.fast_unanchored_dir_names
                or (rules.fast_unanchored_dir_suffixes and name.endswith(rules.fast_unanchored_dir_suffixes))
            ):
                ignored = True
            else:
                for rule in rules.fast_unanchored_regexes:
                    if (not rule.dir_only or is_dir) and rule.regex.match(name) is not None:
                        ignored = True
                        break
                if not ignored and rules.fast_anchored_rules:
                    rel = _relative_posix(path, base_dir)
                    if rel is not None:
                        for rule in rules.fast_anchored_rules:
                            if (not rule.dir_only or is_dir) and _match_rule(rule, rel):
                                ignored = True
                                break
            if ignored and not future_neg:
                return True
            continue
        rel: str | None = None
        for r_idx, rule in enumerate(rules):
            if ignored and not future_neg and r_idx > last_neg:
                return True
            if rule.dir_only and not is_dir:
                continue
            if rule.negated:
                if not ignored:
                    continue
            elif ignored:
                continue
            if rule.anchored:
                if rel is None:
                    rel = _relative_posix(path, base_dir)
                    if rel is None:
                        break
                target = rel
            else:
                target = name
            if _match_rule(rule, target):
                ignored = not rule.negated
    return ignored


def read_gitignore_rules(
    file_path: Path,
    read_file: Callable[[Path], bytes | None],
) -> tuple[GitIgnoreRule, ...]:
    """Safely read and parse a single gitignore file via a policy-checked reader."""
    try:
        raw = read_file(file_path)
    except Exception:  # noqa: BLE001 - unreadable/denied/symlink ignore files fail closed silently
        return ()
    if not raw or len(raw) > MAX_GITIGNORE_BYTES:
        return ()
    return parse_gitignore(raw.decode("utf-8", errors="replace"))


def load_ancestor_scopes(
    root_path: Path,
    read_file: Callable[[Path], bytes | None],
    *,
    can_descend: Callable[[Path], bool] | None = None,
    stop_root: Path | None = None,
) -> list[tuple[Path, tuple[GitIgnoreRule, ...]]]:
    """Load .git/info/exclude and .gitignore scopes from the enclosing repo/workspace down to ``root_path``."""
    resolved_stop = stop_root.resolve() if stop_root is not None else None
    chain: list[Path] = []
    git_root: Path | None = None
    current = root_path
    while True:
        if can_descend is not None and not can_descend(current):
            break
        chain.append(current)
        git_marker = current / ".git"
        try:
            has_git = git_marker.exists()
        except OSError:
            has_git = False
        if has_git:
            git_root = current
            break
        if resolved_stop is not None and current == resolved_stop:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent

    # If no enclosing .git was found and root_path isn't under stop_root, only use root_path itself.
    if git_root is None and (resolved_stop is None or not root_path.is_relative_to(resolved_stop)):
        chain = [root_path]

    scopes: list[tuple[Path, tuple[GitIgnoreRule, ...]]] = []
    if git_root is not None:
        git_dir = git_root / ".git"
        try:
            if git_dir.is_dir() and not git_dir.is_symlink():
                exclude = git_dir / "info" / "exclude"
                if exclude.is_file():
                    rules = read_gitignore_rules(exclude, read_file)
                    if rules:
                        scopes.append((git_root, rules))
        except OSError:
            pass

    for directory in reversed(chain):
        ignore_file = directory / ".gitignore"
        try:
            exists = ignore_file.is_file()
        except OSError:
            exists = False
        if exists:
            rules = read_gitignore_rules(ignore_file, read_file)
            if rules:
                scopes.append((directory, rules))
    return scopes
