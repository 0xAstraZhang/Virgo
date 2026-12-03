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
_STATUS_RESERVE = 256

BASH_PARAMS = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "minLength": 1, "description": english("tools.shell.param_command")},
        "workdir": {"type": "string", "minLength": 1, "description": english("tools.shell.param_workdir")},
        "timeout": {
            "type": "number",
            "exclusiveMinimum": 0,
            "maximum": MAX_TIMEOUT,
            "description": english("tools.shell.param_timeout", default=DEFAULT_TIMEOUT, maximum=MAX_TIMEOUT),
        },
    },
    "required": ["command"],
    "additionalProperties": False,
}


def spawn(command: str, cwd: Path, stdout=subprocess.PIPE, *, interpreter, execution_context, cancellation=None):
    if interpreter is None or execution_context is None:
        raise ValueError("Managed execution requires both an explicit interpreter and execution_context")
    env = shell_environment()
    argv = interpreter.argv(command)
    request = ProcessRequest(tuple(argv), cwd, env, stdout=stdout)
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


def finish_process(proc):
    """Reap the process and always release its native execution boundary."""
    try:
        if proc.poll() is None:
            kill_tree(proc)
            proc.wait(timeout=5)
    finally:
        cleanup_process(proc)


def _finish_foreground(proc, signal, timeout, execution_context):
    status = "ok"
    failure = None
    try:
        try:
            status = wait_for_command(proc, signal, timeout)
        finally:
            finish_process(proc)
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
) -> tuple[CommandOutput, int | None, str]:
    """Capture stdout/stderr via a pipe; spill to disk only when output exceeds the inline budget."""
    if signal.is_set():
        return CommandOutput(""), None, "aborted"
    prefix = interpreter.tool_name
    deferred = open_deferred_output(cwd, prefix, execution_context=execution_context)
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
            captured = read_output(deferred.record, execution_context=execution_context)
            return replace(captured, truncated=True, boundary=boundary), proc.returncode, status
        raw = deferred.data
        text = raw.decode("utf-8", errors="replace")
        shown, cut = truncate_tail(text)
        truncated = (
            cut
            or len(raw) > MAX_BYTES
            or len(shown.rstrip().encode("utf-8", errors="replace")) > MAX_BYTES - _STATUS_RESERVE
        )
        record = None
        if truncated or status == "execution_failed":
            record = save_output_bytes(raw, cwd, prefix, execution_context=execution_context)
        return CommandOutput(shown, record, truncated, len(raw), boundary=boundary, source_tail=raw), proc.returncode, status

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
    captured = read_output(record, execution_context=execution_context)
    # Normal un-truncated foreground commands must not leak spool files on disk.
    truncated = (
        captured.truncated
        or captured.total_bytes > MAX_BYTES
        or len(captured.text.rstrip().encode("utf-8", errors="replace")) > MAX_BYTES - _STATUS_RESERVE
    )
    if not truncated and status != "execution_failed":
        record.unlink(missing_ok=True)
        captured = replace(captured, path=None)
    return replace(captured, truncated=truncated, boundary=boundary), proc.returncode, status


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
    timeout: float,
    *,
    command: str = "",
    shell_kind: str | None = None,
) -> ToolResult:
    text = display_output(output, reserved_bytes=_STATUS_RESERVE)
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
