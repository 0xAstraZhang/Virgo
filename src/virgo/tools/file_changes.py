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
from ..execution_policy import is_native_windows
from ..file_access import current_file_version, file_version, publish_hard_link, resolve_write_path
from ..i18n import english
from ..paths import file_lock
from .fs import EDIT, _edit, _write

_PATH = {"type": "string", "minLength": 1}
_FIELDS = {
    "edit": {"edits": EDIT.spec().parameters["properties"]["edits"]},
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


class _PartialMoveError(OSError):
    """The move published its destination but did not finish removing the source."""


def _move(path, destination, access):
    access.check_read(path)
    if os.path.lexists(destination):
        raise FileExistsError(f"Move destination already exists: {destination}. Choose an unused destination.")
    copied_version = None
    published = False
    try:
        with ExitStack() as staging:
            try:
                if is_native_windows():
                    os.rename(path, destination)
                    return
                publish_hard_link(path, destination)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                fd, temporary = tempfile.mkstemp(dir=destination.parent)
                staging.callback(os.unlink, temporary)
                with os.fdopen(fd, "wb") as out, access.open_read(path) as (source, _):
                    copied_version = file_version(os.fstat(source.fileno()))
                    shutil.copyfileobj(source, out)
                shutil.copystat(path, temporary)
                if current_file_version(path) != copied_version:
                    raise ValueError(f"Source changed during move: {path}") from None
                publish_hard_link(temporary, destination)
            published = True
        if copied_version is None:
            # Creating the hard link can change ctime. Both names must still refer to one file.
            matches = os.path.samestat(destination.lstat(), path.lstat())
        else:
            matches = current_file_version(path) == copied_version
        if not matches:
            raise ValueError("File changed during move")
        path.unlink()
    except (OSError, ValueError) as error:
        if published:
            raise _PartialMoveError(
                f"Published destination {destination} but did not remove source {path}: {error}. "
                "Inspect both paths and reconcile their contents before continuing."
            ) from error
        raise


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
            _move(path, destination, access)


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
        reason = str(error)
        failure = {"failed_index": _index, "failed_op": change["op"], "failed_path": change["path"]}
        if isinstance(error, _PartialMoveError):
            failure["partial_move"] = {"path": change["path"], "destination": change["destination"],
                                       "destination_published": True, "source_removed": False}
            failure["unexecuted"] = len(args["changes"]) - _index - 1
            if failure["unexecuted"]:
                reason += f" After reconciling the move, resume at index {_index + 1}."
        else:
            failure.update(retry_from_index=len(completed), unexecuted=len(args["changes"]) - len(completed))
        if isinstance(error, InterruptedError):
            failure["cancelled"] = True
        return ToolResult.error(
            f"{json.dumps(failure, ensure_ascii=False)}. Stopped: {reason}. Applied: {json.dumps(completed, ensure_ascii=False)}",
            details={**failure, "applied": completed, "stopped_reason": safe_text(reason)},
        )
    summary = [f"Applied all {len(completed)} changes."]
    summary.extend(change["receipt"] for change in completed if "receipt" in change)
    return ToolResult.text("\n".join(summary), details={"applied": completed})


def _prepare_changes(args):
    changes = args.get("changes")
    if isinstance(changes, str):
        try:
            changes = json.loads(changes)
        except json.JSONDecodeError:
            return args
    if isinstance(changes, dict):
        changes = [changes]
    if not isinstance(changes, list):
        return args
    return {**args, "changes": [EDIT.prepare_arguments(c) if isinstance(c, dict) and c.get("op") == "edit" else c
                                for c in changes]}


FILE_CHANGES = AgentTool.builtin(
    "file_changes", _changes,
    {"changes": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"anyOf": [
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": [op]},
                "path": {**_PATH, "description": english(f"tools.file_changes.path.{op}")},
                **fields,
            },
            "required": ["op", "path", *fields],
            "additionalProperties": False,
        }
        for op, fields in _FIELDS.items()
    ]}}}, required=["changes"], additional_properties=False, execution_scope="file", sequential=True, prepare_arguments=_prepare_changes,
)
