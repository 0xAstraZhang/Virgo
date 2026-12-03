"""Broker atomic file editing with 3-tier tolerant matching and replace_all support."""

from __future__ import annotations

import difflib
import heapq
import json
import re
from collections.abc import Iterator
from contextlib import ExitStack
from itertools import chain, islice, repeat
from pathlib import Path

from ...agent.types import AgentTool, ToolContext, ToolResult
from ...execution import HostContext
from ...file_access import resolve_write_path
from ...i18n import english
from ._common import BOM, MAX_EDIT_BYTES, display_path, file_errors, get_file_lock

_CHAR_MAP = str.maketrans({
    char: normal
    for normal, variants in {
        "'": "‘’‚‛",
        '"': "“”„",
        "-": "–—−",
        " ": "\u00a0\u2009\u202f\u3000",
    }.items()
    for char in variants
})


def _matching_spans(text: str, needle: str, start: int, step: int) -> Iterator[tuple[int, int]]:
    while start >= 0:
        yield start, start + len(needle)
        start = text.find(needle, start + step)


class _EditView:
    """Cache normalized and line-trimmed views across multiple edits on the same file."""

    def __init__(self, content: str):
        self.content = content
        self._normalized: str | None = None
        self._ws_index: tuple[list[str], list[int], list[str]] | None = None

    @property
    def normalized(self) -> str:
        if self._normalized is None:
            self._normalized = self.content.translate(_CHAR_MAP)
        return self._normalized

    @property
    def ws_index(self) -> tuple[list[str], list[int], list[str]]:
        if self._ws_index is None:
            c_lines = self.normalized.split("\n")
            starts = [0]
            for line in c_lines:
                starts.append(starts[-1] + len(line) + 1)
            norm = [line.rstrip() for line in c_lines]
            self._ws_index = (c_lines, starts, norm)
        return self._ws_index


def _locate(view: _EditView, old: str, *, allow_overlap: bool) -> tuple[Iterator[tuple[int, int]], str]:
    """Use the first matching tier and stream its spans in source order."""
    step = 1 if allow_overlap else len(old)
    start = view.content.find(old)
    if start >= 0:
        return _matching_spans(view.content, old, start, step), "exact"
    if not old.strip():
        # Trimming a whitespace-only needle could otherwise match an empty line or EOF.
        return iter(()), ""
    no = old.translate(_CHAR_MAP)
    start = view.normalized.find(no)
    if start >= 0:
        return _matching_spans(view.normalized, no, start, step), "normalized"
    return _whitespace_spans(view, no, allow_overlap), "whitespace"


def _whitespace_spans(view: _EditView, no: str, allow_overlap: bool) -> Iterator[tuple[int, int]]:
    # Line-based match ignoring trailing whitespace.
    c_lines, starts, norm = view.ws_index
    ends_with_newline = no.endswith("\n")
    key = [line.rstrip() for line in no.removesuffix("\n").split("\n")]
    i = 0
    limit = len(c_lines) - len(key) + 1
    while i < limit:
        if norm[i] == key[0] and norm[i : i + len(key)] == key:
            end = starts[i + len(key)] - 1  # the newline ending the last matched line, or end of file
            if ends_with_newline and end < len(view.content):
                end += 1  # old_text covered that newline too; new_text supplies its own
            yield starts[i], end
            i += 1 if allow_overlap else max(1, len(key))
        else:
            i += 1


def _prepare_edit(args: dict) -> dict:
    a = dict(args)
    if isinstance(a.get("edits"), str):
        try:
            a["edits"] = json.loads(a["edits"])
        except json.JSONDecodeError:
            pass
    aliases = {"oldText": "old_text", "newText": "new_text", "replaceAll": "replace_all"}
    # Mixed forms retain their unexpected keys for normal preflight validation.
    if "edits" not in a:
        top = {key: a.pop(key) for key in (*aliases, *aliases.values()) if key in a}
        if top:
            a["edits"] = [top]
    if isinstance(a.get("edits"), list):

        def canonical(edit):
            if not isinstance(edit, dict):
                return edit
            fields = dict(edit)
            for alias, key in aliases.items():
                if alias in fields and key not in fields:
                    fields[key] = fields.pop(alias)
            return fields

        a["edits"] = [canonical(edit) for edit in a["edits"]]
    return a


def _raw_offsets(raw: str, offsets):
    """Map sorted LF-normalized boundaries back to offsets in the original file."""
    crlfs = (m.start() for m in re.finditer("\r\n", raw))
    cr = next(crlfs, None)
    removed = 0
    for offset in offsets:
        while cr is not None and cr - removed < offset:
            removed += 1
            cr = next(crlfs, None)
        yield offset + removed


_SOURCE_BREAK = re.compile(r"[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")


def _breaks(text, start, end):
    # Edit matching has already normalized CRLF to LF.
    return sum(1 for _ in _SOURCE_BREAK.finditer(text, start, end))


def _edit(args: dict, ctx: ToolContext, *, access=None) -> ToolResult:
    access = access or HostContext(ctx.cwd)
    try:
        p = resolve_write_path(args["path"], ctx.cwd)
    except ValueError as error:
        return ToolResult.error(str(error))
    access.check_write(p)
    with get_file_lock()(p), ExitStack() as stack:
        try:
            stream, _, commit = stack.enter_context(
                access.open_mutation(p, create=False, max_read_bytes=MAX_EDIT_BYTES)
            )
        except FileNotFoundError:
            return ToolResult.error(english("tools.fs.file_missing", path=args["path"]))
        except IsADirectoryError:
            return ToolResult.error(english("tools.fs.is_directory", path=args["path"]))
        except ValueError as error:
            return ToolResult.error(str(error))
        try:
            raw = stream.read().decode("utf-8")
        except UnicodeDecodeError:
            return ToolResult.error(english("tools.fs.invalid_utf8", path=args["path"]))
        bom = raw.startswith(BOM)
        if bom:
            raw = raw[1:]
        content = raw.replace("\r\n", "\n")
        view = _EditView(content)
        spans: list[tuple[int, int, str, int, int, int]] = []
        fallback_notes = []
        fallback_count = 0
        matches = []
        replacements = []
        for n, e in enumerate(args["edits"]):
            old = (e.get("old_text") or "").replace("\r\n", "\n")
            new = e["new_text"].replace("\r\n", "\n")
            replace_all = bool(e.get("replace_all"))
            if not old:
                return ToolResult.error(english("tools.fs.edit_empty", index=n))
            found, how = _locate(view, old, allow_overlap=not replace_all)
            sample = list(islice(found, 1 if replace_all else 5))
            if not sample:
                hint = " Read the target lines, including their indentation."
                for anchor in sorted((line.strip() for line in old.split("\n", 4)[:4]), key=len, reverse=True):
                    if len(anchor) >= 4 and (pos := content.find(anchor)) >= 0 and content.find(anchor, pos + 1) < 0:
                        line = _breaks(content, 0, pos) + 1
                        hint = f" Part of old_text occurs on line {line}. Check the surrounding text and indentation."
                        break
                return ToolResult.error(english("tools.fs.edit_missing", index=n, path=args["path"]) + hint)
            if not replace_all and len(sample) > 1:
                lines = [str(_breaks(content, 0, start) + 1) for start, _ in sample]
                count = len(sample) + sum(1 for _ in found)
                if count > len(lines):
                    lines.append("…")
                return ToolResult.error(
                    english(
                        "tools.fs.edit_ambiguous",
                        index=n,
                        count=count,
                        path=args["path"],
                        lines=", ".join(lines),
                    )
                )
            replacements.append((old, new, how))
            matches.append(zip(chain(sample, found), repeat(n), strict=False))

        # Check every requested span in source order, including matches that already have the new text.
        # Keep only changed spans for the write, even if replace_all found many unchanged matches.
        unchanged = {}
        previous_start, first = 0, 1
        previous_end, previous_edit, previous_last = 0, 0, 0
        for (start, end), n in heapq.merge(*matches):
            old, new, how = replacements[n]
            first += _breaks(content, previous_start, start)
            previous_start = start
            last = first + _breaks(content, start, end - 1)
            if previous_end > start:
                return ToolResult.error(english("tools.fs.edit_overlap") +
                                        f" Edits {previous_edit} and {n} overlap on source lines {first}–{min(previous_last, last)}.")
            previous_end, previous_edit, previous_last = end, n, last
            if content[start:end] == new:
                count, line = unchanged.get(n, (0, first))
                unchanged[n] = (count + 1, line)
                continue
            if how != "exact":
                missing_newline = (how == "whitespace" and end == len(content) and old.endswith("\n")
                                   and content.count("\n", start, end) < old.count("\n"))
                method = "whitespace_eof" if missing_newline else how
                fallback_count += 1
                if len(fallback_notes) < 20:
                    fallback_notes.append(english("tools.fs.edit_match_" + method, index=n, first=first, last=last))
            spans.append((start, end, new, n, first, last))

        unchanged_notes = [
            f"edits[{n}]: {count} unchanged ({replacements[n][2]} match, first on line {line}). "
            "The matched source already equals new_text."
            for n, (count, line) in sorted(unchanged.items())
        ]
        offsets = _raw_offsets(raw, (pos for start, end, *_ in spans for pos in (start, end)))
        pieces = []
        previous_end = 0
        for _start, _end, replacement, *_ in spans:
            raw_start, raw_end = next(offsets), next(offsets)
            if "\n" in replacement:
                # Use the first affected line's terminator, or the preceding one at EOF.
                newline = raw.find("\n", raw_start)
                if newline < 0:
                    newline = raw.rfind("\n", 0, raw_start)
                if newline > 0 and raw[newline - 1] == "\r":
                    replacement = replacement.replace("\n", "\r\n")
            pieces.extend((raw[previous_end:raw_start], replacement))
            previous_end = raw_end
        pieces.append(raw[previous_end:])
        updated = "".join(pieces)
        if updated == raw:
            return ToolResult.error("\n".join([english("tools.fs.edit_unchanged"), *unchanged_notes]))
        final = (BOM if bom else "") + updated
        stream.seek(0)
        stream.write(final.encode("utf-8", errors="replace"))
        stream.truncate()
        try:
            commit()
        except ValueError as error:
            return ToolResult.error(str(error))
    locations = ", ".join(f"{first}-{last}" if first != last else str(first)
                          for _, _, _, _, first, last in spans[:20])
    if len(spans) > 20:
        locations += f", … ({len(spans) - 20} more)"
    summary = f"Source lines: {locations}. Line break change: {updated.count(chr(10)) - raw.count(chr(10)):+d}."
    samples = []
    for start, end, new, _, first, _ in spans[:4]:
        common = next((i for i, (a, b) in enumerate(zip(content[start:end], new, strict=False)) if a != b), min(end - start, len(new)))
        offset = max(0, common - 16)
        prefix = "…" if offset else ""
        old_sample = prefix + content[start + offset:min(end, start + offset + 60)] + ("…" if end - start > offset + 60 else "")
        new_sample = prefix + new[offset:offset + 60] + ("…" if len(new) > offset + 60 else "")
        samples.append(f"Line {first}: {old_sample!r} → {new_sample!r}")
    if fallback_count > len(fallback_notes):
        fallback_notes.append(f"{fallback_count - len(fallback_notes)} additional tolerant matches.")
    diff = summary
    if max(len(raw), len(updated)) <= 128 * 1024:
        diff = "".join(difflib.unified_diff(raw.splitlines(keepends=True), updated.splitlines(keepends=True),
                                            "a/" + p.name, "b/" + p.name, n=2))[:20000]
    return ToolResult.text(
        english(
            "tools.fs.edited",
            path=display_path(p, Path(ctx.cwd).resolve()),
            count=len(spans),
            replacements=english("tools.fs.replacements" if len(spans) > 1 else "tools.fs.replacement"),
        )
        + "\n" + "\n".join([summary, *unchanged_notes, *samples, *fallback_notes]),
        details={"path": str(p), "diff": diff[:20000]},
    )


EDIT = AgentTool.builtin(
    "edit",
    file_errors(_edit),
    {
        "path": {"type": "string", "minLength": 1},
        "edits": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "old_text": {"type": "string", "minLength": 1},
                    "new_text": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["old_text", "new_text"],
                "additionalProperties": False,
            },
        },
    },
    required=["path", "edits"],
    additional_properties=False,
    execution_scope="file",
    prepare_arguments=_prepare_edit,
)
