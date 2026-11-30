"""Byte-bounded line windows and match context for displayed text."""

from __future__ import annotations

import codecs
import re
from collections import deque
from collections.abc import Iterable

MAX_OUTPUT_CONTEXT = 20
MAX_OUTPUT_MATCHES = 500
DEFAULT_OUTPUT_MATCHES = 100

MAX_LINES = 2000
MAX_BYTES = 50 * 1024


def _encode(text: str) -> bytes:
    return text.encode("utf-8", errors="replace")


def _cut_bytes(text: str, max_bytes: int, from_end: bool) -> str:
    data = _encode(text)
    if len(data) <= max_bytes:
        return text
    data = data[-max_bytes:] if from_end else data[:max_bytes]
    return data.decode("utf-8", errors="ignore")


def _preview(text: str, max_lines: int, max_bytes: int, *, tail: bool) -> tuple[str, bool]:
    # Every character encodes to at least one byte. Keep a lookahead character
    # to distinguish an exact fit from a byte cut, including a split CRLF.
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


_BLOCK_SIZE = 64 * 1024
_LINE_BREAKS = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"


def _blocks(data):
    for start in range(0, len(data), _BLOCK_SIZE):
        yield data[start:start + _BLOCK_SIZE]


def _line_window(blocks, start_line: int, width: int, *, limit: int | None = None) -> tuple[int | None, str]:
    """Collect a bounded window. A partial scan returns an unknown total."""
    total = 0
    previous = ""
    window = []
    for block in blocks:
        # A continued line or a split CRLF belongs to the previous block's last row.
        first = total + 1
        if previous and (previous not in _LINE_BREAKS or previous == "\r" and block.startswith("\n")):
            first -= 1
        # Most logs use LF or CRLF. Count those without allocating skipped rows.
        other_breaks = any(char in block for char in _LINE_BREAKS[2:])
        if other_breaks:
            count = len(block.splitlines())
        else:
            count = block.count("\n") + (block[-1] not in "\r\n")
            if "\r" in block:
                count += block.count("\r") - block.count("\r\n")
        total = first + count - 1
        if width and start_line <= total:
            section = block
            if start_line > first:
                skip = start_line - first
                if not other_breaks and "\r" not in block:
                    section = block.split("\n", skip)[-1]
                else:
                    section = "".join(block.splitlines(keepends=True)[skip:])
            window.append(section[:width])
            width -= len(window[-1])
        previous = block[-1]
        if limit is not None and (total >= start_line + limit or not width):
            return None, "".join(window)
    return total, "".join(window)


def file_line_window(raw: bytes | Iterable[bytes], offset: int, limit: int | None = None) -> tuple[int | None, list[str]]:
    """Read a line page from a snapshot or a stream of UTF-8 blocks."""
    if isinstance(raw, bytes):
        if len(raw) <= _BLOCK_SIZE:
            lines = raw.decode("utf-8", errors="replace").splitlines(keepends=True)
            return len(lines), lines[offset - 1:]
        raw = _blocks(raw)
    blocks = codecs.iterdecode(raw, "utf-8", errors="replace")
    total, page = _line_window(blocks, offset, MAX_BYTES + 1, limit=limit)
    return total, page.splitlines(keepends=True)


def exceeds_budget(text: str) -> bool:
    return len(text) > MAX_BYTES or len(_encode(text)) > MAX_BYTES or len(text.splitlines()) > MAX_LINES


_SEARCH_LINE_CHARS = 500


def search_excerpt(line: str, match: re.Match | None = None, *, max_bytes: int | None = None) -> str:
    """Keep the first hit and nearby text visible within a bounded line excerpt."""
    if match is None and max_bytes is None:
        return line if len(line) <= _SEARCH_LINE_CHARS else line[:_SEARCH_LINE_CHARS] + "…"
    width = min(len(line), _SEARCH_LINE_CHARS)
    hit_start, hit_end = match.span() if match is not None else (0, 0)
    hit_width = min(hit_end - hit_start, width)
    while True:
        padding = (width - hit_width) // 2
        start = min(len(line) - width, max(0, hit_start - padding))
        end = start + width
        text = ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")
        if max_bytes is None or (size := len(_encode(text))) <= max_bytes:
            return text
        if width == hit_width:
            # A tiny page can fit the hit even when its ellipses would crowd it out.
            return _cut_bytes(line[hit_start:hit_start + hit_width], max_bytes, from_end=False)
        width = max(hit_width, min(width - 1, width * max_bytes // size))


def literal_bytes(pattern: str, *, fixed_strings: bool, ignore_case: bool) -> bytes | None:
    # A replacement character can also match malformed UTF-8 which never
    # contained its own encoding. Use the decoded matcher in that case.
    literal = fixed_strings or all(char not in pattern for char in r".^$*+?{}[]\|()")
    if literal and not ignore_case and pattern and "\ufffd" not in pattern:
        try:
            return pattern.encode("utf-8")
        except UnicodeEncodeError:
            pass
    return None


def compile_search(pattern: str, *, fixed_strings: bool, ignore_case: bool) -> re.Pattern:
    return re.compile(re.escape(pattern) if fixed_strings else pattern, re.IGNORECASE if ignore_case else 0)


class SearchContext:
    """Emit matching rows and their overlapping context once, in source order."""

    def __init__(self, count: int):
        self.before = deque(maxlen=count)
        self.after = 0

    def rows(self, number: int, line: str, match: re.Match | None, *, max_bytes: int | None = None):
        if match is not None:
            yield from self.before
            self.before.clear()
            yield number, ":", search_excerpt(line, match, max_bytes=max_bytes)
            self.after = self.before.maxlen
        elif self.after:
            yield number, "-", search_excerpt(line)
            self.after -= 1
        elif self.before.maxlen:
            self.before.append((number, "-", search_excerpt(line)))
