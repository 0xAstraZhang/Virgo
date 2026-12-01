"""Managed shell command execution with timeout, abort, and bounded output."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

from ..agent.types import ToolResult
from ..execution_types import ProcessRequest, cleanup_process
from ..i18n import english
from .output import MAX_BYTES, CommandOutput, display_output, open_output, read_output
from .shell_env import shell_environment

DEFAULT_TIMEOUT = 300
MAX_TIMEOUT = 3600
DEFAULT_PREVIEW_KIB = MAX_BYTES // 1024
_STATUS_RESERVE = 256

BASH_PARAMS = {
    "type": "object",
    "properties": {
        "command": {"type": "string"},
        "workdir": {"type": "string", "minLength": 1,
                    "description": "Directory for this command only. Relative paths start at the task working directory."},
        "preview_kib": {
            "type": "integer", "minimum": 1, "maximum": MAX_BYTES // 1024, "default": DEFAULT_PREVIEW_KIB,
            "description": "Foreground output preview size in KiB. Longer output is available through read_output.",
        },
        "timeout": {
            "type": "number",
            "description": f"Command time limit in seconds (foreground default {DEFAULT_TIMEOUT}, maximum {MAX_TIMEOUT}).",
        },
    },
    "required": ["command"],
}


def spawn(command: str, cwd: Path, stdout=subprocess.PIPE, *, interpreter, execution_context, cancellation=None,
          stdin=subprocess.DEVNULL):
    if interpreter is None or execution_context is None:
        raise ValueError("Managed execution requires both an explicit interpreter and execution_context")
    env = shell_environment()
    argv = interpreter.argv(command)
    request = ProcessRequest(tuple(argv), cwd, env, stdout=stdout, stdin=stdin)
    return execution_context.run_process(request, cancellation)


def kill_tree(proc) -> None:
    terminate_tree = getattr(proc, "kill_tree", None)
    if terminate_tree is not None:
        terminate_tree()
        return
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def wait_for_command(proc, signal: threading.Event, timeout: float | None) -> str:
    deadline = None if timeout is None else time.monotonic() + timeout
    status = "ok"
    while proc.poll() is None:
        remaining = 0.05 if deadline is None else deadline - time.monotonic()
        cancelled = signal.is_set()
        if cancelled or remaining <= 0:
            status = "aborted" if cancelled else "timeout"
            kill_tree(proc)
            break
        try:
            proc.wait(timeout=min(remaining, 0.05))
        except subprocess.TimeoutExpired:
            continue
        return "ok"
    proc.wait(timeout=5)
    return status


def run_command(
    command: str, cwd: Path, timeout: float, signal: threading.Event, *, interpreter, execution_context,
    preview_bytes: int = MAX_BYTES,
) -> tuple[CommandOutput, int | None, str]:
    """Spool stdout/stderr directly to disk, returning only a bounded tail and metadata."""
    if signal.is_set():
        return CommandOutput(""), None, "aborted"
    prefix = interpreter.tool_name
    record, output_file = open_output(cwd, prefix, execution_context=execution_context)
    with output_file:
        try:
            proc = spawn(
                command, cwd, stdout=output_file, interpreter=interpreter,
                execution_context=execution_context, cancellation=signal,
            )
        except BaseException:
            output_file.close()
            record.unlink(missing_ok=True)
            raise
        try:
            status = wait_for_command(proc, signal, timeout)
        finally:
            try:
                if proc.poll() is None:
                    kill_tree(proc)
                    proc.wait(timeout=5)
            finally:
                cleanup_process(proc)
    boundary = getattr(proc, "_virgo_boundary", None)
    if boundary is None:
        boundary = {
            **execution_context.describe(),
            "payload_started": True,
            "side_effects": "possible",
            "cleanup": "process_group_best_effort" if os.name != "nt" else "job_object",
        }
    captured = read_output(record, execution_context=execution_context)
    # Normal un-truncated foreground commands must not leak spool files on disk.
    needs_record = (captured.truncated or captured.total_bytes > preview_bytes or
                    len(captured.text.rstrip().encode("utf-8", errors="replace")) > preview_bytes - _STATUS_RESERVE)
    if not needs_record:
        record.unlink(missing_ok=True)
        captured = replace(captured, path=None)
    return replace(captured, truncated=needs_record, boundary=boundary), proc.returncode, status


def format_output(
    output: CommandOutput,
    code: int | None,
    status: str,
    cwd: Path,
    timeout: float,
    *,
    prefix="bash",
    preview_bytes: int = MAX_BYTES,
) -> ToolResult:
    text = display_output(output, max_bytes=preview_bytes, reserved_bytes=_STATUS_RESERVE)
    details = {
        "exit_code": code,
        "status": status,
        "truncated": output.truncated,
        "output_bytes": output.total_bytes,
        "output_id": str(output.path) if output.path else None,
    }
    if status == "timeout":
        return ToolResult.error(english("tools.output.timeout", text=text, timeout=timeout), details)
    if status == "aborted":
        details["cancelled"] = True
        return ToolResult.error(english("tools.output.aborted", text=text), details)
    if code:
        return ToolResult.error(english("tools.output.exit", text=text, code=code), details)
    return ToolResult.text(text, details)
