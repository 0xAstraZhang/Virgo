"""Managed shell command execution with timeout, abort, and bounded output."""

from __future__ import annotations

import os
import shlex
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

from ..agent.types import ToolResult
from ..execution_types import ExecutionFailed, ProcessRequest, cleanup_process
from ..i18n import english
from .output import (
    MAX_BYTES,
    MAX_LINES,
    CommandOutput,
    display_output,
    open_deferred_output,
    open_output,
    read_output,
    save_output_bytes,
    truncate_tail,
)
from .shell_env import shell_environment

DEFAULT_TIMEOUT = 300
MAX_TIMEOUT = 3600
DEFAULT_PREVIEW_KIB = MAX_BYTES // 1024
_STATUS_RESERVE = 256

BASH_PARAMS = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "minLength": 1, "description": english("tools.shell.param_command")},
        "workdir": {"type": "string", "minLength": 1, "description": english("tools.shell.param_workdir")},
        "preview_kib": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_BYTES // 1024,
            "default": DEFAULT_PREVIEW_KIB,
            "description": english("tools.shell.param_preview_kib"),
        },
        "timeout": {
            "type": "number",
            "description": english("tools.shell.param_timeout", default=DEFAULT_TIMEOUT, maximum=MAX_TIMEOUT),
        },
    },
    "required": ["command"],
    "additionalProperties": False,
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


def _finish_foreground(proc, signal, timeout, execution_context):
    status = "ok"
    failure = None
    try:
        try:
            status = wait_for_command(proc, signal, timeout)
        finally:
            try:
                if proc.poll() is None:
                    kill_tree(proc)
                    proc.wait(timeout=5)
            finally:
                cleanup_process(proc)
    except (subprocess.TimeoutExpired, ExecutionFailed) as error:
        failure = str(error)
        status = "execution_failed"
    boundary = getattr(proc, "_virgo_boundary", None) or {
        **execution_context.describe(), "payload_started": True, "side_effects": "possible",
        "cleanup": "process_group_best_effort" if os.name != "nt" else "job_object",
    }
    if failure is not None:
        boundary = {**boundary, "cleanup": "failed", "cleanup_error": failure}
    return status, boundary


def run_command(
    command: str, cwd: Path, timeout: float, signal: threading.Event, *, interpreter, execution_context,
    preview_bytes: int = MAX_BYTES,
) -> tuple[CommandOutput, int | None, str]:
    """Capture stdout/stderr via a pipe; spill to disk only when output exceeds the inline budget."""
    if signal.is_set():
        return CommandOutput(""), None, "aborted"
    prefix = interpreter.tool_name
    deferred = open_deferred_output(cwd, prefix, spill_after=preview_bytes, execution_context=execution_context)
    if deferred is not None:
        with deferred:
            try:
                proc = spawn(
                    command, cwd, stdout=deferred, interpreter=interpreter,
                    execution_context=execution_context, cancellation=signal,
                )
            except BaseException:
                deferred.close()
                if deferred.record is not None:
                    deferred.record.unlink(missing_ok=True)
                raise
            status, boundary = _finish_foreground(proc, signal, timeout, execution_context)
        if deferred.record is not None:
            captured = read_output(deferred.record, max_bytes=preview_bytes, execution_context=execution_context)
            return replace(captured, truncated=True, boundary=boundary), proc.returncode, status
        raw = deferred.data
        text = raw.decode("utf-8", errors="replace")
        shown, cut = truncate_tail(text, max_bytes=preview_bytes, max_lines=MAX_LINES)
        needs_record = (
            status == "execution_failed" or cut
            or len(raw) > preview_bytes
            or len(shown.rstrip().encode("utf-8", errors="replace")) > preview_bytes - _STATUS_RESERVE
        )
        if needs_record:
            record = save_output_bytes(raw, cwd, prefix, execution_context=execution_context)
            return CommandOutput(shown, record, True, len(raw), boundary=boundary, source_tail=raw), proc.returncode, status
        return CommandOutput(shown, None, False, len(raw), boundary=boundary), proc.returncode, status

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
        status, boundary = _finish_foreground(proc, signal, timeout, execution_context)
    captured = read_output(record, max_bytes=preview_bytes, execution_context=execution_context)
    # Normal un-truncated foreground commands must not leak spool files on disk.
    needs_record = (
        status == "execution_failed" or captured.truncated
        or captured.total_bytes > preview_bytes
        or len(captured.text.rstrip().encode("utf-8", errors="replace")) > preview_bytes - _STATUS_RESERVE
    )
    if not needs_record:
        record.unlink(missing_ok=True)
        captured = replace(captured, path=None)
    return replace(captured, truncated=needs_record, boundary=boundary), proc.returncode, status


def _ends_in_head_pipeline(command: str) -> bool:
    # Only recognize a simple final command. Do not infer the status of individual stages.
    line = command.rstrip().rsplit("\n", 1)[-1]
    lexer = shlex.shlex(line, posix=False, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return False
    for index in range(len(words) - 2, -1, -1):
        if words[index] in {"|", "|&", "||", "&&", ";", "&"}:
            return words[index] in {"|", "|&"} and words[index + 1].rsplit("/", 1)[-1] == "head"
    return False


def format_output(
    output: CommandOutput,
    code: int | None,
    status: str,
    cwd: Path,
    timeout: float,
    *,
    prefix="bash",
    command: str = "",
    shell_kind: str | None = None,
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
    if status == "execution_failed":
        return ToolResult.error(f"{text}\n[Process cleanup failed: {output.boundary['cleanup_error']}]", details)
    if status == "timeout":
        return ToolResult.error(english("tools.output.timeout", text=text, timeout=timeout), details)
    if status == "aborted":
        details["cancelled"] = True
        return ToolResult.error(english("tools.output.aborted", text=text), details)
    if code:
        message = english("tools.output.exit", text=text, code=code)
        if code == 141 and os.name == "posix" and shell_kind in {"bash", "zsh"} and _ends_in_head_pipeline(command):
            message += "\n" + english("tools.output.pipe_reader")
        return ToolResult.error(message, details)
    return ToolResult.text(text, details)
