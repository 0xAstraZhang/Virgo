"""Bounded tool output backed by private Broker records and opaque output IDs.

Children receive a pipe, never the private spool descriptor or filesystem path.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..i18n import Translator
from ..output_store import OutputRecord, leading_utf8_continuations, private_output_store
from .output_text import DEFAULT_OUTPUT_MATCHES as DEFAULT_OUTPUT_MATCHES
from .output_text import (
    MAX_BYTES,
    MAX_LINES,
    _blocks,
    _encode,
    _line_window,
    exceeds_budget,
    truncate_head,
    truncate_tail,
)
from .output_text import MAX_OUTPUT_CONTEXT as MAX_OUTPUT_CONTEXT
from .output_text import MAX_OUTPUT_MATCHES as MAX_OUTPUT_MATCHES
from .output_text import file_line_window as file_line_window
from .output_text import search_excerpt as search_excerpt


@dataclass(frozen=True)
class CommandOutput:
    text: str
    path: OutputRecord | Path | None = None
    truncated: bool = False
    total_bytes: int = 0
    boundary: dict | None = None


def save_output(text: str, cwd: Path, prefix: str, *, execution_context=None) -> OutputRecord:
    record, stream = open_output(cwd, prefix, execution_context=execution_context)
    try:
        with stream:
            for block in _blocks(text):
                stream.write(_encode(block))
    except BaseException:
        record.unlink(missing_ok=True)
        raise
    return record


def bound(text: str, cwd: Path, prefix: str, keep: str = "head", *, max_bytes: int = MAX_BYTES,
          execution_context=None) -> CommandOutput:
    """Bound in-memory text, spilling the full text to private storage when it is cut."""
    shown, cut = (truncate_tail if keep == "tail" else truncate_head)(text, max_bytes=max_bytes)
    record = save_output(text, cwd, prefix, execution_context=execution_context) if cut else None
    size = len(text) if text.isascii() else sum(len(_encode(block)) for block in _blocks(text))
    return CommandOutput(shown, record, cut, size)


def budget(text: str, cwd: Path, prefix: str, keep: str = "head", *, t=None, execution_context=None) -> str:
    """Fit both the preview and its private output ID within the byte and line limits."""
    if not exceeds_budget(text):
        return text
    record = save_output(text, cwd, prefix, execution_context=execution_context)
    t = t or Translator()
    total, _ = _line_window(_blocks(text), 1, 0)
    where = t("tools.output.last" if keep == "tail" else "tools.output.first")

    def render(shown: str, count: int) -> str:
        return t("tools.output.budget", shown=shown, where=where, count=count, total=total, path=record)

    # Reserve space for the largest possible count, the separators and the actual ID.
    notice = render("", min(total, MAX_LINES))
    truncate = truncate_tail if keep == "tail" else truncate_head
    shown, _ = truncate(text, max_lines=MAX_LINES - len(notice.splitlines()),
                        max_bytes=MAX_BYTES - len(_encode(notice)))
    return render(shown, len(shown.splitlines()))


def open_output(cwd: Path, prefix: str, *, execution_context=None):
    if execution_context is not None:
        return execution_context.open_output(cwd, prefix)
    return private_output_store().create(prefix)


def read_output(record: OutputRecord, *, max_bytes: int = MAX_BYTES, max_lines: int = MAX_LINES,
                execution_context=None) -> CommandOutput:
    store = execution_context.outputs if execution_context is not None else record.store
    data, total, start = store.read(record, limit=max_bytes, tail=True)
    # Don't render the continuation bytes of a UTF-8 character cut by the seek.
    if start:
        data = data[leading_utf8_continuations(data, len(data)):]
    text, cut = truncate_tail(
        data.decode("utf-8", errors="replace"), max_bytes=max_bytes, max_lines=max_lines
    )
    return CommandOutput(text, record, start > 0 or cut, total)


def display_output(output: CommandOutput, *, max_bytes: int = MAX_BYTES, reserved_bytes: int = 0, t=None) -> str:
    """Render within the total preview budget, allowing for caller-supplied text."""
    t = t or Translator()
    available = max(0, max_bytes - reserved_bytes)
    text = output.text.rstrip() or t("tools.output.empty")
    if not output.truncated and len(_encode(text)) <= available:
        return text
    header = t(
        "tools.output.truncated",
        max_lines=MAX_LINES,
        max_kb=str(max_bytes / 1024).removesuffix(".0"),
        total=output.total_bytes,
        path=output.path,
    )
    # Include the pointer in the budget so the harness won't truncate the tail again.
    body_bytes = available - len(_encode(header))
    if body_bytes <= 0:
        return _encode(header)[:available].decode("utf-8", errors="ignore")
    text, _ = truncate_tail(text, max_bytes=body_bytes)
    return header + text


def make_read_output_tool(resolve_context):
    from .read_output import make_reader

    return make_reader(resolve_context)
