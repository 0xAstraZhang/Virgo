"""Session browser entry points and switching through the assembled TUI."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
from textual.widgets import Input, OptionList, Static

from virgo.ai.providers import faux
from virgo.ai.types import UserMessage
from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.bridge import FullscreenUI
from virgo.cli.tui.dialogs import SessionPicker
from virgo.cli.tui.sessions import workspace_name
from virgo.harness.settings import Paths
from virgo.harness.store import SessionStore

from tests.support.persistence import diagnostic_records
from tests.support.tui import has_reply, wait_for


def _highlight(screen, key):
    choices = screen.query_one(OptionList)
    choices.highlighted = choices.get_option_index(str(key))
    return choices


async def test_browser_highlights_active_pane_and_toggles_grouping_safely(ui, make_session, tmp_path, monkeypatch):
    for home in (PureWindowsPath("C:/Users/zhang"), PurePosixPath("/home/zhang")):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "home", lambda home=home: home)
            assert workspace_name(home) == "~"
            assert workspace_name(home / "project") == str(type(home)("~") / "project")
            assert workspace_name(home.with_name("zhang2") / "project") == str(home.with_name("zhang2") / "project")

    session = make_session(ui=ui, persist=True, settings={"tui": {"sessionGrouping": "workspace"}})
    session.store.append_message(UserMessage("active question"))
    active_path = session.store.path
    os.utime(active_path, (100, 100))
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        original_pane, original_store = app._pane, session.store
        other = tmp_path / "other-workspace"
        other.mkdir()
        saved_other = SessionStore.new(Paths(other).sessions, other)
        saved_other.append_message(UserMessage("other saved"))
        unsubscribe = session.bus.on("pending_work", lambda *_: True)
        await app.change_conversation("new")
        unsubscribe()
        ready_other = app.session.store
        ready_other.append_message(UserMessage("other ready"))
        await app.change_conversation(active_path)

        app.editor.load_text("draft stays here")
        await pilot.press("ctrl+r")
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        picker = app.screen
        choices = picker.query_one(OptionList)
        rows = [option for option in choices.options if option.id]
        assert picker.grouped and not picker.query("#session-heading, #session-summary")
        assert picker.query_one("#session-columns").region.y == 1
        assert [(r.id, r.prompt.status) for r in rows] == [
            (str(saved_other.path), "Saved"), (str(ready_other.path), "Ready"), (str(active_path), "Ready"),
        ]
        assert picker.selected_path == active_path and choices.get_option_at_index(choices.highlighted).id == str(active_path)
        marked, = [line for line in (choices.render_line(y).text for y in range(choices.size.height)) if "›" in line]
        assert marked.startswith("› ○ active question ")
        headers = [option for option in choices.options if option.disabled and str(option.prompt)]
        assert len(headers) == 2 and workspace_name(session.cwd) in {str(h.prompt) for h in headers}
        style = choices.get_component_rich_style("option-list--option-disabled")
        assert style.color.triplet == (37, 99, 235) and not style.dim
        footer = picker.query_one("#session-footer", Static)
        assert footer.content_region.height == 2 and "G Ungroup" in str(footer.content)
        await pilot.press("enter")
        assert not app.has_modal and app._pane is original_pane and app.session is session
        assert session.store.path == active_path and app.editor.text == "draft stays here" and app.focused is app.editor

        # Toggle via /sessions, survive settings save failure, remember ungrouped, and start new session.
        app.editor.load_text("/sessions")
        await pilot.press("enter")
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        notices = []
        monkeypatch.setattr(session.settings, "save_user", lambda _patch: (_ for _ in ()).throw(OSError("read-only")))
        monkeypatch.setattr(app, "notify", lambda message, **kwargs: notices.append(message))
        await pilot.press("g")
        assert not app.screen.grouped and "G Group by workspace" in str(app.screen.query_one("#session-footer", Static).content)
        assert not any(option.disabled for option in app.screen.query_one(OptionList).options)
        assert notices and "Cannot save session view" in notices[0]
        await pilot.press("escape")
        assert session.store is original_store and not app.controller.closing and app.editor.text == ""
        await pilot.press("ctrl+r")
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        assert not app.screen.grouped
        await pilot.press("n")
        await wait_for(pilot, lambda: session.store is not original_store and not app.controller.busy)
        assert session.cwd == original_store.cwd and not session.main.messages


async def test_browser_grouping_survives_restart_and_preserves_other_settings(ui, make_session):
    session = make_session(ui=ui, persist=True)
    session.settings.save_user({"effort": "high", "tui": {"sessionGrouping": "workspace", "other": "keep"}})
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("ctrl+r")
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        assert app.screen.grouped
        await pilot.press("g")
        saved = json.loads((session.paths.private / "settings.json").read_text())
        assert saved["tui"] == {"sessionGrouping": "none", "other": "keep"} and saved["effort"] == "high"
        await pilot.press("ctrl+d")
    assert app.controller.wait_closed()

    restarted_ui = FullscreenUI()
    restarted = make_session(ui=restarted_ui)
    reopened = VirgoApp(restarted, restarted_ui, pick_session=True)
    async with reopened.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: isinstance(reopened.screen, SessionPicker))
        assert not reopened.screen.grouped
        await pilot.press("g")
        saved = json.loads((restarted.paths.private / "settings.json").read_text())
        assert saved["tui"] == {"sessionGrouping": "workspace", "other": "keep"}
        await pilot.press("escape")
        await wait_for(pilot, lambda: reopened.controller.closed)
        assert reopened.return_value == 1
    assert reopened.controller.wait_closed()


@pytest.mark.parametrize(("work", "entry"), [
    ("agent", "picker"), ("helper", "picker"), ("queued", "command"), ("new", "picker"),
])
async def test_browser_opens_while_work_runs_and_isolates_conversations(make_session, trash, work, entry):
    entered, release = threading.Event(), threading.Event()

    def wait(*_args):
        entered.set()
        assert release.wait(15)
        return faux.reply("old finished")

    ui = FullscreenUI()
    session = make_session(wait, ui=ui, persist=True)
    session.commands.register("waiting", wait, concurrent=work == "helper")
    app = VirgoApp(session, ui, initial="old question" if work in {"agent", "queued", "new"} else "/waiting")
    async with app.run_test(size=(80, 24)) as pilot:
        try:
            await wait_for(pilot, entered.is_set)
            old_controller, old_path = app.controller, session.store.path
            if work == "agent":
                app.editor.load_text("/sessions")
                await pilot.press("enter")
                await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
                assert not app.controller.can_switch and app.controller.browsing and not release.is_set()
                await pilot.press("g", "escape")
                assert not app.has_modal and not app.controller.browsing and not session.main.agent.signal.is_set()
            if work in {"queued", "new"}:
                app.controller.submit("/new" if work == "new" else "/effort high")
            if entry == "picker":
                app.editor.load_text("old draft")
                await pilot.press("ctrl+r", "n")
            else:
                app.editor.load_text("/new")
                await pilot.press("enter")
            await wait_for(pilot, lambda: app.session is not session and not app.has_modal)
            new_session, new_controller = app.session, app.controller
            new_path = new_session.store.path
            assert new_path != old_path and not session._shutdown_started and not release.is_set()

            faux.script("test", faux.reply("new finished"))
            app.editor.load_text("new question")
            await pilot.press("enter")
            await wait_for(pilot, lambda: has_reply(app, "new finished") and not app.controller.busy)
            assert not has_reply(app, "old finished")

            await pilot.press("ctrl+r")
            picker = app.screen
            choices = _highlight(picker, old_path)
            assert choices.get_option(str(old_path)).prompt.status == "Running"
            await pilot.press("ctrl+x")
            assert not trash and app.screen is picker
            await pilot.press("enter")
            await wait_for(pilot, lambda: app.controller is old_controller)
            assert app.editor.text == ("old draft" if entry == "picker" else "") and not has_reply(app, "new finished")

            await pilot.press("ctrl+r")
            _highlight(app.screen, new_path)
            await pilot.press("enter")
            await wait_for(pilot, lambda: app.controller is new_controller)
            release.set()
            await wait_for(pilot, lambda: old_controller.can_switch)
            if work == "new":
                assert session.store.path != old_path
                old_path = session.store.path
            assert not has_reply(app, "old finished") and has_reply(app, "new finished")
            if work == "queued":
                assert session.effort == "high" and new_session.effort != "high"
            await pilot.press("ctrl+r")
            _highlight(app.screen, old_path)
            await pilot.press("enter")
            await wait_for(pilot, lambda: app.controller is old_controller)
            if work in {"agent", "queued"}:
                await wait_for(pilot, lambda: has_reply(app, "old finished"))
                assert SessionStore.load(old_path).build_context()[0][-1].text() == "old finished"
            assert not has_reply(app, "new finished")
        finally:
            release.set()
    assert old_controller.wait_closed() and new_controller.wait_closed()
    assert session._shutdown_started and new_session._shutdown_started


@pytest.mark.parametrize("kind", ["text", "choice", "preferences"])
async def test_browser_preserves_pending_input_and_focus(ui, make_session, kind):
    session = make_session(ui=ui, persist=True)
    answers = []
    session.commands.register("ask", lambda *_: answers.append(
        ui.select("Pick one", ["first", "second"]) if kind == "choice" else ui.input("Name")
    ))
    app = VirgoApp(session, ui, initial="/model" if kind == "preferences" else "/ask")
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: app.active_input is not None)
        request_id = app.active_input
        if kind == "text":
            app.screen_stack[0].query_one("#auth-value", Input).value = "unfinished answer"
        elif kind == "choice":
            await pilot.press("down")
        focused = app.screen_stack[0].query_one(
            {"text": "#auth-value", "choice": "#completions", "preferences": "#preference-models"}[kind]
        )
        await wait_for(pilot, lambda: app.focused is focused)
        await pilot.press("ctrl+r")
        assert isinstance(app.screen, SessionPicker) and app.screen.current_status == "Waiting"
        await pilot.press("n")
        await wait_for(pilot, lambda: app.session is not session)
        assert app.active_input is None and not answers and ui.is_input_pending(request_id)
        await pilot.press("ctrl+r")
        _highlight(app.screen, session.store.path)
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.session is session)
        assert not app.has_modal and not answers and app.active_input == request_id and ui.is_input_pending(request_id)
        assert app.focused is focused and focused.display
        if kind == "text":
            assert focused.value == "unfinished answer"
        elif kind == "choice":
            assert focused.highlighted == 1
        await pilot.press("escape" if kind == "preferences" else "enter")
        await wait_for(pilot, lambda: app.active_input is None and not app.controller.busy)
        if kind != "preferences":
            assert answers == ["second" if kind == "choice" else "unfinished answer"]


async def test_ctrl_x_deletes_current_session_or_preserves_on_failure(ui, make_session, trash, monkeypatch):
    session = make_session("old answer", "new answer", ui=ui, persist=True)
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        # Unsaved empty current session: deletes silently without calling trash, preserves draft.
        unsaved_store = session.store
        unsaved_path = unsaved_store.path
        app.editor.load_text("draft stays here")
        await pilot.press("ctrl+r", "ctrl+x")
        await wait_for(pilot, lambda: session.store is not unsaved_store)
        picker = app.screen
        assert isinstance(picker, SessionPicker) and picker.sessions == [] and picker.query_one("#session-empty").display
        assert app.controller.browsing and session.store.path != unsaved_path and unsaved_store.path is None and not trash
        await pilot.press("ctrl+x", "escape")
        assert app.editor.text == "draft stays here"

        # Saved session: moves to trash, continues in fresh store, failure preserves selection & bytes.
        app.editor.load_text("old question")
        await pilot.press("enter")
        await wait_for(pilot, lambda: has_reply(app, "old answer") and not app.controller.busy)
        saved_store = session.store
        saved_path = saved_store.path
        contents = saved_path.read_bytes()
        await pilot.press("ctrl+r", "ctrl+x")
        await wait_for(pilot, lambda: session.store is not saved_store)
        assert len(trash) == 1 and (trash[0][1] / "session.jsonl").read_bytes() == contents and not saved_path.exists()
        await pilot.press("escape")
        app.editor.load_text("new question")
        await pilot.press("enter")
        await wait_for(pilot, lambda: has_reply(app, "new answer") and not app.controller.busy)
        assert not saved_path.exists()
        assert SessionStore.load(session.store.path).build_context()[0][0].text() == "new question"

        notices = []
        current_store = session.store
        current_bytes = current_store.path.read_bytes()
        monkeypatch.setattr("send2trash.send2trash", lambda _p: (_ for _ in ()).throw(PermissionError("Trash unavailable")))
        monkeypatch.setattr(app, "notify", lambda message, **kwargs: notices.append(message))
        await pilot.press("ctrl+r", "ctrl+x")
        assert session.store is current_store and app.screen.selected_path == current_store.path
        assert len(app.screen.sessions) == 1 and current_store.path.read_bytes() == current_bytes
        assert notices and "Cannot move session to Trash" in notices[0]
        await pilot.press("escape")
        assert has_reply(app, "new answer")
    assert not saved_path.exists()


@pytest.mark.parametrize("startup", [False, True])
async def test_ctrl_x_deletes_other_workspace_without_switching(ui, make_session, tmp_path, trash, startup):
    other = tmp_path / "other-workspace"
    other.mkdir()
    saved = make_session("other answer", persist=True, cwd=other, first_prompt="other question")
    path = saved.store.path
    saved.shutdown()

    session = make_session(ui=ui, persist=True)
    original = session.store
    app = VirgoApp(session, ui, pick_session=startup)
    async with app.run_test(size=(80, 24)) as pilot:
        if not startup:
            await pilot.press("ctrl+r")
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        picker = app.screen
        _highlight(picker, path)
        await pilot.press("ctrl+x")
        assert app.screen is picker and session.store is original and session.cwd != other
        assert not path.exists() and len(trash) == 1 and all(row["path"] != path for row in picker.sessions)
        assert picker.query_one("#session-empty").display == startup
        await pilot.press("escape")


async def test_workspace_switch_updates_directory_and_rejects_corrupt_while_running(run_app, make_session, tmp_path):
    other = tmp_path / "other-workspace"
    other.mkdir()
    (other / "AGENTS.md").write_text("Other workspace instructions.")
    saved = make_session("other answer", persist=True, cwd=other, first_prompt="other question")
    other_path = saved.store.path
    saved.shutdown()

    corrupt = tmp_path / "corrupt-workspace"
    corrupt.mkdir()
    corrupt_store = SessionStore.new(tmp_path / "home" / "sessions" / "corrupt", corrupt)
    corrupt_store.append_message(UserMessage("saved question"))

    async with run_app("idle reply", faux.reply("old response", delay=10), persist=True) as (app, pilot):
        initial_cwd = app.session.cwd
        app.history.add("earlier question")
        app.editor.load_text("draft")
        await pilot.press("up", "ctrl+r")
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        assert {initial_cwd, other} <= {row["cwd"] for row in app.screen.sessions}
        app.screen.dismiss(other_path)
        await wait_for(pilot, lambda: app.session.cwd == other and has_reply(app, "other answer") and not app.controller.busy)
        assert app.session is app.controller.session and app.session.store.path == other_path
        await wait_for(pilot, lambda: app.editor.text == "")
        assert app.history.draft == "" and app.history.index == len(app.history.entries)
        assert "other-workspace" in str(app.screen_stack[0].query_one("#cwd").content)

        # While running: invalid/corrupt target leaves old session active; valid target loads AGENTS.md.
        faux.script("test", faux.reply("old response", delay=10))
        app.editor.load_text("keep running")
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.session.busy)
        busy_session, busy_controller = app.session, app.controller
        notices = []
        app.notify = lambda message, **_: notices.append(message)
        await pilot.press("ctrl+r")
        corrupt_store.append("message", message={"role": "invalid"})
        _highlight(app.screen, corrupt_store.path)
        await pilot.press("enter")
        await wait_for(pilot, lambda: bool(notices))
        assert app.session is busy_session and app.controller.busy
        assert not busy_session._shutdown_started and not busy_session.main.agent.signal.is_set()

        valid_other = tmp_path / "valid-target"
        valid_other.mkdir()
        (valid_other / "AGENTS.md").write_text("Target workspace instructions.")
        valid_store = SessionStore.new(tmp_path / "home" / "sessions" / "valid", valid_other)
        valid_store.append_message(UserMessage("saved target question"))
        await pilot.press("ctrl+r")
        _highlight(app.screen, valid_store.path)
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.session.cwd == valid_other)
        assert "Target workspace instructions." in app.session.main.system
        assert app.session.main.messages[0].text() == "saved target question"
        assert not busy_session._shutdown_started and not busy_session.main.agent.signal.is_set()
    assert busy_controller.wait_closed()


async def test_browser_missing_workspace_preserves_conversation_and_draft(ui, make_session, tmp_path):
    target = tmp_path / "deleted-workspace"
    target.mkdir()
    saved = SessionStore.new(Paths(target).sessions, target)
    saved.append_message(UserMessage("stale question"))
    session = make_session("original answer", faux.reply("later", delay=30),
                           ui=ui, persist=True, settings={"language": "zh-CN"})
    app = VirgoApp(session, ui, initial="original question")
    async with app.run_test() as pilot:
        await wait_for(pilot, lambda: has_reply(app, "original answer") and app.controller.can_switch)
        pane, store, editor = app._pane, session.store, app.editor
        app.controller.submit("continue running")
        await wait_for(pilot, lambda: session.busy)
        app.history.add("earlier question")
        editor.load_text("unfinished draft")
        await pilot.press("up", "ctrl+r")
        _highlight(app.screen, saved.path)
        transcript_rows = list(app.transcript.children)
        target.rmdir()
        await pilot.press("enter")
        await wait_for(pilot, lambda: bool(app._notifications) and app.controller.busy)

        assert not app.has_modal and app._pane is pane and app.session is session and session.store is store
        assert list(app.transcript.children) == transcript_rows and has_reply(app, "original answer")
        assert editor.text == "earlier question" and app.history.index == len(app.history.entries) - 1
        assert app.focused is editor
        assert [(n.message, n.severity) for n in app._notifications] == [(f"工作目录已不存在：{target}", "warning")]
        assert not any(row["phase"] == "cli.tui_worker" for row in diagnostic_records(session.diagnostics.path))
        assert session.busy and not session.main.agent.signal.is_set()
        await pilot.press("down")
        assert editor.text == "unfinished draft"


def test_session_shutdown_cleanup_invalid_history_and_restart_guard(make_session):
    session = make_session("saved answer", persist=True, first_prompt="saved question")
    previous, runtime = session.store, session.main
    broken = SessionStore.new(session.paths.sessions, session.cwd)
    broken.append("message", message={"role": "invalid", "content": "broken"})
    with pytest.raises(ValueError):
        session.open_session(broken.path)
    assert session.store is previous and session.main is runtime and session.main.store is previous

    session.new_session()
    session.set_model("faux/changed")
    abandoned = session.store.path
    session.new_session()
    session.store.append("custom", kind="goal", data={"target": "finish the task"})
    state = session.store.path
    session.new_session()
    session.set_model("faux/changed")
    current = session.store.path
    untouched = SessionStore.new(session.paths.sessions, session.cwd)
    untouched.append("model_change", model="faux/untouched")

    starts = []
    session.bus.on("session_start", lambda _: starts.append(True))
    session.bus.on("session_shutdown", lambda s: s.store.append("custom", kind="extension", data="saved"))
    session.shutdown()
    assert not abandoned.exists() and current.exists()  # Hook state saved before empty cleanup.
    assert previous.path.exists() and state.exists() and untouched.path.exists()

    before = session.store
    session.open_session(previous.path)
    session.new_session()
    assert session.store is before and not starts


async def test_multiple_live_conversations_isolate_approvals_and_interrupts(ui, make_session):
    session = make_session(ui=ui, persist=True)
    answers = []
    session.commands.register("approve", lambda *_: answers.append(("old", ui.confirm("Old approval"))))
    app = VirgoApp(session, ui, initial="/approve")
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: app.active_confirmation is not None)
        old_controller, old_id = app.controller, app.active_confirmation
        await pilot.press("ctrl+r", "n")
        await wait_for(pilot, lambda: app.session is not session)
        assert ui.is_confirmation_pending(old_id) and app.active_confirmation is None

        # Returning restores the pending approval; switching away keeps it pending.
        await pilot.press("ctrl+r")
        _highlight(app.screen, session.store.path)
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.session is session and app.active_confirmation == old_id)
        await pilot.press("ctrl+r", "n")
        await wait_for(pilot, lambda: app.session is not session)

        second, second_ui = app.session, app.ui
        second.commands.register("approve", lambda *_: answers.append(("second", second_ui.confirm("Second approval"))))
        app.editor.load_text("/approve")
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.active_confirmation is not None)
        assert app.active_confirmation == old_id
        await pilot.press("y")
        await wait_for(pilot, lambda: answers == [("second", "y")])
        assert ui.is_confirmation_pending(old_id)

        app.editor.load_text("run second")
        faux.script("test", faux.reply("second delayed", delay=10))
        await pilot.press("enter")
        await wait_for(pilot, lambda: second.busy)
        await pilot.press("ctrl+r", "n")
        await wait_for(pilot, lambda: app.session is not second)
        third = app.session
        assert third is not session
        faux.push("test", faux.reply("third delayed", delay=10))
        app.editor.load_text("run third")
        await pilot.press("enter")
        await wait_for(pilot, lambda: third.busy)
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.controller.busy)
        assert not second.main.agent.signal.is_set() and second.busy
        assert ui.is_confirmation_pending(old_id) and not session.main.agent.signal.is_set()
        await pilot.press("ctrl+d")
    assert app.wait_closed() and old_controller.wait_closed()
    assert answers == [("second", "y"), ("old", None)]
    assert second._shutdown_started and third._shutdown_started


@pytest.mark.parametrize("work", ["approval", "agent"])
async def test_memory_conversations_remain_selectable_without_creating_files(ui, make_session, tmp_path, trash, work):
    session = make_session(faux.reply("old answer", delay=30), ui=ui)
    answers = []
    session.commands.register("approve", lambda *_: answers.append(ui.confirm("Old approval")))
    app = VirgoApp(session, ui, initial="/approve" if work == "approval" else "old question")
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: app.active_confirmation is not None if work == "approval" else session.busy)
        old_controller = app.controller
        app.editor.load_text("old draft")
        await pilot.press("ctrl+r", "n")
        await wait_for(pilot, lambda: app.session is not session)
        second = app.session
        assert second.store.path is None
        faux.script("test", faux.reply("new answer"))
        app.editor.load_text("new question")
        await pilot.press("enter")
        await wait_for(pilot, lambda: has_reply(app, "new answer") and app.controller.can_switch)
        await pilot.press("ctrl+r")
        picker = app.screen
        assert len(picker.sessions) == 2
        old_key = next(key for key, item in picker._rows.items() if item["id"] == session.store.id)
        choices = _highlight(picker, old_key)
        assert choices.get_option(old_key).prompt.status == ("Waiting" if work == "approval" else "Running")
        await pilot.press("g", "enter")
        await wait_for(pilot, lambda: app.controller is old_controller)
        assert app.editor.text == "old draft" and not has_reply(app, "new answer")
        if work == "approval":
            await pilot.press("y")
            await wait_for(pilot, lambda: answers == ["y"] and app.controller.can_switch)
        else:
            await pilot.press("escape")
            await wait_for(pilot, lambda: app.controller.can_switch)
            assert session.main.agent.signal.is_set()
        assert not second.main.agent.signal.is_set()
        await pilot.press("ctrl+r")
        picker = app.screen
        _highlight(picker, old_key)
        await pilot.press("ctrl+x")
        assert not trash and len(picker.sessions) == 2
        new_key = next(key for key, item in picker._rows.items() if item["id"] == second.store.id)
        _highlight(picker, new_key)
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.session is second and has_reply(app, "new answer"))
    assert app.wait_closed() and not list((tmp_path / "home" / "sessions").glob("**/*.jsonl"))
