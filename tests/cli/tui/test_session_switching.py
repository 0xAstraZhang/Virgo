"""Session browsing must preserve workspace boundaries and shutdown ownership."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager

import pytest
from textual.widgets import OptionList

from virgo.ai.providers import faux
from virgo.ai.types import UserMessage
from virgo.cli.tui import controller as controller_module
from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.controller import RunController
from virgo.cli.tui.sessions import SessionPicker
from virgo.harness.settings import Paths
from virgo.harness.store import SessionStore

from tests.support.harness import wait_until
from tests.support.persistence import diagnostic_records
from tests.support.tui import pump, wait_for


def saved_session(cwd):
    cwd.mkdir(exist_ok=True)
    store = SessionStore.new(Paths(cwd).sessions, cwd)
    store.append_message(UserMessage("saved question"))
    return store.path


def test_switch_workspace_reloads_configuration_tools_and_services(ui, make_session, tmp_path, monkeypatch):
    target = tmp_path / "another-project"
    path = saved_session(target)
    (target / "AGENTS.md").write_text("Use the other workspace's instructions.")
    (target / ".virgo").mkdir()
    (target / ".virgo" / "settings.json").write_text(json.dumps({"effort": "high"}))
    previous = make_session("continued", ui=ui, persist=True, extensions=False)
    # The picker has validated this journal. Another writer may append after selection.
    assert SessionStore.list(path.parent.parent)[0]["path"] == path
    writer = SessionStore.load(path)
    clone_options = previous.clone_options

    def append_between_selection_and_resume(cwd):
        writer.append_message(UserMessage("concurrent update"))
        return clone_options(cwd)

    monkeypatch.setattr(previous, "clone_options", append_between_selection_and_resume)
    original_context = previous.main.execution_context
    previous_shutdowns = []
    previous.bus.on("session_shutdown", previous_shutdowns.append)
    controller = RunController(previous, ui)
    controller.start()
    assert controller.open_session(path, initial="continue here")
    updates = pump(controller)
    current = controller.session
    try:
        assert current is not previous and previous_shutdowns == [previous]
        assert current.cwd == target and current.main.cwd == target
        assert current.paths.project == target / ".virgo"
        assert current.effort == "high"
        assert "other workspace's instructions" in current.main.system
        assert current.approval_policy == "ask"
        assert current.main.execution_context is not original_context
        assert [m.text() for m in current.main.messages if isinstance(m, UserMessage)] == [
            "saved question", "concurrent update", "continue here"
        ]
        assert current.main.agent.last_text == "continued"
        changed = next(i for i, event in enumerate(updates) if event.kind == "session_changed")
        assert updates[changed].payload is current
        assert updates[changed + 1].kind == "reset"
        prompt = next(i for i, event in enumerate(updates)
                      if event.kind == "event" and event.payload.type == "agent_start")
        assert changed < prompt
        # Verify behaviorally that the new session's cancel signal cancels approvals on ui.
        answers = []
        worker = threading.Thread(target=lambda: answers.append(ui.confirm("Proceed?")), daemon=True)
        worker.start()
        wait_until(lambda: ui.has_pending_requests)
        current.abort()
        worker.join(timeout=2)
        assert answers == [None]
    finally:
        controller.request_close()
        assert controller.wait_closed()


def test_same_workspace_open_preserves_session_and_resets_history(start_controller, project):
    path = saved_session(project)
    session, controller = start_controller()
    shutdowns = []
    session.bus.on("session_shutdown", shutdowns.append)
    assert controller.open_session(path)
    updates = pump(controller)
    assert controller.session is session
    assert not shutdowns
    assert session.main.messages[0].text() == "saved question"
    assert any(event.kind == "session_changed" and event.payload is session for event in updates)
    assert any(event.kind == "reset" for event in updates)
    # _session_reset must rebind main's cancel signal to the new runtime before any prompt runs.
    answers = []
    worker = threading.Thread(target=lambda: answers.append(controller.ui.confirm("Proceed?")), daemon=True)
    worker.start()
    try:
        wait_until(lambda: controller.ui.has_pending_requests)
        session.abort()
        worker.join(timeout=0.5)
        assert answers == [None]
    finally:
        controller.ui.close()
        worker.join(timeout=1)


@pytest.mark.parametrize("same_workspace", [False, True])
def test_missing_workspace_warns_without_activating_or_sending_initial(ui, make_session, project, tmp_path, same_workspace):
    previous = make_session(ui=ui)
    shutdowns = []
    previous.bus.on("session_shutdown", shutdowns.append)
    target = project if same_workspace else tmp_path / "target"
    path = saved_session(target)
    target.rmdir()
    original = previous.store
    controller = RunController(previous, ui)
    controller.start()
    controller.poll()

    assert controller.open_session(path, initial="must not run")
    updates = pump(controller)
    assert [event.payload for event in updates if event.kind == "warning"] == [
        f"Workspace no longer exists: {target}"
    ]
    assert not any(event.kind in {"session_changed", "reset"} for event in updates)
    assert not any(event.kind == "print" and event.payload[1] == "error" for event in updates)
    assert not any(row["phase"] == "cli.tui_worker" for row in diagnostic_records(previous.diagnostics.path))
    assert controller.session is previous and previous.store is original and not shutdowns
    assert not faux.CALLS["test"] and not previous.main.messages
    assert controller.can_switch and not controller.busy


@pytest.mark.parametrize("failure", ["missing-file", "invalid-settings", "corrupt-history"])
def test_invalid_target_retains_previous_session_and_does_not_send_initial(start_controller, tmp_path, monkeypatch, failure):
    target = tmp_path / "target"
    path = saved_session(target)
    constructed = []
    real_session = controller_module.AgentSession

    def track_session(*args, **kwargs):
        constructed.append((args, kwargs))
        return real_session(*args, **kwargs)

    monkeypatch.setattr(controller_module, "AgentSession", track_session)
    if failure == "missing-file":
        path.unlink()
    elif failure == "corrupt-history":
        # A valid picker row cannot vouch for different bytes at selection time.
        assert SessionStore.list(path.parent.parent)[0]["path"] == path
        writer = SessionStore.load(path)
        writer.append("compaction", mode="summary", summary={})
    else:
        (target / ".virgo").mkdir()
        (target / ".virgo" / "settings.json").write_text("{")
    previous, controller = start_controller()
    shutdowns = []
    previous.bus.on("session_shutdown", shutdowns.append)
    assert controller.open_session(path, initial="must not run")
    updates = pump(controller)
    assert controller.session is previous and not shutdowns
    assert not faux.CALLS["test"]
    assert any(event.kind == "print" and event.payload[1] == "error" for event in updates)
    if failure in ("missing-file", "corrupt-history"):
        assert not constructed


@pytest.mark.parametrize("pause_stage", ["construction", "old-shutdown"])
def test_close_during_workspace_switch_stops_the_candidate(start_controller, tmp_path, monkeypatch, pause_stage):
    path = saved_session(tmp_path / "target")
    previous, controller = start_controller()
    entered, release = threading.Event(), threading.Event()
    created = []
    candidate_shutdowns = []
    real_session = controller_module.AgentSession

    def construct(*args, **kwargs):
        candidate = real_session(*args, **kwargs)
        candidate.bus.on("session_shutdown", candidate_shutdowns.append)
        created.append(candidate)
        if pause_stage == "construction":
            entered.set()
            assert release.wait(3)
        return candidate

    def block_shutdown(_session):
        entered.set()
        assert release.wait(3)

    monkeypatch.setattr(controller_module, "AgentSession", construct)
    if pause_stage == "old-shutdown":
        previous.bus.on("session_shutdown", block_shutdown)
    try:
        assert controller.open_session(path, initial="must not run")
        assert entered.wait(3)
        controller.request_close()
        release.set()
        assert controller.wait_closed()
        assert created and candidate_shutdowns == [created[0]]
        assert controller.session is previous
        assert not faux.CALLS["test"]
        assert not any(event.kind == "session_changed" for event in controller.poll())
    finally:
        release.set()
        for candidate in created:
            candidate.shutdown()


@contextmanager
def held_command(session, name, *, concurrent=False):
    """Pause a real command worker while the caller interacts with its controller."""
    entered, release = threading.Event(), threading.Event()
    session.commands.register(name, lambda *_: (entered.set(), release.wait(3)), concurrent=concurrent)
    controller = RunController(session, session.ui)
    controller.start()
    try:
        controller.submit("/" + name)
        assert entered.wait(3)
        yield controller
    finally:
        release.set()


def test_browsing_pauses_wakeups_but_drains_deferred_commands(ui, make_session):
    session = make_session("notification handled", ui=ui)
    with held_command(session, "hold") as controller:
        controller.browsing = True
        session.notify("pending notification")
        controller.submit("/effort high")
    pump(controller, lambda c: not c.busy and not c.pending)
    assert controller.can_switch and session.wakeups and session.effort == "high"
    assert not faux.CALLS["test"]
    controller.browsing = False
    pump(controller, lambda c: not c.busy and not session.wakeups and not c.pending)
    assert session.effort == "high"
    assert session.main.agent.last_text == "notification handled"


@pytest.mark.parametrize("concurrent", [True, False], ids=["active-helper", "queued-command"])
def test_session_switch_waits_for_command_workers(ui, make_session, project, concurrent):
    path = saved_session(project)
    session = make_session(ui=ui)
    with held_command(session, "waiting" if concurrent else "hold", concurrent=concurrent) as controller:
        if not concurrent:
            controller.submit("/effort high")
        assert not controller.can_switch
        assert not controller.open_session(path)
        assert not controller.new_session()
    pump(controller, lambda c: c.can_switch)
    if concurrent:
        assert controller.new_session()
        pump(controller)
        assert not session.main.messages
        controller.request_close()
        assert controller.wait_closed()
        wait_until(lambda: controller.closing)
        assert not controller.open_session(path)
    else:
        assert session.effort == "high"
        assert controller.open_session(path)
        pump(controller)
        assert session.store.path == path


def test_close_removes_empty_record_written_after_shutdown_hooks(ui, make_session, monkeypatch):
    session = make_session(ui=ui, persist=True)
    session.set_model("faux/before")
    path = session.store.path
    assert path.exists()
    entered, first_cleanup = threading.Event(), threading.Event()
    cleanup = session.cleanup_empty_stores

    def observe_cleanup():
        cleanup()
        first_cleanup.set()

    def late_model_change(_session, _args):
        entered.set()
        assert first_cleanup.wait(3)
        session.set_model("faux/after")
        assert path.exists()

    monkeypatch.setattr(session, "cleanup_empty_stores", observe_cleanup)
    session.commands.register("late-model", late_model_change)
    controller = RunController(session, ui)
    controller.start()
    controller.submit("/late-model")
    assert entered.wait(3)
    controller.request_close()
    assert controller.wait_closed()
    assert not path.exists()


def test_cross_workspace_tail_warning_survives_history_reset(start_controller, tmp_path):
    path = saved_session(tmp_path / "target")
    with path.open("ab") as writer:
        writer.write(b'{"type":"mess')
    previous, controller = start_controller()
    try:
        assert controller.open_session(path)
        updates = pump(controller)
        assert controller.session.store.path == path
        notices = [u for u in updates if "13 bytes" in str(u.payload)]
        notice, = notices
        # A toast survives a history reset. A transcript notice must follow it.
        assert notice.kind == "warning" or updates.index(notice) > max(
            i for i, u in enumerate(updates) if u.kind == "reset"
        )
        answers = []
        worker = threading.Thread(target=lambda: answers.append(controller.ui.confirm("Proceed?")), daemon=True)
        worker.start()
        try:
            wait_until(lambda: controller.ui.has_pending_requests)
            controller.session.abort()
            worker.join(timeout=0.5)
            assert answers == [None]
        finally:
            controller.ui.close()
            worker.join(timeout=1)
    finally:
        controller.request_close()
        assert controller.wait_closed()


async def test_tui_busy_cross_workspace(ui, make_session, tmp_path):
    """Busy TUI blocks session switching; switching workspaces resets trust and keeps extensions unloaded."""
    other = tmp_path / "other"
    other.mkdir()
    saved = make_session(cwd=other, persist=True, trust_project_extensions=False, refresh_models=False)
    saved.prompt("saved conversation in B")
    path = saved.store.path
    saved.shutdown()
    ext = other / ".virgo" / "extensions"
    ext.mkdir(parents=True)
    marker = other / "executed.txt"
    (ext / "probe.py").write_text(f'from pathlib import Path\nPath({str(marker)!r}).write_text("executed")\n')
    session = make_session(
        faux.reply("slow response", delay=20),
        ui=ui,
        persist=True,
        trust_project_extensions=True,
        refresh_models=False,
    )

    app = VirgoApp(session, ui, initial="long request in A")
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_for(pilot, lambda: session.main.agent.running)
        assert not app.can_change_session()
        await pilot.press("ctrl+r")
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        choices = app.screen.query_one(OptionList)
        choices.highlighted = next(
            i for i, option in enumerate(choices.options) if option.id == str(path)
        )
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.session.cwd == other)
        assert not marker.exists()
        assert not app.session.trust_project_extensions
        assert session.main.agent.running
        await pilot.press("ctrl+d")
    assert app.wait_closed()
