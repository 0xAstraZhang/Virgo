"""Lightweight, policy-safe .gitignore matching for Broker file traversal.

Uses ``pathspec``'s GitIgnoreSpec in pure Python with zero external subprocesses
so Broker file tools enforce PermissionPolicy directly and never execute
untrusted repository hooks/config.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pathspec import GitIgnoreSpec
from pathspec.patterns.gitignore import GitIgnorePatternError
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

MAX_GITIGNORE_BYTES = 512 * 1024

_POSIX_CLASSES: dict[str, str] = {
    "[:alnum:]": "0-9A-Za-z",
    "[:alpha:]": "A-Za-z",
    "[:ascii:]": r"\x00-\x7f",
    "[:blank:]": " \t",
    "[:cntrl:]": r"\x00-\x1f\x7f",
    "[:digit:]": "0-9",
    "[:graph:]": r"\x21-\x7e",
    "[:lower:]": "a-z",
    "[:print:]": r"\x20-\x7e",
    "[:punct:]": r"!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~",
    "[:space:]": r" \t\r\n\f\v",
    "[:upper:]": "A-Z",
    "[:word:]": "0-9A-Za-z_",
    "[:xdigit:]": "0-9A-Fa-f",
}
_POSIX_CLASS_RE = re.compile("|".join(re.escape(name) for name in _POSIX_CLASSES))
_BRACKET_MARKER_RE = re.compile(r"\x00([0-9]+)\x00")


def _mask_posix_brackets(pattern: str) -> tuple[str, list[str]]:
    """Save POSIX bracket regexes for insertion after pathspec translates the glob."""
    if "[:" not in pattern or "\x00" in pattern:
        return pattern, []
    out: list[str] = []
    brackets: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            out.append(pattern[i : i + 2])
            i += 2
            continue
        if ch == "[":
            j = i + 1
            negated = j < n and pattern[j] in "!^"
            if negated:
                j += 1
            body: list[str] = []
            if j < n and pattern[j] == "]":
                body.append(r"\]")
                j += 1
            has_posix_class = False
            while j < n:
                char = pattern[j]
                if char == "\\" and j + 1 < n:
                    body.append(re.escape(pattern[j + 1]))
                    j += 2
                    continue
                if char == "[" and (match := _POSIX_CLASS_RE.match(pattern, j)):
                    body.append(_POSIX_CLASSES[match[0]])
                    has_posix_class = True
                    j = match.end()
                    continue
                if char == "]":
                    break
                body.append(r"\[" if char == "[" else char)
                j += 1
            if j < n:
                if has_posix_class:
                    out.append(f"\x00{len(brackets)}\x00")
                    # Bracket expressions consume a filename character, even for
                    # classes whose ASCII ranges include '/' and for negation.
                    brackets.append(f"(?!/)[{'^' if negated else ''}{''.join(body)}]")
                else:
                    out.append(pattern[i : j + 1])
                i = j + 1
                continue
        out.append(ch)
        i += 1
    return "".join(out), brackets


class _VirgoGitIgnorePattern(GitIgnoreSpecPattern):
    """GitIgnoreSpecPattern with POSIX bracket classes and non-self-matching ``dir/**``."""

    @classmethod
    def pattern_to_regex(cls, pattern: str) -> tuple[str | None, bool | None]:
        masked, brackets = _mask_posix_brackets(pattern)
        regex, include = super().pattern_to_regex(masked)
        if regex is None:
            return regex, include
        if brackets:
            regex = _BRACKET_MARKER_RE.sub(lambda match: brackets[int(match[1])], regex)
        # In Git, ``cache/**`` ignores everything *inside* ``cache/`` but not the
        # directory itself, allowing nested negations such as ``!cache/keep.txt``.
        # GitIgnoreSpecPattern emits a bare trailing ``/`` solely for ``.../**``
        # rules (directory-only rules end with ``(?P<ps_d>/)``).
        if regex.endswith("/"):
            regex += "."
        return regex, include


@dataclass(frozen=True)
class GitIgnoreRules:
    """Compiled gitignore scope backed by ``pathspec.GitIgnoreSpec``."""

    spec: GitIgnoreSpec
    has_negation: bool

    def __bool__(self) -> bool:
        return bool(self.spec.patterns)

    def check(self, target: str) -> bool | None:
        return self.spec.check_file(target, separators=("/",)).include

    def match(self, target: str) -> bool:
        return self.spec.match_file(target, separators=("/",))


_EMPTY_RULES = GitIgnoreRules(GitIgnoreSpec([], backend="simple"), False)


def _relative_posix(path: Path, base_dir: Path) -> str | None:
    path_str = str(path)
    base_str = str(base_dir)
    prefix = base_str if base_str.endswith(os.sep) else base_str + os.sep
    if path_str.startswith(prefix):
        rel = path_str[len(prefix) :]
        return rel.replace("\\", "/") if os.sep == "\\" else rel
    try:
        return path.relative_to(base_dir).as_posix()
    except ValueError:
        return None


def parse_gitignore(text: str) -> GitIgnoreRules:
    """Parse the contents of a ``.gitignore`` or ``.git/info/exclude`` file."""
    cleaned = text.removeprefix("\ufeff")
    patterns: list[_VirgoGitIgnorePattern] = []
    has_negation = False
    for line in cleaned.splitlines():
        try:
            compiled = _VirgoGitIgnorePattern(line)
        except (GitIgnorePatternError, re.error):
            continue
        if compiled.include is None:
            continue
        if compiled.include is False:
            has_negation = True
        patterns.append(compiled)
    if not patterns:
        return _EMPTY_RULES
    # POSIX bracket regexes use a negative lookahead, which requires Python re.
    return GitIgnoreRules(GitIgnoreSpec(patterns, backend="simple"), has_negation)


def matches_scopes(
    path: Path,
    is_dir: bool,
    scopes: list[tuple[Path, GitIgnoreRules]],
) -> bool:
    """Return True if ``path`` is ignored by the ordered ``(base_dir, rules)`` scopes."""
    if not scopes:
        return False
    if len(scopes) == 1:
        base_dir, rules = scopes[0]
        rel = _relative_posix(path, base_dir)
        if rel is None:
            return False
        return rules.match(rel + "/" if is_dir else rel)
    num_scopes = len(scopes)
    # Track whether any subsequent scope contains a negation rule so we can short-circuit.
    later_has_neg = [False] * num_scopes
    has_neg = False
    for idx in range(num_scopes - 1, -1, -1):
        later_has_neg[idx] = has_neg
        if scopes[idx][1].has_negation:
            has_neg = True

    ignored = False
    for idx, (base_dir, rules) in enumerate(scopes):
        if ignored and not rules.has_negation and not later_has_neg[idx]:
            return True
        if ignored and not rules.has_negation:
            continue
        rel = _relative_posix(path, base_dir)
        if rel is None:
            continue
        target = rel + "/" if is_dir else rel
        verdict = rules.check(target)
        if verdict is not None:
            ignored = verdict
            if ignored and not later_has_neg[idx]:
                return True
    return ignored


def read_gitignore_rules(
    file_path: Path,
    read_file: Callable[[Path], bytes | None],
) -> GitIgnoreRules:
    """Safely read and parse a single gitignore file via a policy-checked reader."""
    try:
        raw = read_file(file_path)
    except Exception:  # noqa: BLE001 - unreadable/denied/symlink ignore files fail closed silently
        return _EMPTY_RULES
    if not raw or len(raw) > MAX_GITIGNORE_BYTES:
        return _EMPTY_RULES
    return parse_gitignore(raw.decode("utf-8", errors="replace"))


def load_ancestor_scopes(
    root_path: Path,
    read_file: Callable[[Path], bytes | None],
    *,
    can_descend: Callable[[Path], bool] | None = None,
    stop_root: Path | None = None,
) -> list[tuple[Path, GitIgnoreRules]]:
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

    scopes: list[tuple[Path, GitIgnoreRules]] = []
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
