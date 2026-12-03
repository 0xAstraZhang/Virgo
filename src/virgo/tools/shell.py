"""Discover supported interpreters and bind each command tool to one immutable shell."""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..agent.types import AgentTool, ToolResult
from ..execution_types import (
    ExecutionCancelled,
    ExecutionFailed,
    ExecutionUnavailable,
    InvalidWorkingDirectory,
)
from ..file_access import resolve_read_path
from ..i18n import english
from . import bash as _bash
from .output import MAX_LINES
from .shell_diagnostics import SandboxHint, sandbox_failure_details, sandbox_failure_hint
from .shell_env import (
    SHELL_TOOLS,
    SUPPORTED,
    Shell,
    default_shell,
    discover_shells,
    probe_shell,
    shell_environment,
)

__all__ = [
    "SHELL_TOOLS",
    "SUPPORTED",
    "SandboxHint",
    "Shell",
    "ShellTool",
    "default_shell",
    "discover_shells",
    "make_shell_tool",
    "probe_shell",
    "sandbox_failure_details",
    "sandbox_failure_hint",
    "shell_environment",
]


@dataclass
class ShellTool(AgentTool):
    shell: Shell | None = None

    @staticmethod
    def working_directory(args, cwd):
        value = args["workdir"]
        if not isinstance(value, str) or not value:
            raise InvalidWorkingDirectory("expected a nonempty path")
        try:
            return resolve_read_path(value, cwd)
        except (ValueError, OSError, RuntimeError) as error:
            raise InvalidWorkingDirectory(str(error)) from error

    @staticmethod
    def invalid_workdir(error):
        return ToolResult.error(str(error), details={
            "status": "invalid_workdir",
            "boundary": {"reason": "invalid_cwd", "payload_started": False, "side_effects": "none"},
        })


def make_shell_tool(shell: Shell, jobs=None, *, execution=None, on_unavailable=None) -> ShellTool:
    def _cancelled_result(error: Exception) -> ToolResult:
        return ToolResult.error(
            str(error),
            details={
                "status": "aborted",
                "cancelled": True,
                "boundary": {
                    "kind": "aborted",
                    "payload_started": False,
                    "side_effects": "none",
                    "escalation_available": False,
                },
            },
        )

    def _unavailable_result(error: Exception) -> ToolResult:
        reason = getattr(error, "reason", None)
        message = str(error)
        if (
            reason
            in {
                None,
                "backend_unavailable",
                "windows_network_isolation_unavailable",
                "windows_null_device_unavailable",
                "windows_runtime_inaccessible",
                "windows_unsupported_os",
            }
            and "--permission no-limit" not in message
        ):
            message = (
                f"{message}\n"
                "To run without the native sandbox, ask the user to switch with `/permissions no-limit` "
                "or start with `--permission no-limit`."
            )
        return ToolResult.error(
            message,
            details={
                "status": "execution_unavailable",
                "boundary": {
                    "kind": "execution_unavailable",
                    "dimension": getattr(error, "dimension", None),
                    "target": getattr(error, "target", None),
                    "reason": reason,
                    "payload_started": False,
                    "side_effects": "none",
                    "escalation_available": False,
                },
            },
        )

    def _failed_result(error: Exception) -> ToolResult:
        return ToolResult.error(
            str(error),
            details={
                "status": "execution_failed",
                "boundary": {
                    "kind": "execution_failed",
                    "payload_started": "unknown",
                    "side_effects": "possible",
                    "escalation_available": False,
                    **getattr(error, "boundary", {}),
                },
            },
        )

    def execute(args, ctx):
        policy = None
        try:
            if "workdir" in args:
                ctx = replace(ctx, cwd=ShellTool.working_directory(args, ctx.cwd))
            policy = execution(ctx) if execution is not None else None
            if "workdir" in args and (policy is None or policy.provider == "host"):
                InvalidWorkingDirectory.require_directory(ctx.cwd)

            result = execute_with_policy(args, ctx, policy)
        except ExecutionCancelled as error:
            result = _cancelled_result(error)
        except InvalidWorkingDirectory as error:
            result = ShellTool.invalid_workdir(error) if "workdir" in args else _unavailable_result(error)
        except ExecutionUnavailable as error:
            fallback = None
            if on_unavailable is not None and policy is not None and getattr(policy, "provider", None) != "host":
                fallback = on_unavailable(ctx, args, error)
            if fallback is not None:
                policy = fallback
                try:
                    result = execute_with_policy(args, ctx, fallback)
                    facts = (result.details or {}).get("boundary", {})
                    result.details = {
                        **(result.details or {}),
                        "boundary": {**facts, "fallback": "user_approved_no_limit_once"},
                    }
                except ExecutionCancelled as inner:
                    result = _cancelled_result(inner)
                except ExecutionUnavailable as inner:
                    result = _unavailable_result(inner)
                except ExecutionFailed as inner:
                    result = _failed_result(inner)
            else:
                result = _unavailable_result(error)
        except ExecutionFailed as error:
            result = _failed_result(error)
        if policy is not None:
            facts = (result.details or {}).get("boundary", {})
            result.details = {**(result.details or {}), "boundary": {**policy.describe(), **facts}}
        return result

    def execute_with_policy(args, ctx, policy):
        timeout = min(float(args.get("timeout") or _bash.DEFAULT_TIMEOUT), _bash.MAX_TIMEOUT)
        yield_time = args.get("yield_time")
        preview_kib = args.get("preview_kib", _bash.DEFAULT_PREVIEW_KIB)
        if preview_kib != _bash.DEFAULT_PREVIEW_KIB and (args.get("background") or yield_time is not None):
            return ToolResult.error("Custom preview_kib applies to foreground commands only. Omit it with background or yield_time.")
        if yield_time is not None and jobs is None:
            return ToolResult.error("yield_time requires background job support.")
        if yield_time is not None and args.get("background"):
            return ToolResult.error("Choose yield_time or background=true.")
        if args.get("interactive") and not args.get("background") and yield_time is None:
            return ToolResult.error("interactive requires background=true or yield_time.")
        if jobs is not None and (args.get("background") or yield_time is not None):
            job = jobs.start_command(
                args["command"],
                ctx.cwd,
                None if args.get("background") and "timeout" not in args else timeout,
                shell=shell,
                store=ctx.origin.root if ctx.origin is not None else None,
                agent=ctx.agent,
                tool_call_id=ctx.call_id,
                execution_context=policy,
                cancellation=ctx.signal,
                **({"await_receipt": True} if yield_time is not None else {}),
                **({"interactive": True} if args.get("interactive") else {}),
            )
            started = english(
                "tools.shell.job_started", id=job.id, kind=shell.kind, version=shell.version, output_id=str(job.log),
            )
            if yield_time is not None:
                ended, questions = jobs.await_receipt(job, yield_time, ctx)
                if ctx.signal.is_set():
                    jobs.kill(job)
                    return ToolResult.error(f"Cancelled job {job.id}.", details={"job_id": job.id, "cancelled": True})
                return jobs.process_receipt(job, "" if ended == "completed" else started,
                                            wait_ended=ended, questions=questions)
            return ToolResult.text(
                started, details={"job_id": job.id, "output_id": str(job.log), "boundary": dict(job.boundary or {})},
            )
        preview_bytes = int(preview_kib) * 1024
        out, code, status = _bash.run_command(
            args["command"],
            ctx.cwd,
            timeout,
            ctx.signal,
            interpreter=shell,
            preview_bytes=preview_bytes,
            **({"execution_context": policy} if policy is not None else {}),
        )
        result = _bash.format_output(
            out, code, status, ctx.cwd, timeout, command=args["command"], shell_kind=shell.kind,
            preview_bytes=preview_bytes,
        )
        result.details.update(shell=shell.kind, executable=shell.executable, version=shell.version)
        if out.boundary is not None:
            result.details["boundary"] = dict(out.boundary)
        if status == "ok" and code:
            effective_boundary = {**(policy.describe() if policy is not None else {}), **(out.boundary or {})}
            evidence = out.text
            if effective_boundary.get("provider") == "sandbox" and out.truncated and out.path and policy is not None:
                try:
                    prefix, _, _ = policy.outputs.read(out.path, limit=8192)
                except OSError:
                    prefix = b""
                evidence = prefix.decode("utf-8", errors="replace") + "\n" + evidence
            hint = sandbox_failure_details(args["command"], evidence, effective_boundary)
            if hint is not None:
                boundary = dict(result.details.get("boundary") or {})
                boundary["hint"] = hint.to_dict()
                result.details["boundary"] = boundary
        return result

    params = {**_bash.BASH_PARAMS, "properties": {**_bash.BASH_PARAMS["properties"]}}
    params["properties"]["timeout"] = {**params["properties"]["timeout"], "exclusiveMinimum": 0, "maximum": _bash.MAX_TIMEOUT}
    if jobs is not None:
        params["properties"]["yield_time"] = {
            "type": "number",
            "minimum": 0,
            "maximum": 60,
            "description": english("tools.shell.param_yield_time"),
        }
        params["properties"]["interactive"] = {
            "type": "boolean",
            "description": english("tools.shell.param_interactive"),
        }
        params["properties"]["background"] = {
            "type": "boolean",
            "description": english("tools.shell.param_background"),
        }

    error_key = "tools.shell.errors.posix"
    if shell.tool_name == "powershell":
        if shell.native_errors is None:
            error_key = "tools.shell.errors.powershell_unknown"
        else:
            error_key = "tools.shell.errors.powershell" if shell.native_errors else "tools.shell.errors.compatibility"
    elif shell.kind in {"sh", "dash"}:
        error_key = "tools.shell.errors.sh"
    return ShellTool(
        sequential=True,
        execution_scope="process",
        name=shell.tool_name,
        label=shell.syntax,
        description=english(
            "tools.shell.description",
            syntax=shell.syntax,
            errors=english(error_key),
            max_lines=MAX_LINES,
            max_kb=_bash.DEFAULT_PREVIEW_KIB,
            background=english("tools.shell.background") if jobs is not None else "",
        ),
        parameters=params,
        execute=execute,
        shell=shell,
    )
