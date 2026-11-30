"""Scheduling and lifecycle for the fullscreen client, independent of Textual."""

from __future__ import annotations

import copy
import itertools
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ...ai.types import UserMessage
from ...harness.session import AgentSession
from ...harness.store import SessionStore
from ..i18n import tr
from ..repl import classify_input
from .activity import RunActivity
from .bridge import FullscreenUI, RunFinished, StagedFullscreenUI, Update
from .conversation import ConversationState

if TYPE_CHECKING:
    from .editor import InputHistory


def saved_workspace(path: Path | str, owner: AgentSession | RunController) -> Path | None:
    """Validate the selected journal before starting another workspace's services."""
    cwd = SessionStore.catalog_item(Path(path))["cwd"]
    if cwd.is_dir():
        return cwd
    owner.ui.warn(tr(owner, "ui.session.missing_workspace", path=cwd))
    return None


class RunController:
    """All methods except worker closures run on the UI thread.

    The controller owns exactly one ``ConversationState``; selecting another
    pane selects another controller and therefore another state.
    ``poll`` returns presentation updates and schedules queued work. A worker
    remains busy until its completion is consumed here, avoiding overlapping
    calls during the gap between a fast worker exiting and the next UI frame.
    """

    def __init__(
        self, session: AgentSession, ui: FullscreenUI, *, history: InputHistory | None = None
    ) -> None:
        self.session = session
        self.ui = ui
        if history is None:
            # Kept as a local import so controller-only callers stay Textual-free.
            from .editor import InputHistory

            history = InputHistory(session.paths.user)
        self.state = ConversationState(activity=RunActivity(session.translator), history=history)
        self.busy = False
        self.closing = False
        self.closed = False
        self._lifecycle_lock = threading.RLock()
        self._switch_candidate: AgentSession | None = None
        self._started = False
        self._interrupted = False
        self._worker: threading.Thread | None = None
        self._helpers: dict[int, threading.Thread] = {}
        self._ids = itertools.count(1)
        self._initial_reset: Update | None = None
        self._shutdown_worker: threading.Thread | None = None
        self._unsubscribe: Callable[[], None] | None = self._subscribe(session)
        ui.bind_signal("main", session.cancel_signal)

    def _subscribe(self, session: AgentSession) -> Callable[[], None]:
        return session.observe_events(
            on_session_start=self._session_reset,
            on_agent_event=self._agent_event,
            on_runtime_created=self._runtime_created,
            on_runtime_closed=self._runtime_closed,
            on_permission_mode_changed=self._state_changed,
        )

    @property
    def browsing(self) -> bool:
        return self.state.browsing

    @browsing.setter
    def browsing(self, browsing: bool) -> None:
        self.state.browsing = browsing

    @property
    def can_switch(self) -> bool:
        return not self.busy and not self.closing and not self._helpers and not self.state.deferred

    def open_session(self, path: Path | str, *, initial: str | None = None) -> bool:
        """Open a saved conversation without retaining another workspace's services."""
        if not self.can_switch:
            return False

        def open_saved() -> None:
            previous = self.session
            target = previous.live_store(path)
            cwd = target.cwd if target is not None else saved_workspace(path, self)
            if cwd is None:
                return
            if cwd.resolve() == previous.cwd:
                if self.closing:
                    return
                previous.open_session(path)
                self.ui.push("session_changed", previous)
            else:
                candidate = AgentSession(
                    cwd, ui=StagedFullscreenUI(self.ui), session=path,
                    **previous.clone_options(cwd),
                )
                with self._lifecycle_lock:
                    closing = self.closing
                    if not closing:
                        self._switch_candidate = candidate
                if closing:
                    candidate.shutdown()
                    return
                try:
                    previous.shutdown()
                    # Child runtimes can finish emitting after their abort signal.
                    # Persist their final messages without painting the next conversation.
                    previous.detach_ui()
                    with self._lifecycle_lock:
                        if self.closing:
                            closing = True
                        else:
                            if self._unsubscribe is not None:
                                self._unsubscribe()
                            self.session = candidate
                            candidate.attach_ui(self.ui)
                            self._unsubscribe = self._subscribe(candidate)
                            self.ui.push("session_changed", candidate)
                            self._session_reset(candidate)
                    if closing:
                        candidate.shutdown()
                        return
                except BaseException:
                    candidate.shutdown()
                    raise
                finally:
                    with self._lifecycle_lock:
                        self._switch_candidate = None
            if initial and not self.closing:
                self.session.prompt(initial)

        self._launch(open_saved)
        return True

    def new_session(self, *, initial: str | None = None) -> bool:
        if not self.can_switch:
            return False

        def start_new() -> None:
            if self.closing:
                return
            self.session.new_session()
            if initial and not self.closing:
                self.session.prompt(initial)

        self._launch(start_new)
        return True

    @property
    def pending(self) -> list[str]:
        unsaved = [
            tr(self, "ui.controller.unprocessed", text=text)
            for text in self.session.unsaved_wakeup_texts()
        ]
        return [
            *[tr(self, "ui.controller.steering", text=text) for text in self.state.steering],
            *[tr(self, "ui.controller.deferred", text=text) for text in self.state.deferred],
            *unsaved,
        ]

    def cancel_pending(self) -> int:
        """Cancel inputs not yet consumed; leave the running task and notifications alone."""
        count = len(self.state.deferred) + self.session.cancel_pending_input()
        self.state.deferred.clear()
        self.state.steering.clear()
        if count:
            self.ui.print(tr(self, "ui.controller.cleared", count=count), "dim")
        return count

    def _session_reset(self, session: AgentSession) -> None:
        self.ui.bind_signal("main", session.cancel_signal)
        self.ui.push("reset", copy.deepcopy(session.store.branch()))

    def _runtime_created(self, runtime) -> None:
        if runtime.session is self.session:
            owner_id = runtime.accounting_store.id if runtime.accounting_store is not None else self.session.store.id
            if runtime.role == "main" or owner_id == self.session.store.id:
                self.ui.bind_signal(runtime.name, runtime.cancel_signal)
            if runtime.role == "subagent":
                self.ui.push(
                    "subagent_started",
                    {
                        "session_id": owner_id,
                        "agent_id": runtime.name,
                        "parent_tool_call_id": getattr(runtime, "parent_tool_call_id", None),
                        "description": getattr(runtime, "description", ""),
                        "job_id": getattr(runtime, "job_id", None),
                    },
                )

    def _runtime_closed(self, runtime) -> None:
        if runtime.session is self.session:
            owner_id = runtime.accounting_store.id if runtime.accounting_store is not None else self.session.store.id
            self.ui.unbind_signal(runtime.name, runtime.cancel_signal)
            if runtime.role == "subagent":
                self.ui.push(
                    "subagent_finished",
                    {
                        "session_id": owner_id,
                        "agent_id": runtime.name,
                        "parent_tool_call_id": getattr(runtime, "parent_tool_call_id", None),
                        "job_id": getattr(runtime, "job_id", None),
                    },
                )

    def _agent_event(self, event, runtime) -> None:
        if runtime.session is not self.session:
            return
        owner_id = runtime.accounting_store.id if runtime.accounting_store is not None else self.session.store.id
        if runtime.role == "main" or owner_id == self.session.store.id:
            self.ui.bind_signal(event.agent, runtime.cancel_signal)
        if event.agent == "main" and event.type == "agent_start" and (self.closing or self._interrupted):
            # Agent.prompt resets its own signal. An interrupt may have arrived
            # after scheduling but before that reset on the worker thread.
            self.session.abort_runtime(runtime)

    def _state_changed(self, runtime, _value) -> None:
        if runtime is self.session.main:
            self.ui.push("state_changed", None)

    def start(self, initial: str | None = None) -> None:
        if self._started or self.closing:
            return
        self._started = True
        self._initial_reset = Update("reset", copy.deepcopy(self.session.store.branch()))
        if initial:
            self.submit(initial)

    def _launch(
        self, fn: Callable[[], object], *, concurrent: bool = False, command: str | None = None
    ) -> None:
        if self.closing:
            return
        ticket = next(self._ids)
        if not concurrent:
            self.busy = True
            self._interrupted = False
            self.session.reset_cancel_signal()
            self.ui.push("run_start", ticket)

        def run() -> None:
            failed = False
            try:
                fn()
            except Exception as error:  # noqa: BLE001 - errors become transcript entries
                failed = True
                self.session.report_error(
                    error,
                    phase="cli.command" if concurrent else "cli.tui_worker",
                    context={"ticket": ticket, **({"command": command} if command else {})},
                )
            finally:
                if concurrent:
                    self.ui.push("helper_done", ticket)
                else:
                    self.ui.push(
                        "done",
                        RunFinished(
                            ticket,
                            interrupted=self._interrupted or self.session.is_aborted(),
                            failed=failed,
                        ),
                    )

        worker = threading.Thread(target=run, daemon=True, name=f"virgo-{'command' if concurrent else 'run'}")
        if concurrent:
            self._helpers[ticket] = worker
        else:
            self._worker = worker
        worker.start()

    def submit(self, text: str) -> None:
        text = text.strip()
        if not text or self.closing:
            return
        action, cmd = classify_input(self.session, text, busy=self.busy)
        if action == "exit":
            self.request_close()
        elif action == "concurrent":
            self._launch(
                lambda: self.session.run_concurrent_command(cmd, text.partition(" ")[2]),
                concurrent=True,
                command=cmd.name,
            )
        elif action == "steer":
            self.state.steering.append(text)
        elif action in {"defer_command", "defer_prompt"}:
            self.state.deferred.append(text)
        else:
            self._launch(lambda: self.session.prompt(text))

    def poll(self) -> list[Update]:
        out = []
        if self._initial_reset is not None:
            out.append(self._initial_reset)
            self._initial_reset = None
        for update in self.ui.drain():
            if update.kind == "done":
                self.busy = False
                out.append(update)
            elif update.kind == "helper_done":
                self._helpers.pop(update.payload, None)
            elif update.kind == "wake":
                pass  # The worker scheduling below checks wakeups after all queued events.
            elif update.kind == "event":
                ev = update.payload
                if ev.type == "message_end" and ev.agent == "main" and isinstance(ev.message, UserMessage):
                    text = ev.message.text()
                    if text in self.state.steering:
                        self.state.steering.remove(text)
                out.append(update)
            elif update.kind == "confirmation":
                if self.ui.is_confirmation_pending(update.payload.id):
                    out.append(update)
            elif update.kind == "input":
                if self.ui.is_input_pending(update.payload.id):
                    out.append(update)
            else:
                if update.kind == "reset":
                    self.state.steering.clear()
                if update.kind == "closed":
                    self.closed = True
                    self.busy = False
                out.append(update)
        if not self.closing and not self.busy:
            if self.state.deferred:
                # Browsing must not strand work that was queued before it opened.
                text = self.state.deferred.popleft()
                self._launch(lambda: self.session.prompt(text))
            elif not self.state.browsing and self.session.has_runnable_wakeups():
                self._launch(self.session.run_pending)
        return out

    def abort(self) -> None:
        if self.closing:
            return
        self._interrupted = True
        self.session.abort()
        self.ui.cancel_confirmations("main")
        self.ui.cancel_inputs()
        self.ui.print(tr(self, "ui.event.interrupted"), "warn")

    def request_close(self) -> None:
        with self._lifecycle_lock:
            if self.closing:
                return
            self.closing = True
            sessions = [self.session]
            if self._switch_candidate is not None:
                sessions.append(self._switch_candidate)
        self.state.deferred.clear()
        self.state.steering.clear()
        self.ui.close()
        self.session.abort()
        threads = [self._worker, *self._helpers.values()]

        def shutdown() -> None:
            try:
                # Services must be stopped before waiting on workers: jobs or
                # MCP requests may be precisely what those workers await.
                for session in sessions:
                    session.shutdown()
                for worker in threads:
                    if worker is not None and worker is not threading.current_thread():
                        worker.join(timeout=5)
                        if worker.is_alive():
                            self.ui.print(tr(self, "ui.controller.worker_stopping"), "warn")
                # A command may finish its final write after shutdown hooks.
                # Recheck only the stores owned by the sessions we closed.
                for session in sessions:
                    session.cleanup_empty_stores()
            except Exception as error:  # noqa: BLE001
                session.report_error(error, phase="session.shutdown")
            finally:
                with self._lifecycle_lock:
                    unsubscribe = self._unsubscribe
                    self._unsubscribe = None
                if unsubscribe is not None:
                    unsubscribe()
                self.ui.push("closed")

        self._shutdown_worker = threading.Thread(target=shutdown, daemon=True, name="virgo-shutdown")
        self._shutdown_worker.start()

    def wait_closed(self, timeout: float = 5.0) -> bool:
        """Bounded cleanup after App.run has restored the terminal, never in a UI handler."""
        worker = self._shutdown_worker
        if worker is None:
            return False
        worker.join(timeout=timeout)
        return not worker.is_alive()
