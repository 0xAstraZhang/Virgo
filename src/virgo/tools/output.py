"""Bounded tool output backed by private Broker records and opaque output IDs.

Children receive a pipe, never the private spool descriptor or filesystem path.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..ai.types import TextContent
from ..i18n import english
from ..output_store import OutputRecord, private_output_store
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
    visible_byte_window,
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
    source_tail: bytes | None = None
    tail_end: int | None = None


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


def bound(text: str, cwd: Path, prefix: str, keep: str = "head", *, max_bytes: int = MAX_BYTES, max_lines: int = MAX_LINES,
          execution_context=None) -> CommandOutput:
    """Bound in-memory text, spilling the full text to private storage when it is cut."""
    shown, cut = (truncate_tail if keep == "tail" else truncate_head)(text, max_bytes=max_bytes, max_lines=max_lines)
    record = save_output(text, cwd, prefix, execution_context=execution_context) if cut else None
    size = len(text) if text.isascii() else sum(len(_encode(block)) for block in _blocks(text))
    return CommandOutput(shown, record, cut, size)


def budget(text: str, cwd: Path, prefix: str, keep: str = "head", *, execution_context=None) -> str:
    """Fit the preview within the byte and line limits."""
    return budget_with_record(text, cwd, prefix, keep, execution_context=execution_context)[0]


def budget_with_record(
    text: str, cwd: Path, prefix: str, keep: str = "head", *, execution_context=None,
    max_bytes: int = MAX_BYTES, max_lines: int = MAX_LINES,
) -> tuple[str, OutputRecord | None]:
    """Fit both the preview and its private output ID within the byte and line limits."""
    if not exceeds_budget(text, max_bytes, max_lines):
        return text, None
    record = save_output(text, cwd, prefix, execution_context=execution_context)
    total, _ = _line_window(_blocks(text), 1, 0)
    where = english("tools.output.last" if keep == "tail" else "tools.output.first")

    def render(shown: str, count: int) -> str:
        return english("tools.output.budget", shown=shown, where=where, count=count, total=total, path=record)

    # Reserve space for the largest possible count, the separators and the actual ID.
    notice = render("", min(total, max_lines))
    truncate = truncate_tail if keep == "tail" else truncate_head
    shown, _ = truncate(text, max_lines=max_lines - len(notice.splitlines()),
                        max_bytes=max_bytes - len(_encode(notice)))
    return render(shown, len(shown.splitlines())), record


def _text_preview_plan(content):
    """Budget text including the separators used by text-only provider protocols."""
    texts = [block.text for block in content if isinstance(block, TextContent)]
    count = len(texts)
    if count <= 1:
        return content, MAX_BYTES, MAX_LINES
    if sum(map(len, texts)) + count - 1 <= MAX_BYTES and not exceeds_budget("\n".join(texts)):
        return content, MAX_BYTES, MAX_LINES
    if count == len(content) and (count > 64 or all(not exceeds_budget(text) for text in texts)):
        # Many individually small blocks should require just one output lookup.
        return [TextContent("\n".join(texts))], MAX_BYTES, MAX_LINES
    if count > 64:
        # Per-block receipts would themselves consume the budget. Index the images in the saved text.
        images, parts = [], []
        for block in content:
            if isinstance(block, TextContent):
                parts.append(block.text)
            else:
                images.append(block)
                parts.append(f"[Image {len(images)}]")
        return [TextContent("\n".join(parts)), *images], MAX_BYTES, MAX_LINES
    # Keep small blocks intact and split the remaining budget among oversized blocks.
    remaining_bytes, remaining_lines = MAX_BYTES - count + 1, MAX_LINES - count + 1
    pending = texts.copy()
    while pending:
        byte_share, line_share = remaining_bytes // len(pending), remaining_lines // len(pending)
        small = [t for t in pending if not exceeds_budget(t, byte_share, line_share)]
        if not small:
            return content, byte_share, line_share
        remaining_bytes -= sum(len(_encode(t)) for t in small)
        remaining_lines -= sum(len(t.splitlines()) for t in small)
        pending = [t for t in pending if exceeds_budget(t, byte_share, line_share)]
    return content, MAX_BYTES, MAX_LINES


def _block_texts(content):
    return tuple(block.text if isinstance(block, TextContent) else None for block in content)


def budget_result_text(result, cwd, name, execution_context, *, page_with_cursor=False, remember=False):
    """Retain original text before shortening it. Return the first storage failure for diagnostics."""
    if result._budgeted_blocks is not None and result._budgeted_blocks == _block_texts(result.content):
        return None
    content, max_bytes, max_lines = ((result.content, MAX_BYTES, MAX_LINES) if page_with_cursor
                                     else _text_preview_plan(result.content))
    bounded, records = [], []
    failure = None
    for block in content:
        if isinstance(block, TextContent) and exceeds_budget(block.text, max_bytes, max_lines):
            if execution_context is None:
                result.is_error = True
                block = TextContent("The tool already ran. Storing its oversized output requires an originating runtime.")
            else:
                try:
                    preview, record = budget_with_record(block.text, cwd, name, execution_context=execution_context,
                                                         max_bytes=max_bytes, max_lines=max_lines)
                    records.append(record)
                    block = TextContent(preview)
                except Exception as error:
                    failure = failure or error
                    result.is_error = True
                    block = TextContent(english("tools.output.store_failed"))
        bounded.append(block)
    result.content = bounded
    result._budgeted_blocks = _block_texts(bounded) if remember else None
    result.details = add_output_records(result.details, records)
    return failure


def output_ids(details) -> list[str]:
    """Return the primary ID followed by any other retained output IDs."""
    if not isinstance(details, dict) or not isinstance(primary := details.get("output_id"), str):
        return []
    stored = details.get("output_ids")
    others = [item for item in stored if isinstance(item, str)] if isinstance(stored, list) else []
    return list(dict.fromkeys([primary, *others]))


def add_output_records(details, records: list[OutputRecord]):
    """Index new records without replacing existing primary IDs or opaque metadata."""
    if not records or (details is not None and not isinstance(details, dict)):
        return details
    identifiers = list(dict.fromkeys([*output_ids(details), *(record.id for record in records)]))
    result = {} if details is None else details
    result["output_id"] = identifiers[0]
    if len(identifiers) > 1:
        result["output_ids"] = identifiers
    return result


def save_output_bytes(data: bytes, cwd: Path, prefix: str, *, execution_context=None) -> OutputRecord:
    record, stream = open_output(cwd, prefix, execution_context=execution_context)
    try:
        with stream:
            for start in range(0, len(data), 64 * 1024):
                stream.write(data[start : start + 64 * 1024])
    except BaseException:
        record.unlink(missing_ok=True)
        raise
    return record


def open_output(cwd: Path, prefix: str, *, execution_context=None):
    if execution_context is not None:
        return execution_context.open_output(cwd, prefix)
    return private_output_store().create(prefix)


def open_deferred_output(cwd: Path, prefix: str, *, spill_after: int = MAX_BYTES, execution_context=None):
    if execution_context is not None:
        factory = getattr(execution_context, "open_deferred_output", None)
        return factory(cwd, prefix, spill_after=spill_after) if factory is not None else None
    return private_output_store().create_deferred(prefix, spill_after=spill_after)


def read_output(record: OutputRecord, *, max_bytes: int = MAX_BYTES, max_lines: int = MAX_LINES,
                execution_context=None) -> CommandOutput:
    store = execution_context.outputs if execution_context is not None else record.store
    data, total, start = store.read(record, limit=max_bytes, tail=True, align_utf8=True)
    text, cut = truncate_tail(
        data.decode("utf-8", errors="replace"), max_bytes=max_bytes, max_lines=max_lines
    )
    end = start + len(data)
    return CommandOutput(text, record, start > 0 or end < total or cut, total, source_tail=data, tail_end=end)


def display_output(output: CommandOutput, *, max_bytes: int = MAX_BYTES, reserved_bytes: int = 0,
                   reserved_lines: int = 3) -> str:
    """Render within the total preview budget. By default leave three lines for foreground status."""
    available = max(0, max_bytes - reserved_bytes)
    text = output.text.rstrip() or english("tools.output.empty")
    if not output.truncated and len(_encode(text)) <= available:
        return text

    def header_for(start, end, lines):
        return english(
            "tools.output.truncated", start=start, end=end, lines=lines, max_lines=MAX_LINES,
            max_kb=str(max_bytes / 1024).removesuffix(".0"), total=output.total_bytes, path=output.path,
        )

    raw = output.source_tail if output.source_tail is not None else _encode(output.text)
    end = output.tail_end if output.tail_end is not None else output.total_bytes
    header = header_for(end, end, MAX_LINES)
    # Include the pointer in the budget so the harness won't truncate the tail again.
    body_bytes = available - len(_encode(header))
    if body_bytes <= 0:
        return _encode(header)[:available].decode("utf-8", errors="ignore")
    window = visible_byte_window(raw, tail=True, max_bytes=body_bytes,
                                 max_lines=MAX_LINES - reserved_lines - len(header.splitlines()))
    text = window.decode("utf-8", errors="replace")
    return header_for(end - len(window), end, len(text.splitlines())) + text


def make_read_output_tool(resolve_context):
    from .read_output import make_reader

    return make_reader(resolve_context)
