"""Shared constants, path formatting, and execution binding for Broker file tools."""

from __future__ import annotations

import re
import sys
import zlib
from dataclasses import replace
from functools import wraps
from pathlib import Path

from ...agent.types import AgentTool, ToolResult
from ...execution import FileAccessDenied
from ...file_access import MAX_WALK_FILES, resolve_read_path, resolve_write_path
from ...paths import file_lock as _default_file_lock

BOM = "\ufeff"
MAX_GREP_FILE_BYTES = 5 * 1024 * 1024
MAX_EDIT_BYTES = 20 * 1024 * 1024


MAX_DISPLAY_LINE_CHARS = 4000


def split_lines(text: str) -> list[str]:
    """Split text on LF/CRLF lines (matching ripgrep and POSIX/Windows text editors)."""
    if not text:
        return []
    if text.endswith("\n"):
        text = text[:-1]
    return [line.removesuffix("\r") for line in text.split("\n")]


def line_hash(line: str) -> str:
    data = line.rstrip("\r\n").encode("utf-8", errors="replace")
    return f"{zlib.crc32(data) & 0xff:02x}"


def format_hashline(lineno: int, line: str, *, max_chars: int = MAX_DISPLAY_LINE_CHARS) -> str:
    body = line.rstrip("\r\n")
    shown = body if len(body) <= max_chars else f"{body[:max_chars]} ... [+{len(body) - max_chars} chars]"
    return f"{lineno}:{line_hash(body)}|{shown}"


def parse_anchor(anchor: str) -> tuple[int, str]:
    match = re.fullmatch(r"([0-9]+):([0-9a-fA-F]{2})", anchor.strip())
    if not match or not (number := int(match[1])):
        raise ValueError(f"Invalid anchor {anchor!r}. Expected a positive line number and two hex digits (42:a3).")
    return number, match[2].lower()


def display_path(p: Path, cwd: Path) -> str:
    try:
        return p.relative_to(cwd).as_posix()
    except ValueError:
        return str(p)


def get_file_lock():
    """Allow tests to hook virgo.tools.fs.file_lock without introducing import cycles."""
    pkg = sys.modules.get("virgo.tools.fs")
    return getattr(pkg, "file_lock", _default_file_lock) if pkg is not None else _default_file_lock


def get_max_walk_files() -> int:
    """Allow tests to override virgo.tools.fs.MAX_WALK_FILES without import cycles."""
    pkg = sys.modules.get("virgo.tools.fs")
    return int(getattr(pkg, "MAX_WALK_FILES", MAX_WALK_FILES)) if pkg is not None else MAX_WALK_FILES


def file_errors(operation):
    """Report filesystem failures inline while preserving Broker denial receipts."""
    @wraps(operation)
    def execute(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except FileAccessDenied:
            raise
        except OSError as error:
            return ToolResult.error(str(error))

    return execute


def make_file_tool(tool: AgentTool, execution) -> AgentTool:
    """Bind file operations to an immutable caller-owned execution context."""
    mutating = not tool.read_only

    def execute(args, ctx):
        access = execution(ctx)
        try:
            result = tool.execute(args, ctx, access=access)
        except FileAccessDenied as error:
            facts = {
                **access.describe(),
                "kind": "resource_denied",
                "dimension": error.dimension,
                "target": error.target,
                "payload_started": False,
                "side_effects": "unknown" if mutating else "none",
            }
            return ToolResult.error(str(error), details={"status": "resource_denied", "boundary": facts})
        result.details = {
            **(result.details or {}),
            "boundary": {
                **access.describe(),
                "payload_started": True,
                "side_effects": "possible" if mutating else "none",
            },
        }
        return result

    def batch_path(args, cwd):
        resolve = resolve_read_path if tool.read_only else resolve_write_path
        return resolve(args.get("path") or ".", cwd)

    def batch_write_target(event, path):
        # Host edits follow a final symlink on commit. Restricted mutations reject it.
        if execution(event).policy.unrestricted and path.is_symlink():
            return path.resolve()
        return None

    return replace(tool, execute=execute, execution_scope="file", batch_path=batch_path,
                   batch_write_target=batch_write_target if mutating else None)
