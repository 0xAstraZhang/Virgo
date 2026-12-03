"""Bounded text previews and search excerpts."""

import re

MAX_LINES = 2000
MAX_BYTES = 50 * 1024


def _encode(text):
    return text.encode("utf-8", errors="replace")


def _preview(text: str, max_lines: int, max_bytes: int, *, tail: bool) -> tuple[str, bool]:
    # Every character encodes to at least one byte. Keep a lookahead character
    # to distinguish an exact fit from a byte cut, including a split CRLF.
    if max_lines <= 0 or max_bytes <= 0:
        return "", bool(text)
    window = text
    if max_bytes > 0 and max_lines > 0 and len(text) > max_bytes:
        width = max_bytes + 1
        window = text[-width:] if tail else text[:width]
    lines = window.splitlines(keepends=True)
    if len(lines) > max_lines:
        window = "".join(lines[-max_lines:] if tail else lines[:max_lines])
    data = _encode(window)
    if len(data) <= max_bytes:
        return window, len(window) < len(text) or len(lines) > max_lines
    if tail:
        shown = data[-max_bytes:].decode("utf-8", errors="ignore")
        newline = shown.find("\n")
        return (shown[newline + 1:] if 0 <= newline < len(shown) - 1 else shown), True
    shown = data[:max_bytes].decode("utf-8", errors="ignore")
    return shown[:shown.rfind("\n") + 1] or shown, True


def truncate_head(text: str, max_lines: int = MAX_LINES, max_bytes: int = MAX_BYTES) -> tuple[str, bool]:
    return _preview(text, max_lines, max_bytes, tail=False)


def truncate_tail(text: str, max_lines: int = MAX_LINES, max_bytes: int = MAX_BYTES) -> tuple[str, bool]:
    return _preview(text, max_lines, max_bytes, tail=True)


def exceeds_budget(text: str, max_bytes: int = MAX_BYTES, max_lines: int = MAX_LINES) -> bool:
    return len(text) > max_bytes or len(_encode(text)) > max_bytes or len(text.splitlines()) > max_lines


def search_excerpt(line: str, *, span: tuple[int, int] | None = None) -> str:
    if len(line) <= 500:
        return line
    left, right = span or (0, 0)
    start = min(len(line) - 500, max(0, left - max(0, 500 - (right - left)) // 2))
    return ("…" if start else "") + line[start:start + 500] + ("…" if start + 500 < len(line) else "")


def compile_search(pattern: str, *, fixed_strings=False, ignore_case=False, multiline=False) -> re.Pattern:
    flags = re.IGNORECASE if ignore_case else 0
    if multiline:
        flags |= re.MULTILINE | re.DOTALL
    return re.compile(re.escape(pattern) if fixed_strings else pattern, flags)
