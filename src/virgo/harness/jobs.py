"""Supervise background processes and child agents for their originating conversations."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from ..agent.types import AgentEvent, ToolResult
from ..diagnostics import capture_error, error_summary, safe_text
from ..execution import ExecutionCancelled, ExecutionFailed, ExecutionUnavailable
from ..execution_types import InvalidWorkingDirectory
from ..i18n import english
from ..output_store import OutputRecord
from ..tools.bash import finish_process, kill_tree, spawn, wait_for_command
from ..tools.output import open_output, read_output, save_output
from ..tools.shell import Shell, sandbox_failure_details
from .contracts import JobHost
from .origin_context import BranchSource

_NOTIFICATION_PREVIEW_CHARS = 1200
_PENDING_DEADLINE_GRACE = 15.0  # Allow process cleanup and delivery of the completion notification.


@dataclass
class Job:
    id: str
    kind: str
    label: str
    status: str = "running"  # running | completed | failed | killed
    started: float = field(default_factory=time.time)
    ended: float | None = None
    timeout: float | None = None
    deadline: float | None = None
    exit_code: int | None = None
    log: OutputRecord | None = None
    result: str = ""
    signal: threading.Event = field(default_factory=threading.Event)
    proc: object = None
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
    child_activity: tuple[int, str | None, str | None] = (0, None, None)
    last_output_bytes: int | None = None
    inspection_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def observe_child_tool(self, event: AgentEvent) -> None:
        if event.type not in ("tool_execution_start", "tool_execution_end"):
            return
        # Agent dispatch serializes events. Readers see one immutable snapshot per run.
        returned, _, _ = self.child_activity
        outcome = "requested"
        if event.type == "tool_execution_end":
            returned += 1
            outcome = "error" if event.is_error else "success"
        tool = " ".join(event.tool_name[:128].split()) if event.tool_name else None
        self.child_activity = returned, tool, outcome

    def elapsed(self) -> str:
        return f"{(self.ended or time.time()) - self.started:.0f}s"

    def label_summary(self, limit: int = 80) -> str:
        collapsed = " ".join(self.label.split())
        if len(collapsed) <= limit:
            return collapsed
        return collapsed[: limit - 1].rstrip() + "…"


class JobManager:
    def __init__(self, session: JobHost, *, background_enabled: bool, default_shell: Callable[[], Shell | None] | None = None,
                 on_background_changed: Callable[[bool], None] | None = None):
        self.session = session
        self.background_enabled = background_enabled
        self._default_shell = default_shell
        self._on_background_changed = on_background_changed
        self.jobs: dict[str, Job] = {}
        self._finished_ids = deque()
        self._completed = threading.Condition()
        session.register_cleanup("core.jobs", self.shutdown)
        session.bus.on("user_steer", self._wake_waiters, owner="core.jobs")
        session.bus.on("runtime_created", self._track_child, owner="core.jobs")
        session.bus.on("runtime_abort", self._abort_runtime, owner="core.jobs")
        session.bus.on("pending_work", lambda _session: bool(self.unreported()), owner="core.jobs")
        session.bus.on("pending_deadline", lambda _session: self.pending_deadline(), owner="core.jobs")

    def _track_child(self, runtime) -> None:
        job = self.jobs.get(runtime.job_id) if runtime.role == "subagent" else None
        if job is not None and job.kind == "agent" and job.accounting_store is runtime.accounting_store:
            runtime.agent.subscribe(job.observe_child_tool)

    def set_background_enabled(self, enabled: bool) -> None:
        if self.background_enabled == enabled:
            return
        self.background_enabled = enabled
        if self._on_background_changed is not None:
            self._on_background_changed(enabled)
        self.session.bus.emit("background_capability_changed", enabled)

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def _new(self, kind, label, store, agent, tool_call_id, cwd, *, timeout=None):
        runtime = self.session.runtime_for_store(store)
        if runtime is not None and not isinstance(store, BranchSource):
            store = runtime.origin.root
        job = Job(f"job_{uuid.uuid4().hex}", kind, label, accounting_store=store, agent=agent,
                  tool_call_id=tool_call_id, cwd=cwd or store.cwd, timeout=timeout,
                  deadline=time.monotonic() + timeout if timeout is not None else None,
                  execution_context=runtime.execution_context if runtime else None)
        with self._completed:
            self.jobs[job.id] = job
        return job

    def snapshot(self) -> list[Job]:
        with self._completed:
            return list(self.jobs.values())

    def active(self) -> list[Job]:
        return [job for job in self.snapshot() if job.status == "running"]

    def unreported(self) -> list[Job]:
        return [job for job in self.snapshot() if not job.done.is_set()]

    def pending_deadline(self) -> float | None:
        latest = max((job.deadline for job in self.unreported() if job.deadline is not None), default=None)
        return min(latest + _PENDING_DEADLINE_GRACE, sys.float_info.max) if latest is not None else None

    def _report(self, job: Job, error, *, phase: str, kind=None, code=None, context=None) -> dict:
        kind = kind or ("aborted" if job.signal.is_set() else "fatal")
        details = error if isinstance(error, dict) else getattr(error, "_virgo_error_details", None)
        if isinstance(error, ExecutionFailed):
            code, kind = "EXECUTION_FAILED", "fatal"
        elif isinstance(error, ExecutionUnavailable):
            code = "EXECUTION_UNAVAILABLE"
        if not isinstance(details, dict) or not isinstance(details.get("error_id"), str):
            message = (f"Background process did not exit within {error.timeout} seconds."
                       if isinstance(error, subprocess.TimeoutExpired) else None)
            details = capture_error(error.get("message") if isinstance(error, dict) else error,
                                    phase=phase, kind=kind, code=code, secrets=(job.label,), message=message)
        status = ("killed" if kind == "aborted" else "failed") if job.status == "running" else job.status
        metadata = {"job_id": job.id, "job_kind": job.kind, "agent": job.agent, "tool_call_id": job.tool_call_id,
                    "status": status, "exit_code": job.exit_code, "cwd": str(job.cwd),
                    "output_path": str(job.log) if job.log else None,
                    "duration": round((job.ended or time.time()) - job.started, 6), **(context or {})}
        if job.boundary is not None:
            metadata["boundary"] = job.boundary
        details = self.session.report_error(details, phase=phase, store=job.accounting_store,
                                            notify=kind != "aborted", context=metadata)
        if isinstance(error, BaseException):
            with suppress(Exception):
                error._virgo_error_details = details
        error_id = details["error_id"]
        if job.error_details and any(item["error_id"] == error_id for item in (job.error_details, *job.related_errors)):
            return details
        if job.error_details is None:
            job.error_details = details
        else:
            job.related_errors.append(details)
        if details.get("context", {}).get("job_id") != job.id:
            # An already-persisted child failure needs a separate link to this job.
            link = self.session.report_error(
                f"Background job {job.id} failed; see error {error_id}.", phase="background.result", code="BACKGROUND_ERROR_LINK", kind=details.get("kind", kind),
                context={**metadata, "related_error_id": error_id}, store=job.accounting_store, notify=False)
            job.related_errors.append(link)
        return details

    def _cleanup(self, job, fn, *args, phase="background.cleanup", **kwargs) -> bool:
        try:
            fn(*args, **kwargs)
        except Exception as error:
            self._report(job, error, phase=phase)
            return False
        return True

    def _start_failed(self, job: Job, error: BaseException, fh=None) -> None:
        cancelled = isinstance(error, (KeyboardInterrupt, ExecutionCancelled))
        job.status = "killed" if cancelled else "failed"
        job.ended = time.time()
        if isinstance(error, Exception) and not isinstance(error, InvalidWorkingDirectory):
            self._report(job, error, phase="background.start", kind="aborted" if cancelled else "fatal")
        if job.proc is not None:
            self._cleanup(job, finish_process, job.proc)
        if fh is not None:
            self._cleanup(job, fh.close)
            self._cleanup(job, job.log.unlink, missing_ok=True)
        with self._completed:
            self.jobs.pop(job.id, None)
            job.done.set()
            self._completed.notify_all()

    def start_command(self, command: str, cwd: Path, timeout: float | None = None, *, shell=None, store=None,
                      agent="main", tool_call_id=None, execution_context=None, cancellation=None) -> Job:
        shell = shell or (self._default_shell() if self._default_shell is not None else None)
        if shell is None:
            raise ValueError(english("features.jobs.no_shell"))
        with self.session.state_lock:
            owner = store if store is not None else self.session.store
            job = self._new(shell.tool_name, command, owner, agent, tool_call_id, cwd, timeout=timeout)
            execution_context = execution_context or job.execution_context
            job.execution_context = execution_context

        def watch():
            status = "failed"
            timed_out = False
            try:
                timed_out = wait_for_command(job.proc, job.signal, timeout) == "timeout"
                job.exit_code = job.proc.returncode
                if job.signal.is_set():
                    status = "killed"
                elif job.exit_code == 0 and not timed_out:
                    status = "completed"
            except Exception as error:
                job.result = error_summary(self._report(job, error, phase="background.watch"))
                if job.signal.is_set() and not isinstance(error, ExecutionFailed):
                    status = "killed"
            if not self._cleanup(job, finish_process, job.proc):
                status = "failed"
            elif job.boundary.get("provider") == "host":
                job.boundary["cleanup"] = "job_object" if os.name == "nt" else "process_group_best_effort"
            if not self._cleanup(job, fh.close, phase="background.close"):
                status = "failed"
            self._finish(job, status, timeout=timeout if timed_out else None)

        fh = None
        try:
            if execution_context is None:
                raise ValueError("Background execution requires its originating runtime")
            job.boundary = execution_context.describe()
            job.log, fh = open_output(cwd, job.id, execution_context=execution_context)
            job.proc = spawn(command, cwd, stdout=fh, interpreter=shell, execution_context=execution_context,
                             cancellation=cancellation)
            job.boundary = getattr(job.proc, "_virgo_boundary", None) or {
                **job.boundary, "payload_started": True, "side_effects": "possible", "cleanup": "pending",
            }
            threading.Thread(target=watch, daemon=True, name=f"virgo-{job.id}").start()
        except BaseException as error:
            self._start_failed(job, error, fh)
            raise
        return job

    def start_callable(self, label: str, fn: Callable[[threading.Event], ToolResult | str], *, store=None,
                       agent="main", tool_call_id=None, cwd=None, on_created=None) -> Job:
        def run():
            try:
                res = fn(job.signal)
                if isinstance(res, str):
                    res = ToolResult.text(res)
                job.result = res.as_text()
                details = res.details if isinstance(res.details, dict) else {}
                if details.get("status") == "cleanup_failed":
                    status = "failed"
                elif job.signal.is_set() or details.get("status") == "aborted":
                    status = "killed"
                else:
                    status = "failed" if res.is_error else "completed"
                if status == "failed":
                    reason = details.get("error") or safe_text(job.result, secrets=(job.label,))[:1024]
                    self._report(job, reason or "Background job failed.", phase="background.callable",
                                 code="BACKGROUND_RESULT_FAILED")
                for related in details.get("related_errors") or []:
                    if isinstance(related, dict):
                        self._report(job, related, phase="background.callable")
            except Exception as e:  # noqa: BLE001
                details = self._report(job, e, phase="background.callable")
                job.result = error_summary(details)
                status = "killed" if job.signal.is_set() else "failed"
            finally:
                release()
            self._finish(job, status)

        with self.session.state_lock:
            owner = store if store is not None else self.session.store
            release = self.session.reserve_child_work(owner)
        job = None
        try:
            job = self._new("agent", label, owner, agent, tool_call_id, cwd)
            if on_created is not None:
                on_created(job)
            threading.Thread(target=run, daemon=True, name=f"virgo-{job.id}").start()
        except BaseException as error:
            release()
            if job is not None:
                self._start_failed(job, error)
            raise
        return job

    def output(self, job: Job) -> str:
        if job.kind != "agent" and job.log is not None:
            with suppress(FileNotFoundError):
                return read_output(job.log, execution_context=job.execution_context).text
        return job.result

    def kill(self, job: Job) -> None:
        with self._completed:
            if job.status != "running":
                return
            job.signal.set()
        if job.proc is not None:
            try:
                kill_tree(job.proc)
            except Exception as error:
                self._report(job, error, phase="background.cancel")
                raise

    def _finish(self, job, status, *, timeout=None):
        limit = _NOTIFICATION_PREVIEW_CHARS
        child = job.kind == "agent"
        output, total, unit = job.result, len(job.result), "chars"
        truncated = total > limit
        try:
            try:
                if child and truncated:
                    job.log = save_output(output, job.cwd, job.id, execution_context=job.execution_context)
                    output = output[:limit]
                elif not child:
                    captured = read_output(job.log, max_bytes=4 * limit, execution_context=job.execution_context)
                    raw_text = captured.text.strip()
                    output, total, unit = raw_text[-limit:], captured.total_bytes, "bytes"
                    truncated = captured.truncated or len(raw_text) > limit
                    if status == "failed" and job.exit_code and timeout is None:
                        hint = sandbox_failure_details(job.label, captured.text, job.boundary)
                        if hint:
                            job.boundary["hint"] = hint.to_dict()
            except Exception as error:
                if not child and status != "killed":
                    status = "failed"
                self._report(job, error, phase="background.output")
            if timeout is not None:
                self._report(job, f"Background job {job.id} timed out.", phase="background.command",
                             code="BACKGROUND_TIMEOUT", context={"timeout_seconds": timeout})
            elif not child and status == "failed" and job.exit_code:
                self._report(job, f"Background job {job.id} exited with status {job.exit_code}.",
                             phase="background.command", code="BACKGROUND_EXIT_FAILED")
            # Announce a terminal result only after its shared output ID is ready.
            with self._completed:
                job.status, job.ended = status, time.time()
            text = english("features.jobs.notification", id=job.id, kind=english("features.jobs.kind." + job.kind),
                           label=job.label_summary(), status=english("features.jobs.state." + status), elapsed=job.elapsed(),
                           code=english("features.jobs.exit_code", code=job.exit_code) if job.exit_code is not None else "",
                           heading=english("features.jobs.result" if child else "features.jobs.last_output"),
                           output=output or english("tools.output.empty"))
            if job.log and truncated:
                text += english("features.jobs.more", total=total, unit=english("features.jobs.unit." + unit), id=job.id)
                text += f" [Output file: {job.log}]"
            if hint := (job.boundary or {}).get("hint"):
                text += "\n" + hint["message"]
            if job.error_details:
                text += "\n" + error_summary(job.error_details)
            self.session.notify(text, mode="steer", source="jobs", store=job.accounting_store)
        except Exception as error:
            details = capture_error(error, phase="background.notify", secrets=(job.label,),
                                    message=f"could not deliver the notification for {job.id} ({status}): {safe_text(error)}")
            self._report(job, details, phase="background.notify",
                         context={"related_error_id": job.error_details["error_id"] if job.error_details else None})
        finally:
            with self._completed:
                self._finished_ids.append(job.id)
                if len(self._finished_ids) > 256:
                    self.jobs.pop(self._finished_ids.popleft(), None)
                job.done.set()
                self._completed.notify_all()

    def _wake_waiters(self, _text, _session):
        with self._completed:
            self._completed.notify_all()

    def wait(self, selected, *, signal, pending_input, timeout=0) -> str:
        if timeout <= 0:
            return "snapshot"
        deadline = time.monotonic() + timeout
        with self._completed:
            while True:
                if signal.is_set():
                    return "cancelled"
                if any(job.done.is_set() for job in selected):
                    return "completed"
                if pending_input():
                    return "user_input"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "timeout"
                # A caller's cancellation event may be set without a bus wake.
                self._completed.wait(min(remaining, 0.2))

    def shutdown(self) -> None:
        """Stop every owned job and bound the wait for its notification."""
        pending = self.unreported()
        failure = None
        for job in pending:
            try:
                self.kill(job)
            except Exception as error:
                failure = failure or error
        deadline = time.monotonic() + 5
        for job in pending:
            job.done.wait(max(0, deadline - time.monotonic()))
        if failure is not None:
            raise failure

    def _abort_runtime(self, runtime) -> None:
        for job in self.active():
            if (job.kind == "agent" and job.accounting_store.id == runtime.origin.root.id
                    and (runtime.role == "main" or job.agent == runtime.name)):
                self.kill(job)
