"""Ordered multi-file changes through the calling task's file boundary."""
from __future__ import annotations

import json
import os
import stat
from contextlib import ExitStack

from ..agent.types import AgentTool, ToolResult
from ..diagnostics import safe_text
from ..execution import FileAccessDenied, HostContext
from ..file_access import resolve_write_path
from ..paths import file_lock
from .fs import EDIT, _edit, _write

_PATH = {"type": "string", "minLength": 1}
_FIELDS = {
    "edit": {"edits": EDIT.parameters["properties"]["edits"]},
    "create": {"content": {"type": "string"}},
    "move": {"destination": dict(_PATH)},
    "delete": {},
}


def change_paths(args, cwd):
    for change in args["changes"]:
        op = change["op"]
        if set(change) != {"op", "path", *_FIELDS[op]}:
            raise ValueError(f"Invalid fields for {op} on {change['path']}")
        path = resolve_write_path(change["path"], cwd)
        if op == "move":
            yield "read", path
            yield "write", resolve_write_path(change["destination"], cwd)
        yield "write", path


def _relocate_or_delete(path, destination, access):
    paths = {path} if destination is None else {path, destination}
    with ExitStack() as locks:
        for target in sorted(paths):
            locks.enter_context(file_lock(target))
            access.check_write(target)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"Expected a regular file: {path}")
        if destination is None:
            path.unlink()
        else:
            access.check_read(path)
            if os.path.lexists(destination):
                raise FileExistsError(f"Move destination already exists: {destination}")
            # Exclusive publication also protects against other processes creating the target.
            os.link(path, destination)
            try:
                path.unlink()
            except OSError as error:
                raise OSError(f"Destination {destination} created; source {path} could not be removed: {error}") from error


def _changes(args, ctx, *, access=None):
    access = access or HostContext(ctx.cwd)
    completed = []
    try:
        # Check every declared target before the first write, including move sources and destinations.
        for mode, target in change_paths(args, ctx.cwd):
            (access.check_read if mode == "read" else access.check_write)(target)
            if target.is_symlink():
                raise ValueError(f"Expected a regular file path: {target}")
        for change in args["changes"]:
            if ctx.signal.is_set():
                raise ValueError("Cancelled")
            op, raw = change["op"], change["path"]
            path = resolve_write_path(raw, ctx.cwd)
            if op == "edit":
                result = _edit(change, ctx, access=access)
            elif op == "create":
                result = _write(change, ctx, access=access, exclusive=True)
            else:
                dest = resolve_write_path(change["destination"], ctx.cwd) if op == "move" else None
                _relocate_or_delete(path, dest, access)
                result = None
            if result is not None and result.is_error:
                raise ValueError(result.as_text())
            applied = {key: change[key] for key in ("op", "path", "destination") if key in change}
            if op == "edit":
                applied["receipt"] = result.as_text()
            completed.append(applied)
    except (OSError, ValueError) as error:
        if isinstance(error, FileAccessDenied) and not completed:
            raise
        return ToolResult.error(
            f"Applied: {json.dumps(completed, ensure_ascii=False)}. Stopped: {error}",
            details={"applied": completed, "stopped_reason": safe_text(error)},
        )
    summary = [f"Applied all {len(completed)} changes."]
    summary.extend(change["receipt"] for change in completed if "receipt" in change)
    return ToolResult.text("\n".join(summary), details={"applied": completed})


FILE_CHANGES = AgentTool.builtin(
    "file_changes", _changes,
    {"changes": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"anyOf": [
        {
            "type": "object",
            "properties": {"op": {"type": "string", "enum": [op]}, "path": _PATH, **fields},
            "required": ["op", "path", *fields],
            "additionalProperties": False,
        }
        for op, fields in _FIELDS.items()
    ]}}}, required=["changes"], additional_properties=False, execution_scope="file", sequential=True,
)
