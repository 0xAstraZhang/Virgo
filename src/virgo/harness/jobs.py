"""Supervise shell jobs and delegated agent runs.

Foreground child calls wait for a completion or an actionable event. Background
callers receive a job ID immediately. A waiter can claim a completion directly;
otherwise the job notifies the originating conversation.

Core owns the lifecycle, owner accounting, notifications, cancellation,
cleanup and output budget. Optional extensions wrap this manager with their
model-facing tools and commands; they never own the supervision itself.
"""

from __future__ import annotations

import codecs
import contextlib
import json
import os
import subprocess
import threading
import time
import uuid
from bisect import bisect_left
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..agent.types import AgentEvent, ToolResult
from ..ai.types import TextContent
from ..diagnostics import capture_error, error_summary, safe_text
from ..execution import ExecutionCancelled, ExecutionFailed, ExecutionUnavailable, cleanup_process
from ..execution_types import InvalidWorkingDirectory
from ..i18n import english
from ..output_store import OutputPipe
from ..tools.bash import kill_tree, spawn, wait_for_command
from ..tools.output import open_output, read_output, save_output
from ..tools.output_text import MAX_LINES, exceeds_budget
from ..tools.shell import Shell, sandbox_failure_details
from .contracts import JobHost

_NOTIFICATION_PREVIEW_CHARS = 1200
JOB_OUTPUT_PREVIEW_BYTES = 8 * 1024
_INPUT_QUIET_SECONDS = 0.1


@dataclass(frozen=True)
class ChildActivity:
    returned: int = 0
    tool: str | None = None
    event: str | None = None


@dataclass
class Job:
    id: str
    kind: str
    label: str
    status: str = "running"  # running | completed | failed | killed
    started: float = field(default_factory=time.time)
    ended: float | None = None
    exit_code: int | None = None
    log: Path | None = None
    result: str = ""
    signal: threading.Event = field(default_factory=threading.Event)
    proc: object = None
    input_fd: int | None = None
    interactive_output: OutputPipe | None = field(default=None, repr=False)
    input_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    awaiting_receipt: bool = False
    receipt_ready: bool = False
    agent_waiters: int = 0
    question_waiters: int = 0
    required_for_completion: bool = False
    reported: bool = False  # Completion was handed to a waiter or asynchronous delivery finished.
    done: threading.Event = field(default_factory=threading.Event)
    accounting_store: object = field(default=None, repr=False)
    agent: str = "main"
    tool_call_id: str | None = None
    cwd: Path | None = None
    error_details: dict | None = None
    boundary: dict | None = None
    execution_context: object = field(default=None, repr=False)
    related_errors: list[dict] = field(default_factory=list)
    child_agent_id: str | None = None
    child_activity: ChildActivity = ChildActivity()
    last_output_bytes: int | None = None
    receipt_offset: int = 0
    inspection_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def observe_child_tool(self, event: AgentEvent) -> None:
        if event.type not in ("tool_execution_start", "tool_execution_end"):
            return
        # Agent dispatch serializes events. Readers see one immutable snapshot per run.
        returned = self.child_activity.returned
        outcome = "requested"
        if event.type == "tool_execution_end":
            returned += 1
            outcome = "error" if event.is_error else "success"
        tool = " ".join(event.tool_name[:128].split()) if event.tool_name else None
        self.child_activity = ChildActivity(returned, tool, outcome)

    def elapsed(self) -> str:
        return f"{(self.ended or time.time()) - self.started:.0f}s"


class JobManager:
    """Core-owned supervision for background shell commands and agent children."""

    def __init__(
        self,
        session: JobHost,
        *,
        background_enabled: bool,
        default_shell: Callable[[], Shell | None] | None = None,
        on_background_changed: Callable[[bool], None] | None = None,
    ):
        self.session = session
        # The background extension enables the tool interface. Core supervises started jobs.
        self.background_enabled = background_enabled
        self._default_shell = default_shell
        self._on_background_changed = on_background_changed
        self.jobs: dict[str, Job] = {}
        self._finished_ids = deque()
        self._lock = threading.Lock()
        self._completed = threading.Condition(self._lock)
        # Core supervision outlives capability extensions: it is registered first,
        # so its cleanup runs after those extensions released their own resources.
        session.register_cleanup("core.jobs", self.shutdown)
        session.bus.on("user_steer", self._wake_waiters, owner="core.jobs")
        session.bus.on("runtime_created", self._track_child, owner="core.jobs")
        session.bus.on("runtime_abort", self._abort_runtime, owner="core.jobs")
        session.bus.on("pending_work", lambda _session: bool(self.unreported()), owner="core.jobs")

    def _track_child(self, runtime) -> None:
        if runtime.role == "subagent" and runtime.job_id is not None:
            job = self.get(runtime.job_id)
            if job is not None and job.kind == "agent" and job.accounting_store is runtime.accounting_store:
                runtime.agent.subscribe(job.observe_child_tool)

    def set_background_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self.background_enabled == enabled:
            return
        self.background_enabled = enabled
        if self._on_background_changed is not None:
            self._on_background_changed(enabled)
        self.session.bus.emit("background_capability_changed", enabled)

    def current_store(self):
        with self.session.state_lock:
            return self.session.store

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def _new(self, kind: str, label: str, *, store=None, agent="main", tool_call_id=None, cwd=None) -> Job:
        # Capture the owner before a worker can start or the user can switch
        # conversations. Background failures must not move to the selected chat.
        if store is None:
            store = self.current_store()
        # Preserve the submitting branch as well as its conversation. Trusted
        # callers may pass a Store; model dispatch already passes BranchSource.
        from .origin_context import BranchSource

        runtime = self.session.runtime_for_store(store)
        if not isinstance(store, BranchSource):
            if runtime is not None:
                store = runtime.origin.root
        with self._lock:
            job = Job(
                f"job_{uuid.uuid4().hex}",
                kind,
                label,
                accounting_store=store,
                agent=agent,
                tool_call_id=tool_call_id,
                cwd=cwd or store.cwd,
                execution_context=runtime.execution_context if runtime is not None else None,
            )
            self.jobs[job.id] = job
            return job

    def snapshot(self) -> list[Job]:
        with self._lock:
            return list(self.jobs.values())

    def active(self) -> list[Job]:
        with self._lock:
            return [j for j in self.jobs.values() if j.status == "running"]

    def unreported(self) -> list[Job]:
        """Running jobs, and finished ones whose notification is still being delivered."""
        with self._lock:
            return [j for j in self.jobs.values() if not j.reported]

    def _report(self, job: Job, error, *, phase: str, kind=None, code=None, context=None) -> dict:
        kind = kind or ("aborted" if job.signal.is_set() else "fatal")
        try:
            details = error if isinstance(error, dict) else getattr(error, "_virgo_error_details", None)
        except Exception:
            details = None
        if not isinstance(details, dict) or not isinstance(details.get("error_id"), str):
            details = capture_error(
                error.get("message", "Background operation failed.") if isinstance(error, dict) else error,
                phase=phase,
                kind=kind,
                code=code,
                secrets=(job.label,),
                message=f"Background process did not exit within {error.timeout} seconds."
                if isinstance(error, subprocess.TimeoutExpired)
                else None,
            )
        metadata = {
            "job_id": job.id,
            "job_kind": job.kind,
            "agent": job.agent,
            "tool_call_id": job.tool_call_id,
            "status": ("killed" if kind == "aborted" else "failed")
            if job.status == "running"
            else job.status,
            "exit_code": job.exit_code,
            "cwd": str(job.cwd),
            "output_id": str(job.log) if job.log else None,
            "duration": round((job.ended or time.time()) - job.started, 6),
            **({"boundary": job.boundary} if job.boundary is not None else {}),
            **(context or {}),
        }
        details = self.session.report_error(
            details,
            phase=phase,
            store=job.accounting_store,
            notify=kind != "aborted",
            context=metadata,
        )
        if isinstance(error, BaseException):
            try:
                error._virgo_error_details = details
            except Exception:
                pass  # Custom exception types may forbid attaching optional metadata.
        if job.error_details is None:
            job.error_details = details
        elif details["error_id"] != job.error_details["error_id"] and all(
            item["error_id"] != details["error_id"] for item in job.related_errors
        ):
            job.related_errors.append(details)
        if details.get("context", {}).get("job_id") != job.id and not any(
            item.get("code") == "BACKGROUND_ERROR_LINK"
            and item.get("context", {}).get("related_error_id") == details["error_id"]
            for item in job.related_errors
        ):
            # A child runtime may already have persisted this error ID. Keep
            # that cause intact and record the job association independently.
            link = capture_error(
                f"Background job {job.id} failed; see error {details['error_id']}.",
                phase="background.result",
                code="BACKGROUND_ERROR_LINK",
                kind=details.get("kind", kind),
                context={**metadata, "related_error_id": details["error_id"]},
            )
            job.related_errors.append(
                self.session.report_error(
                    link,
                    phase="background.result",
                    store=job.accounting_store,
                    notify=False,
                )
            )
        return details

    def _stop_process(self, job: Job) -> bool:
        if job.proc is None:
            return True
        try:
            try:
                if job.proc.poll() is None:
                    kill_tree(job.proc)
                    job.proc.wait(timeout=5)
            finally:
                cleanup_process(job.proc)
        except Exception as error:
            self._report(job, error, phase="background.cleanup",
                         kind="fatal" if isinstance(error, ExecutionFailed) else None,
                         code="EXECUTION_FAILED" if isinstance(error, ExecutionFailed) else None)
            return False
        return True

    def _start_failed(self, job: Job, error: BaseException, fh) -> None:
        cancelled = isinstance(error, (KeyboardInterrupt, ExecutionCancelled))
        job.status = "killed" if cancelled else "failed"
        job.ended = time.time()
        if isinstance(error, Exception) and not isinstance(error, InvalidWorkingDirectory):
            self._report(job, error, phase="background.start", kind="aborted" if cancelled else "fatal",
                         code="EXECUTION_UNAVAILABLE" if isinstance(error, ExecutionUnavailable) else (
                             "EXECUTION_FAILED" if isinstance(error, ExecutionFailed) else None))
        self._stop_process(job)
        if fh is not None:
            try:
                fh.close()
            except Exception as cleanup_error:
                self._report(job, cleanup_error, phase="background.cleanup")
            try:
                job.log.unlink(missing_ok=True)
            except Exception as cleanup_error:
                self._report(job, cleanup_error, phase="background.cleanup")
        with self._lock:
            self.jobs.pop(job.id, None)
        job.reported = True
        self._signal_done(job)

    def start_command(
        self,
        command: str,
        cwd: Path,
        timeout: float | None = None,
        *,
        shell=None,
        store=None,
        agent="main",
        tool_call_id=None,
        execution_context=None,
        cancellation=None,
        interactive=False,
        await_receipt=False,
    ) -> Job:
        shell = shell or (self._default_shell() if self._default_shell is not None else None)
        if shell is None:
            raise ValueError(english("features.jobs.no_shell"))
        with self.session.state_lock:
            owner = store if store is not None else self.current_store()
            runtime = self.session.runtime_for_store(owner)
            if execution_context is None:
                if runtime is None:
                    raise ValueError("Background execution requires its originating runtime")
                execution_context = runtime.execution_context
            store = owner
        job = self._new(
            shell.tool_name, command, store=store, agent=agent, tool_call_id=tool_call_id, cwd=cwd
        )
        job.execution_context = execution_context
        job.awaiting_receipt = await_receipt
        fh = None
        try:
            job.boundary = execution_context.describe() if execution_context is not None else None
            job.log, fh = open_output(cwd, job.id, **({"execution_context": execution_context} if execution_context else {}))
            with contextlib.ExitStack() as pipes:
                options = {}
                if interactive:
                    job.interactive_output = fh
                    reader, writer = os.pipe()
                    pipes.callback(os.close, reader)
                    job.input_fd = writer
                    if os.name == "nt":
                        # os.set_blocking supports Windows pipes starting in Python 3.12.
                        import ctypes
                        import msvcrt
                        from ctypes import wintypes

                        mode = wintypes.DWORD(1)  # PIPE_NOWAIT
                        if not ctypes.windll.kernel32.SetNamedPipeHandleState(
                            wintypes.HANDLE(msvcrt.get_osfhandle(writer)), ctypes.byref(mode), None, None
                        ):
                            raise OSError("Could not enable nonblocking process input")
                    else:
                        os.set_blocking(writer, False)
                    options["stdin"] = reader
                proc = spawn(command, cwd, stdout=fh, interpreter=shell, execution_context=execution_context,
                             cancellation=cancellation, **options)
        except BaseException as error:
            # A job that never started must not count as pending work forever.
            self._close_input(job)
            self._start_failed(job, error, fh)
            raise
        job.proc = proc
        job.boundary = getattr(proc, "_virgo_boundary", None) or (
            {**execution_context.describe(), "payload_started": True, "side_effects": "possible", "cleanup": "pending"}
            if execution_context is not None else None)

        def watch():
            status = "failed"
            timed_out = False
            watch_failed = False
            try:
                timed_out = wait_for_command(proc, job.signal, timeout or None) == "timeout"
                job.exit_code = proc.returncode
                status = (
                    "killed"
                    if job.signal.is_set()
                    else ("completed" if proc.returncode == 0 and not timed_out else "failed")
                )
            except Exception as error:
                watch_failed = True
                status = "killed" if job.signal.is_set() and not isinstance(error, ExecutionFailed) else "failed"
                details = self._report(job, error, phase="background.watch",
                                       kind="fatal" if isinstance(error, ExecutionFailed) else None,
                                       code="EXECUTION_FAILED" if isinstance(error, ExecutionFailed) else None)
                job.result = error_summary(details)
            finally:
                # A cancellation request is not proof of process termination.
                # Failed native teardown must remain a failed job.
                self._close_input(job)
                if not self._stop_process(job):
                    status = "failed"
                close_error = None
                try:
                    fh.close()
                except Exception as error:
                    close_error = error
                    if status != "killed":
                        status = "failed"
                if job.boundary is not None and job.boundary.get("provider") == "host":
                    job.boundary["cleanup"] = "process_group_best_effort" if os.name != "nt" else "job_object"
                if not watch_failed and status == "failed" and not job.signal.is_set():
                    if not timed_out and job.exit_code and isinstance(job.boundary, dict) and job.log is not None:
                        try:
                            sample = read_output(job.log, max_bytes=4800, execution_context=job.execution_context).text
                        except Exception:
                            sample = ""
                        hint = sandbox_failure_details(job.label, sample, job.boundary)
                        if hint is not None:
                            job.boundary["hint"] = hint.to_dict()
                    if timed_out or job.exit_code:
                        self._report(
                            job,
                            f"Background job {job.id} timed out."
                            if timed_out
                            else f"Background job {job.id} exited with status {job.exit_code}.",
                            phase="background.command",
                            code="BACKGROUND_TIMEOUT" if timed_out else "BACKGROUND_EXIT_FAILED",
                            context={"timeout_seconds": timeout} if timed_out else None,
                        )
                if close_error is not None:
                    self._report(job, close_error, phase="background.close")
                self._finish(job, status)

        try:
            threading.Thread(target=watch, daemon=True, name=f"virgo-{job.id}").start()
        except BaseException as error:
            self._close_input(job)
            self._start_failed(job, error, fh)
            raise
        return job

    @staticmethod
    def _close_input(job):
        with job.input_lock:
            if job.input_fd is not None:
                os.close(job.input_fd)
                job.input_fd = None

    def start_callable(
        self,
        label: str,
        fn: Callable[[threading.Event], ToolResult | str],
        *,
        store=None,
        agent="main",
        tool_call_id=None,
        cwd=None,
        on_created: Callable[[Job], None] | None = None,
        batch: dict | None = None,
    ) -> Job:
        owner = store if store is not None else self.current_store()
        release = self.session.reserve_child_work(owner)
        try:
            job = self._new("agent", label, store=owner, agent=agent, tool_call_id=tool_call_id, cwd=cwd)
        except BaseException:
            release()
            raise

        def run():
            try:
                res = fn(job.signal)
                text = res if isinstance(res, str) else res.as_text()
                failed = not isinstance(res, str) and res.is_error
                job.result = text
                status = "killed" if job.signal.is_set() else ("failed" if failed else "completed")
                details = res.details if isinstance(res, ToolResult) and isinstance(res.details, dict) else {}
                if details.get("status") == "aborted":
                    status = "killed"
                elif details.get("status") == "cleanup_failed":
                    status = "failed"
                if status == "failed":
                    original_error = details.get("error")
                    # An extension may return an error result without structured
                    # diagnostics. Preserve its bounded, redacted explanation instead
                    # of replacing it with a generic "job failed" message.
                    reason = original_error or safe_text(text, secrets=(job.label,))[:1024]
                    self._report(
                        job,
                        reason or f"Background job {job.id} reported a failed result.",
                        phase="background.callable",
                        code="BACKGROUND_RESULT_FAILED" if not original_error else None,
                    )
                for related in details.get("related_errors") or []:
                    if isinstance(related, dict):
                        self._report(job, related, phase="background.callable")
            except Exception as e:  # noqa: BLE001
                details = self._report(job, e, phase="background.callable")
                job.result = error_summary(details)
                status = "killed" if job.signal.is_set() else "failed"
            finally:
                # Callable/child execution has ended. Release outside the jobs
                # lock and before _finish publishes job.done to waiting callers.
                release()
            self._finish(job, status)

        try:
            if on_created is not None:
                on_created(job)
            if batch is not None:
                with self._completed:
                    self._batch_children(batch).add(job.id)
            threading.Thread(target=run, daemon=True, name=f"virgo-{job.id}").start()
        except BaseException as error:
            release()
            self._start_failed(job, error, None)
            raise
        return job

    def output(self, job: Job) -> str:
        if job.kind == "agent":
            return job.result
        if job.log is not None:
            try:
                return read_output(job.log, execution_context=job.execution_context).text
            except FileNotFoundError:
                return ""
        return job.result

    def kill(self, job: Job) -> None:
        with self._lock:
            if job.status != "running":
                return
            job.signal.set()
        if job.proc is not None:
            try:
                kill_tree(job.proc)
            except Exception as error:
                self._report(job, error, phase="background.cancel",
                             kind="fatal" if isinstance(error, ExecutionFailed) else None,
                             code="EXECUTION_FAILED" if isinstance(error, ExecutionFailed) else None)
                raise

    def _finish(self, job: Job, status: str) -> None:
        try:
            # Publish a terminal agent snapshot only after the shared answer ID is ready.
            spill_error = None
            if job.kind == "agent" and len(job.result) > _NOTIFICATION_PREVIEW_CHARS and job.execution_context is not None:
                try:
                    job.log = save_output(job.result, job.cwd, job.id, execution_context=job.execution_context)
                except Exception as error:
                    spill_error = error
            with self._lock:
                job.ended = time.time()
                job.status = status
            if spill_error is not None:
                self._report(job, spill_error, phase="background.output")
            try:
                if job.log is not None and job.kind != "agent":
                    captured = read_output(job.log, max_bytes=4800, execution_context=job.execution_context)
                    out, total = captured.text.strip(), captured.total_bytes
                    unit = "bytes"
                else:
                    out = job.result.strip()
                    total, unit = len(out), "chars"
            except Exception as error:
                if job.status != "killed":
                    job.status = "failed"
                details = self._report(job, error, phase="background.output")
                out = job.result or error_summary(details)
                total, unit = len(out), "chars"
            truncated = total > _NOTIFICATION_PREVIEW_CHARS
            if job.kind == "agent":
                truncated = truncated and job.log is not None
                output = out[:_NOTIFICATION_PREVIEW_CHARS] if truncated else out
            else:
                output = out[-_NOTIFICATION_PREVIEW_CHARS:]
            code = (
                english("features.jobs.exit_code", code=job.exit_code)
                if job.exit_code is not None
                else ""
            )
            text = english(
                "features.jobs.notification",
                id=job.id,
                kind=english("features.jobs.kind." + job.kind),
                label=job.label[:80],
                status=english("features.jobs.state." + job.status),
                code=code,
                elapsed=job.elapsed(),
                heading=english(
                    "features.jobs.result" if job.kind == "agent" else "features.jobs.last_output"
                ),
                output=output or english("tools.output.empty"),
            )
            if truncated:
                text += english(
                    "features.jobs.more",
                    total=total,
                    unit=english("features.jobs.unit." + unit),
                    id=job.id,
                )
                if job.log is not None:
                    text += f" [read_output output_id={job.log}]"
            hint = job.boundary.get("hint") if isinstance(job.boundary, dict) else None
            if isinstance(hint, dict) and isinstance(hint.get("message"), str) and hint["message"]:
                text += "\n" + hint["message"]
            if job.error_details is not None:
                text += "\n" + error_summary(job.error_details)
            with self._completed:
                if job.awaiting_receipt or job.agent_waiters:
                    job.receipt_ready = True
                    self._completed.notify_all()
                    return
            self.session.notify(text, mode="steer", source="jobs", store=job.accounting_store)
        except Exception as e:  # noqa: BLE001
            # Leaving the job unreported would hold print mode until its idle timeout;
            # surface the lost notification instead so the user still learns the outcome.
            details = capture_error(
                e,
                phase="background.notify",
                message=(f"could not deliver the notification for {job.id} ({job.status}): {safe_text(e)}"),
                context={"related_error_id": job.error_details["error_id"] if job.error_details else None},
                secrets=(job.label,),
            )
            self._report(job, details, phase="background.notify")
        finally:
            # Idle detection waits for this flag, not the status: the notification
            # must be queued (or its failure reported) before print mode can finish.
            job.reported = True
            self._signal_done(job)

    def _signal_done(self, job: Job) -> None:
        with self._completed:
            if not job.done.is_set() and job.id in self.jobs:
                self._finished_ids.append(job.id)
                if len(self._finished_ids) > 256:
                    self.jobs.pop(self._finished_ids.popleft(), None)
            job.done.set()
            self._completed.notify_all()

    def await_receipt(self, job: Job, seconds: float, ctx):
        runtime = ctx.origin.runtime if ctx.origin else None
        messages = self.session.services.get("agent_messages")
        return self.wait_for_jobs(
            [job], all_jobs=True, signal=ctx.signal, batch=ctx.batch, timeout=seconds, foreground=True,
            pending_input=runtime.agent.has_pending_user_input if runtime else lambda: False,
            questions=lambda _ids: messages.questions(ctx.origin.root, announced_only=True)
            if messages and runtime else [],
        )

    @staticmethod
    def process_receipt(job: Job, message: str, *, wait_ended: str | None = None, questions=()) -> ToolResult:
        """Consume one forward page. Independent tail inspections never move this cursor."""
        record = job.log
        question = json.dumps({"questions": questions}, ensure_ascii=False) if questions else ""
        suffix = "\n" + question if question else ""

        def receipt(text, details, *, is_error):
            result = ToolResult.text(text, details, is_error=is_error)
            if question:
                result.content.append(TextContent(question))
                details["questions"] = questions
            return result

        with job.inspection_lock:
            status = job.status
            try:
                data, total, start = job.execution_context.outputs.read(
                    record, offset=job.receipt_offset, limit=JOB_OUTPUT_PREVIEW_BYTES,
                )
            except OSError as error:
                details = {"job_id": job.id, "output_id": str(record), "boundary": dict(job.boundary or {})}
                if wait_ended:
                    details["wait_ended"] = wait_ended
                    message += f" [wait_ended={wait_ended}]"
                return receipt(f"{message} Job {job.id} output could not be read: {error}".lstrip(), details, is_error=True)
            def decode_prefix(width):
                final = status != "running" and start + width == total
                return codecs.utf_8_decode(data[:width], "replace", final)

            body, consumed = decode_prefix(len(data))
            end = start + consumed
            facts = {
                "job_id": job.id, "status": status, "output_id": str(record),
                "output_bytes": total, "output_start": start, "output_end": end, "truncated": end < total,
            }
            if job.exit_code is not None:
                facts["exit_code"] = job.exit_code
            if wait_ended:
                facts["wait_ended"] = wait_ended
            details = {"exit_code": job.exit_code, "boundary": dict(job.boundary or {})}
            notes = []
            hint = details["boundary"].get("hint")
            if isinstance(hint, dict) and hint.get("message"):
                notes.append(hint["message"])
            if job.error_details:
                notes.append(error_summary(job.error_details))
                details.update(error=job.error_details, related_errors=job.related_errors)

            def heading():
                fields = " ".join(
                    f"{k}={str(v).lower() if isinstance(v, bool) else v}" for k, v in facts.items()
                )
                lines = [message, f"[{fields}]"] if message else [f"[{fields}]"]
                if facts["truncated"]:
                    lines.append(f"Inspect saved lines with read_output(output_id={str(record)!r}).")
                return "\n".join([*lines, *notes])

            head = heading()
            if data and exceeds_budget(head + "\n" + body + suffix, JOB_OUTPUT_PREVIEW_BYTES):
                # A cut adds a continuation notice. Reserve it using the longest possible end offset.
                facts["truncated"] = True
                overhead = heading() + "\n" + suffix
                width = max(0, JOB_OUTPUT_PREVIEW_BYTES - len(overhead.encode(errors="replace")))
                height = max(0, MAX_LINES - len(overhead.splitlines()))

                def too_large(length):
                    return exceeds_budget(decode_prefix(length)[0], width, height)

                # Keep the longest visible source prefix, even when invalid bytes expand on display.
                stop = bisect_left(range(consumed + 1), True, key=too_large)
                body, consumed = decode_prefix(max(0, stop - 1))
                facts["output_end"] = start + consumed
                head = heading()
            job.receipt_offset = facts["output_end"]
        return receipt(head + ("\n" + body if body else ""), {**details, **facts}, is_error=status in {"failed", "killed"})

    def _wake_waiters(self, _text, _session):
        self.wake_agent_waiters()

    def wake_agent_waiters(self):
        with self._completed:
            self._completed.notify_all()

    def notify_child_question(self, job_id: str, publish: Callable[[], None]) -> bool:
        """Publish to a synchronous waiter, or let the caller notify the originating parent."""
        with self._completed:
            job = self.jobs.get(job_id)
            if job is None or not (job.awaiting_receipt or job.question_waiters):
                return True
            publish()
            self._completed.notify_all()
            return False

    @staticmethod
    def _batch_children(batch: dict | None) -> set[str]:
        # Sibling tools in this response can observe questions even after a launch or wait returns.
        return batch.setdefault("core.jobs.children", set()) if batch is not None else set()

    def wait_for_jobs(self, selected: list[Job], *, all_jobs: bool, signal: threading.Event,
                      pending_input: Callable[[], bool], questions: Callable[[set[str]], list],
                      batch: dict | None, foreground: bool = False, timeout: float | None = None, claim: bool = False,
                      observed_output_bytes: int | None = None) -> tuple[str, list]:
        """Join child runs, or observe jobs for a bounded time while retaining their asynchronous notifications."""
        if timeout == 0 and not claim and not foreground:
            return ("cancelled" if signal.is_set() else "snapshot"), []
        deadline = None if timeout is None else time.monotonic() + timeout
        quiet_deadline = None
        children = [job for job in selected if job.kind == "agent"]
        with self._completed:
            cohort = self._batch_children(batch)
            cohort.update(job.id for job in children)
            for job in children:
                job.question_waiters += 1
                if claim:
                    job.agent_waiters += 1
            ready = all if all_jobs else any
            try:
                while True:
                    # The watcher has already handed this answer to its foreground caller.
                    # Deliver that reservation even if a sibling or the user interrupted.
                    if foreground and selected[0].receipt_ready:
                        return "completed", []
                    if signal.is_set():
                        return "cancelled", []
                    if pending := questions(cohort):
                        # Any open question in this parent batch must release its other
                        # foreground calls too, even when those children are still busy.
                        return "needs_reply", pending
                    if ready(job.done.is_set() or (claim and job.receipt_ready) for job in selected):
                        return "completed", []
                    if pending_input():
                        return "user_input", []
                    interval = 0.2  # A direct ToolContext can be cancelled without a bus wake.
                    now = time.monotonic()
                    if deadline is not None:
                        remaining = deadline - now
                        if remaining <= 0:
                            return "timeout", []
                        interval = min(interval, remaining)
                    if observed_output_bytes is not None:
                        job = selected[0]
                        captured = job.interactive_output.captured_bytes
                        if captured != observed_output_bytes:
                            observed_output_bytes = captured
                            quiet_deadline = now + _INPUT_QUIET_SECONDS
                        elif quiet_deadline is not None and now >= quiet_deadline:
                            if job.exit_code is None and not job.signal.is_set() and job.status == "running":
                                return "output_quiet", []
                        interval = min(interval, _INPUT_QUIET_SECONDS)
                    self._completed.wait(interval)
            finally:
                for job in children:
                    job.question_waiters -= 1
                    if claim:
                        job.agent_waiters -= 1
                if foreground:
                    selected[0].awaiting_receipt = False

    def shutdown(self) -> None:
        """Stop every owned job and bound the wait for its notification."""
        pending = list(self.unreported())
        failure = None
        for job in pending:
            if job.status == "running":
                try:
                    self.kill(job)
                except Exception as error:
                    failure = failure or error  # Try every owned job before reporting cleanup failure.
        deadline = time.monotonic() + 5
        for job in pending:
            job.done.wait(max(0, deadline - time.monotonic()))
        if failure is not None:
            raise failure

    def _abort_runtime(self, runtime) -> None:
        owner = runtime.origin.root
        with self._lock:
            owned = [job for job in self.jobs.values()
                     if job.kind == "agent" and job.status == "running"
                     and job.accounting_store.id == owner.id
                     and (runtime.role == "main" or job.agent == runtime.name)]
        for job in owned:
            self.kill(job)

