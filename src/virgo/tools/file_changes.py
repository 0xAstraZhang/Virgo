"""Ordered multi-file changes through the calling task's file boundary."""
from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import tempfile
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


def _file_version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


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
            copied_version = None
            try:
                os.link(path, destination)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                fd, temporary = tempfile.mkstemp(dir=destination.parent)
                try:
                    with os.fdopen(fd, "wb") as out, access.open_read(path) as (source, _):
                        copied_version = _file_version(os.fstat(source.fileno()))
                        shutil.copyfileobj(source, out)
                    shutil.copystat(path, temporary)
                    if _file_version(path.lstat()) != copied_version:
                        raise ValueError(f"Source changed during move: {path}")
                    os.link(temporary, destination)
                finally:
                    os.unlink(temporary)
            try:
                if copied_version is not None and _file_version(path.lstat()) != copied_version:
                    raise ValueError(f"Destination {destination} created. Changed source {path} was retained.")
                path.unlink()
            except OSError as error:
                raise OSError(f"Destination {destination} created; source {path} could not be removed: {error}") from error


def _changes(args, ctx, *, access=None):
    access = access or HostContext(ctx.cwd)
    completed = []
    try:
        # Check every declared target before the first write, including move sources and destinations.
        for _index, change in enumerate(args["changes"]):
            for mode, target in change_paths({"changes": [change]}, ctx.cwd):
                (access.check_read if mode == "read" else access.check_write)(target)
                if target.is_symlink():
                    raise ValueError(f"Expected a regular file path: {target}")
        for _index, change in enumerate(args["changes"]):
            if ctx.signal.is_set():
                raise InterruptedError("Cancelled")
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
            if result is not None:
                applied["receipt"] = result.as_text()
            elif op == "move":
                applied["receipt"] = f"Moved {raw} to {change['destination']}."
            else:
                applied["receipt"] = f"Deleted {raw}."
            completed.append(applied)
    except (OSError, ValueError) as error:
        if isinstance(error, FileAccessDenied) and not completed:
            raise
        failure = {"failed_index": _index, "failed_op": change["op"], "failed_path": change["path"],
                   "retry_from_index": len(completed), "unexecuted": len(args["changes"]) - len(completed),
                   **({"cancelled": True} if isinstance(error, InterruptedError) else {})}
        return ToolResult.error(
            f"{json.dumps(failure, ensure_ascii=False)}. Stopped: {error}. Applied: {json.dumps(completed, ensure_ascii=False)}",
            details={**failure, "applied": completed, "stopped_reason": safe_text(error)},
        )
    summary = [f"Applied all {len(completed)} changes."]
    summary.extend(change["receipt"] for change in completed if "receipt" in change)
    return ToolResult.text("\n".join(summary), details={"applied": completed})


def _prepare_changes(args):
    changes = args.get("changes")
    if not isinstance(changes, list):
        return args
    return {**args, "changes": [EDIT.prepare_arguments(c) if isinstance(c, dict) and c.get("op") == "edit" else c
                                for c in changes]}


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
    ]}}}, required=["changes"], additional_properties=False, execution_scope="file", sequential=True, prepare_arguments=_prepare_changes,
)
