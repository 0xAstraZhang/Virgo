"""Byte-bounded line windows and match context for displayed text."""

from __future__ import annotations

import codecs
import re
from collections import deque
from collections.abc import Callable, Iterable

MAX_OUTPUT_CONTEXT = 20
MAX_OUTPUT_MATCHES = 500
DEFAULT_OUTPUT_MATCHES = 100

MAX_LINES = 2000
MAX_BYTES = 50 * 1024


def _encode(text: str) -> bytes:
    return text.encode("utf-8", errors="replace")


def visible_byte_window(data: bytes, *, tail: bool = False, max_lines: int = MAX_LINES,
                        max_bytes: int = MAX_BYTES) -> bytes:
    """Keep a contiguous source range whose decoded text will fit the model-visible block."""
    if max_lines <= 0 or max_bytes <= 0:
        return b""
    # Surrogate escapes preserve source offsets even for raw command output that isn't valid UTF-8.
    text = data.decode("utf-8", errors="surrogateescape")
    lines = text.splitlines(keepends=True)
    if len(lines) > max_lines:
        text = "".join(lines[-max_lines:] if tail else lines[:max_lines])
        data = text.encode("utf-8", errors="surrogateescape")
    if len(data.decode("utf-8", errors="replace").encode("utf-8")) <= max_bytes:
        return data

    # An invalid byte can expand to a three-byte replacement character when shown to the model.
    used = kept = 0
    for char in reversed(text) if tail else text:
        width = len(char.encode("utf-8", errors="surrogateescape"))
        display_width = 3 if 0xDC80 <= ord(char) <= 0xDCFF else width
        if used + display_width > max_bytes:
            break
        used += display_width
        kept += width
    return data[len(data) - kept:] if tail else data[:kept]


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


def _line_window(blocks, start_line: int, width: int, *, limit: int | None = None,
                 skip_prefix: Callable[[str], None] | None = None) -> tuple[int | None, str]:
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
        if any(char in block for char in _LINE_BREAKS[2:]):
            count = len(block.splitlines())
        else:
            count = block.count("\n") + (block[-1] not in "\r\n")
            if "\r" in block:
                count += block.count("\r") - block.count("\r\n")
        total = first + count - 1
        if width and start_line <= total:
            section = block
            if start_line > first:
                parts = block.splitlines(keepends=True)
                index = start_line - first
                if skip_prefix is not None:
                    skip_prefix("".join(parts[:index]))
                section = "".join(parts[index:])
            window.append(section[:width])
            width -= len(window[-1])
        elif start_line > total and skip_prefix is not None:
            skip_prefix(block)
        previous = block[-1]
        if limit is not None and (total >= start_line + limit or not width):
            return None, "".join(window)
    return total, "".join(window)


def file_line_page(
    raw: bytes | Iterable[bytes], offset: int, limit: int | None = None,
) -> tuple[int | None, list[str], int]:
    """Read a line page and locate its first byte in the original stream."""
    byte_start = 0

    def skip_prefix(text: str) -> None:
        nonlocal byte_start
        byte_start += len(text) if text.isascii() else len(text.encode("utf-8", errors="surrogateescape"))

    # Keep raw byte lengths of skipped malformed UTF-8, but use replacement characters for the visible page.
    errors = "surrogateescape" if offset > 1 else "replace"
    if isinstance(raw, bytes):
        if len(raw) <= _BLOCK_SIZE:
            lines = raw.decode("utf-8", errors=errors).splitlines(keepends=True)
            if offset == 1:
                return len(lines), lines, 0
            skip_prefix("".join(lines[:offset - 1]))
            page = raw[byte_start:].decode("utf-8", errors="replace")
            return len(lines), page.splitlines(keepends=True), byte_start
        raw = _blocks(raw)
    blocks = codecs.iterdecode(raw, "utf-8", errors=errors)
    total, page = _line_window(blocks, offset, MAX_BYTES + 1, limit=limit,
                               skip_prefix=skip_prefix if offset > 1 else None)
    if offset > 1 and not page.isascii():
        page = page.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")
    return total, page.splitlines(keepends=True), byte_start


def file_line_window(raw: bytes | Iterable[bytes], offset: int, limit: int | None = None) -> tuple[int | None, list[str]]:
    """Return the line-count and rows exposed by the output module."""
    total, lines, _ = file_line_page(raw, offset, limit)
    return total, lines


def exceeds_budget(text: str, max_bytes: int = MAX_BYTES, max_lines: int = MAX_LINES) -> bool:
    return len(text) > max_bytes or len(_encode(text)) > max_bytes or len(text.splitlines()) > max_lines


_SEARCH_LINE_CHARS = 500


def search_excerpt(line: str, match: re.Match | None = None, *, span: tuple[int, int] | None = None,
                   max_bytes: int | None = None) -> str:
    """Keep the first hit and nearby text visible within a bounded line excerpt."""
    if match is not None:
        span = match.span()
    if span is None and max_bytes is None:
        return line if len(line) <= _SEARCH_LINE_CHARS else line[:_SEARCH_LINE_CHARS] + "…"
    width = min(len(line), _SEARCH_LINE_CHARS)
    hit_start, hit_end = span or (0, 0)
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


def compile_search(pattern: str, *, fixed_strings: bool, ignore_case: bool) -> re.Pattern:
    return re.compile(re.escape(pattern) if fixed_strings else pattern, re.IGNORECASE if ignore_case else 0)


class SearchContext:
    """Emit matching rows and their overlapping context once, in source order."""

    def __init__(self, count: int):
        self.before = deque(maxlen=count)
        self.after = 0

    def rows(self, number: int, line: str, span: tuple[int, int] | None, *, max_bytes: int | None = None):
        if span is not None:
            yield from self.before
            self.before.clear()
            yield number, ":", search_excerpt(line, span=span, max_bytes=max_bytes)
            self.after = self.before.maxlen
        elif self.after:
            yield number, "-", search_excerpt(line)
            self.after -= 1
        elif self.before.maxlen:
            self.before.append((number, "-", search_excerpt(line)))
