"""Exercise the assembled fullscreen frontend against the real offline harness."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
from rich.cells import cell_len
from textual import events
from textual.widgets import OptionList, Static

from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage, TextContent, UserMessage
from virgo.cli.tui.app import VirgoApp, display_cwd, shortcut_hints
from virgo.cli.tui.dialogs import ApprovalPicker, SessionPicker
from virgo.cli.tui.transcript import AssistantView, ToolView
from virgo.harness.resource_rules import ResourceRules
from virgo.i18n.locales.en.ui import MESSAGES as EN_UI
from virgo.i18n.locales.zh_CN.ui import MESSAGES as ZH_UI

from tests.support.tui import commit_message, has_reply, stream_update, wait_for


async def test_initial_prompt_paste_multiline_history_and_wrapped_up(run_app):
    async with run_app("初始回答", "收到多行输入", initial="初始问题") as (app, pilot):
        session = app.session
        await wait_for(pilot, lambda: has_reply(app, "初始回答") and not app.controller.busy)
        assert app.transcript.display and len(app.transcript.query(".user-message")) == 1
        app.post_message(events.Paste("你好，世界\n第二行"))
        await wait_for(pilot, lambda: app.editor.text == "你好，世界\n第二行")
        await pilot.press("shift+enter", "Z")
        assert app.editor.text == "你好，世界\n第二行\nZ"
        await pilot.press("enter")
        await wait_for(pilot, lambda: has_reply(app, "收到多行输入") and not app.controller.busy)
        assert app.editor.text == "" and len(app.transcript.query(".user-message")) == 2
        assert [m.text() for m in session.main.messages if isinstance(m, UserMessage)] == [
            "初始问题", "你好，世界\n第二行\nZ",
        ]
        history = [json.loads(line) for line in app.history.path.read_text(encoding="utf-8").splitlines()]
        assert history[-1] == "你好，世界\n第二行\nZ"
        await pilot.press("up")
        assert app.editor.text == history[-1]
        app.editor.clear()

        draft = "连续的中文输入" * 30
        app.post_message(events.Paste(draft))
        await wait_for(pilot, lambda: app.editor.text == draft)
        assert app.editor.document.line_count == 1 and app.editor.wrapped_document.height > 1
        before = app.editor.cursor_location
        await pilot.press("up")
        assert app.editor.text == draft and app.editor.cursor_location[1] < before[1]


async def test_slash_completion_and_local_command_execution(run_app):
    async with run_app() as (app, pilot):
        await pilot.press("/", "m", "o", "d", "e", "l")
        await wait_for(pilot, lambda: app.completion_names == ["/model"])
        await pilot.press("tab")
        assert app.editor.text == "/model " and not app.query_one("#completions").display
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.query_one("#preferences").display)
        await pilot.press("escape")
        await wait_for(pilot, lambda: app.active_input is None and not app.controller.busy)

        await pilot.press("/", "e")
        await wait_for(pilot, lambda: bool(app.completion_names))
        await pilot.press("escape")
        assert not app.query_one("#completions").display and app.editor.text == "/e"
        assert not app.controller.closing

        app.editor.clear()
        app.post_message(events.Paste("/help"))
        await wait_for(pilot, lambda: app.completion_names == ["/help"])
        await pilot.press("enter")
        await wait_for(pilot, lambda: bool(app.transcript.query(".notice")))
        assert app.editor.text == "" and not app.session.main.messages and not faux.CALLS["test"]

        app.post_message(events.Paste("/exit"))
        await wait_for(pilot, lambda: app.completion_names == ["/exit"])
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.controller.closed)
        assert app.return_value == 0


async def test_skill_menu_submits_only_the_selected_name_and_keeps_task(run_app, project):
    for name in ("Data", "Data Tools"):
        skill = project / ".agents" / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\n---\nInstructions for [{name}].", encoding="utf-8")
    async with run_app("done", "done") as (app, pilot):
        for index, name in ((0, "Data"), (1, "Data Tools")):
            app.editor.load_text("/skills Tools audit")
            await pilot.press("enter")
            await wait_for(pilot, lambda: app.input_request is not None)
            choices = app.query_one("#completions", OptionList)
            assert choices.display and choices.has_focus and not app.query_one("#auth-value").display
            assert [row.prompt.plain.strip("› ○") for row in choices.options] == ["Data", "Data Tools"]
            if index:
                await pilot.press("down")
            await pilot.press("enter")
            await wait_for(pilot, lambda: app.input_request is None and not app.controller.busy)
            assert len(faux.CALLS["test"]) == index + 1
            prompt = next(m.text() for m in reversed(app.session.main.messages) if isinstance(m, UserMessage))
            assert f"Instructions for [{name}]." in prompt and prompt.endswith("Tools audit")


async def test_multiline_and_backslash_continuations(run_app):
    async with run_app("received", "first", "second") as (app, pilot):
        editor, session = app.editor, app.session
        await pilot.press("a", "alt+enter", "b", "backslash", "enter")
        assert editor.text == "a\nb\n" and editor.cursor_location == (2, 0)
        await pilot.press("c", "backslash", "backslash", "backslash", "enter")
        assert editor.text == "a\nb\nc\\\\\n" and editor.cursor_location == (3, 0)
        assert not app.history.entries and not session.main.messages
        await pilot.press("d", "backslash", "backslash", "enter")
        await wait_for(pilot, lambda: has_reply(app, "received"))
        expected = "a\nb\nc\\\\\nd\\\\"
        assert app.history.entries == [expected]
        assert [m.text() for m in session.main.messages if isinstance(m, UserMessage)] == [expected]

        editor.load_text("a\\\nlater")
        editor.move_cursor((0, 2))
        await pilot.press("enter")
        assert editor.text == "a\n\nlater" and editor.cursor_location == (1, 0)
        editor.load_text("a\\b")
        editor.move_cursor((0, 2))
        await pilot.press("enter")
        await wait_for(pilot, lambda: has_reply(app, "first"))
        editor.load_text("a\\")
        editor.move_cursor((0, 1))
        await pilot.press("shift+right", "enter")
        await wait_for(pilot, lambda: has_reply(app, "second"))
        assert app.history.entries == [expected, "a\\b", "a\\"]


async def test_empty_editor_placeholder_preserves_cursor_text_and_history(run_app):
    async with run_app(settings={"language": "en"}) as (app, pilot):
        editor = app.editor
        for language, placeholder in (
            ("en", "Ask anything · / commands · @ paths"),
            ("zh-CN", "输入消息 · / 命令 · @ 路径"),
        ):
            app.session.set_language(language, persist=False)
            await pilot.pause()
            line = editor.render_line(0)
            assert line.text.rstrip() == "›  " + placeholder
            assert all(segment.style is not None for segment in line)
            assert any(seg.style and seg.style.color.name == "bright_black" for seg in line if seg.text == placeholder)
        await pilot.press("enter")
        app.set_focus(None)
        await pilot.pause()
        assert editor.render_line(0).text.rstrip() == "› 输入消息 · / 命令 · @ 路径"
        await pilot.resize_terminal(16, 24)
        line = editor.render_line(0)
        assert line.cell_length == editor.content_size.width
        assert line.text.startswith("› ") and "输入消息 · / 命令 · @ 路径".startswith(line.text[2:].rstrip())
        assert editor.text == "" and not app.history.entries and not app.history.path.exists()
        assert not app.session.main.messages


async def test_permissions_summary_details_and_child_reservation(ui, broker_session):
    session = broker_session(ui=ui, preset="workspace-edit")
    app = VirgoApp(session, ui)
    async with app.run_test(size=(120, 24)) as pilot:
        visible = lambda: "\n".join(strip.text for strip in app.screen._compositor.render_strips())  # noqa: E731
        app.editor.load_text("/permissions")
        await pilot.press("enter")
        await wait_for(pilot, lambda: "Permissions: Workspace-Edit" in visible())
        viewport = visible()
        for row in ("Permissions: Workspace-Edit · approval: ask", "Read roots:", "Write roots:",
                    "Protected paths and exceptions: /permissions show", "Web: on · Shell network: on"):
            assert row in viewport
        summary = str(app.transcript.query(".notice").last().content)
        assert f"Read roots: {session.cwd}" in summary and f"Write roots: {session.cwd}" in summary
        assert '"native_process"' not in summary and '"provider"' not in summary

        app.editor.load_text("/permissions show")
        await pilot.press("enter")
        await wait_for(pilot, lambda: '"native_process"' in str(app.transcript.query(".notice").last().content))
        label, raw = str(app.transcript.query(".notice").last().content).split("\n", 1)
        detail = json.loads(raw)
        assert label == "Workspace-Edit (Sandbox)" and detail["provider"] == "sandbox" and "native_process" in detail["effective"]

        release = session.reserve_child_work(session.main.origin.root)
        try:
            assert not app.controller.busy
            await pilot.press("shift+tab", "shift+tab")
            await wait_for(pilot, lambda: "Next: Read-Only" in str(app.query_one("#status", Static).content))
            line = str(app.query_one("#status", Static).content).splitlines()[0]
            assert line.startswith("Workspace-Edit") and "Next: Read-Only" in line
            app.editor.load_text("/status")
            await pilot.press("enter")
            await wait_for(pilot, lambda: any(
                "Permissions: Workspace-Edit" in str(row.content) and "Next task: Read-Only" in str(row.content)
                for row in app.transcript.query(".notice")
            ))
        finally:
            release()

        # Cycling permission modes with Shift+Tab preserves draft and open completions across languages/sizes.
        manager, status = session.services["execution"], app.query_one("#status", Static)
        app.editor.load_text("/mo")
        app.editor.move_cursor((0, 2))
        await wait_for(pilot, lambda: bool(app.completion_names))
        for mode, size in (("workspace-edit", (80, 24)), ("no-limit", (40, 16)), ("read-only", (80, 24))):
            await pilot.resize_terminal(*size)
            await pilot.press("shift+tab")
            assert manager.selected_mode_id == mode
            await wait_for(pilot, lambda: status.render_line(0).text.startswith(manager.selected_mode.name))
            assert app.editor.display and app.focused is app.editor
            assert app.editor.text == "/mo" and app.editor.cursor_location == (0, 2)
            assert app.query_one("#completions").display and session.approval_policy == "ask"
        session.set_language("zh-CN", persist=False)
        await pilot.press("shift+tab")
        assert manager.selected_mode_id == "workspace-edit"
        await wait_for(pilot, lambda: status.render_line(0).text.startswith(manager.selected_mode.name))
        assert app.editor.text == "/mo" and app.query_one("#completions").display and not faux.CALLS["test"]
        app.editor.load_text("/status")
        await pilot.press("enter")
        await wait_for(pilot, lambda: any(
            f"可读路径：{session.cwd}" in str(row.content) and f"可写路径：{session.cwd}" in str(row.content)
            and "Shell 联网：开" in str(row.content) for row in app.transcript.query(".notice")
        ))


async def test_ctrl_c_interrupts_then_clears_input_and_exits_on_double_press(run_app):
    async with run_app(faux.reply("should be interrupted", delay=1), initial="slow request") as (app, pilot):
        session = app.session
        await wait_for(pilot, lambda: session.main.agent.running)
        await pilot.press("ctrl+c")
        await wait_for(pilot, lambda: not app.controller.busy)
        assert any(getattr(m, "stop_reason", None) == "aborted" for m in session.main.messages)
        app.post_message(events.Paste("unfinished input"))
        await wait_for(pilot, lambda: app.editor.text == "unfinished input")
        await pilot.press("ctrl+c")
        assert app.editor.text == "" and not app.controller.closing
        await pilot.press("ctrl+c")
        assert not app.controller.closing
        await pilot.press("ctrl+c")
        await wait_for(pilot, lambda: app.controller.closed)
        assert app.return_value == 0


async def test_tool_thinking_shortcuts_and_scroll_navigation(ui, make_session, project):
    (project / "sample.txt").write_text("one\ntwo\nthree\nfour\nfive\n")
    answer = "\n\n".join(f"Paragraph {i}." for i in range(30))
    session = make_session(
        faux.reply("Reading.", thinking="Check the file.", tools=[("read", {"path": "sample.txt"})]),
        faux.reply(answer), ui=ui,
    )
    app = VirgoApp(session, ui, initial="read sample.txt")
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: has_reply(app, answer) and not app.controller.busy)
        view = app.transcript
        assert view.scrollbar_size_vertical == 0 and view.scrollable_content_region.width == view.content_region.width
        assert len(view.query(AssistantView)) == 1
        tools = [t for t in view.query(ToolView) if t.kind == "tool_call"]
        thought = next(c for c in view.query(AssistantView) if any(e.kind == "thinking" for e in c.events))
        assert len(tools) == 1 and not tools[0].expanded and tools[0].status == "done"
        assert thought.thought_body.display and all(not e.output.display for e in thought.events if e.kind == "thinking")

        await pilot.press("ctrl+o", "ctrl+t")
        assert tools[0].expanded and "five" in str(tools[0].output.content)
        assert all(e.output.display for e in thought.events if e.kind == "thinking")
        await pilot.press("ctrl+o", "ctrl+t")
        assert not any(t.expanded for t in tools) and all(not e.output.display for e in thought.events if e.kind == "thinking")

        await pilot.press("ctrl+home")
        await wait_for(pilot, lambda: view.scroll_y == 0)
        assert not view.follow_latest
        await wait_for(pilot, lambda: app.query_one("#jump").display)
        await pilot.press("pagedown")
        assert view.scroll_y > 0
        scroll_y = view.scroll_y
        await pilot.press("ctrl+end")
        assert view.scroll_y == scroll_y and not view.follow_latest
        view.focus()
        await pilot.press("end", "ctrl+end")
        assert view.scroll_y == scroll_y and not view.follow_latest
        assert await pilot.click("#jump")
        await wait_for(pilot, lambda: view.scroll_y == view.max_scroll_y and not app.query_one("#jump").display)
        assert view.follow_latest and app.focused is app.editor
        await pilot.resize_terminal(42, 16)
        await pilot.pause()
        assert view.scrollbar_size_vertical == 0 and view.scrollable_content_region.width == view.content_region.width


async def test_manual_scroll_reanchors_at_bottom_during_stream(run_app):
    async with run_app() as (app, pilot):
        await pilot.pause()
        view = app.transcript
        await view.add_notice("\n".join(f"Line {i}" for i in range(60)))
        await wait_for(pilot, lambda: view.scroll_y == view.max_scroll_y > 0)

        for idx, wheel in enumerate((False, True)):
            async def scroll(direction, wheel=wheel):
                if wheel:
                    event = events.MouseScrollDown if direction > 0 else events.MouseScrollUp
                    view.post_message(event(view, 2, 2, 0, direction, 0, False, False, False))
                else:
                    await pilot.press("pagedown" if direction > 0 else "pageup")
                await pilot.pause()

            await scroll(-1)
            await wait_for(pilot, lambda: app.query_one("#jump").display)
            manual_y, old_max = view.scroll_y, view.max_scroll_y
            assert not view.follow_latest and manual_y < old_max
            partial = AssistantMessage([TextContent(f"Turn {idx} first.\n\nTurn {idx} second.")])
            await stream_update(view, "text_delta", partial)
            await wait_for(pilot, lambda old_max=old_max: view.max_scroll_y > old_max)
            assert not view.follow_latest and view.scroll_y == manual_y
            while not view.follow_latest:
                previous = view.scroll_y
                await scroll(1)
                assert view.scroll_y > previous or view.follow_latest
            await wait_for(pilot, lambda: not app.query_one("#jump").display)
            await commit_message(view, partial)
            view.finish_activity()
            await pilot.pause()
        assert view.scroll_y == view.max_scroll_y and view.follow_latest


async def test_resource_approval_controls_file_writes(ui, broker_session, project):
    targets = {key: project.parent / f"scope-{key}" / "approved.txt" for key in ("n", "y", "a")}
    for path in targets.values():
        path.parent.mkdir(exist_ok=True)
    session = broker_session(
        faux.reply(tools=[("write", {"path": str(targets["n"]), "content": "deny"})]),
        "denied",
        faux.reply(tools=[("write", {"path": str(targets["y"]), "content": "once"})]),
        "allowed-once",
        faux.reply(tools=[("write", {"path": str(targets["a"]), "content": "always"})]),
        "allowed-always",
        ui=ui,
    )
    app = VirgoApp(session, ui, initial="write denied")
    async with app.run_test(size=(80, 24)) as pilot:
        picker = app.query_one(ApprovalPicker)
        options = picker.query_one("#approval-options", OptionList)
        for idx, (key, reply) in enumerate((("n", "denied"), ("y", "allowed-once"), ("a", "allowed-always"))):
            if idx:
                app.controller.submit(f"write {key}")
            await wait_for(pilot, lambda: picker.display and app.focused is options)
            assert options.option_count == 3 and "approved.txt" in picker.confirmation.question
            await pilot.press(key)
            await wait_for(pilot, lambda reply=reply: has_reply(app, reply) and not app.controller.busy)
            assert targets[key].exists() is (key in {"y", "a"})
            assert not picker.display and app.focused is app.editor
            assert bool(session.services["execution"].sandbox._session_grants) is (key in {"y", "a"})
            assert bool(ResourceRules(session.paths.private).list(str(session.cwd))) is (key == "a")


async def test_permission_picker_navigation_shortcuts_and_once_only_scope(run_app, ui, ui_workers):
    start, answers = ui_workers
    async with run_app("Earlier response.", initial="hello", settings={"execution": {"mode": "no-limit"}}) as (app, pilot):
        session = app.session
        await wait_for(pilot, lambda: has_reply(app, "Earlier response.") and not app.controller.busy)
        draft = "Keep this draft\n第二行"
        app.editor.load_text(draft)
        original_mode = session.services["execution"].selected_mode_id
        start("wrap", ui.confirm, "Long permission question\n" * 30)
        picker = app.query_one(ApprovalPicker)
        await wait_for(pilot, lambda: picker.display)
        await pilot.pause()
        choices = picker.query_one("#approval-options", OptionList)
        question = picker.query_one("#approval-question")
        assert len(app.screen_stack) == 1 and app.transcript.display and has_reply(app, "Earlier response.")
        assert not app.editor.display and app.query_one("#status").display
        assert "No-Limit · Waiting for approval" in app.query_one("#status").render_line(0).text
        assert not app.query_one("#metrics").display and not app.query_one("#hints").display
        assert choices.highlighted == 1 and question.max_scroll_y > 0
        assert choices.get_option_at_index(1).prompt.plain.startswith("› 2. Deny")
        for key, selected in (("up", 0), ("up", 2), ("up", 1), ("down", 2), ("down", 0), ("down", 1), ("left", 0), ("right", 1)):
            await pilot.press(key)
            assert choices.highlighted == selected and picker.display and "wrap" not in answers
            assert [o.prompt.plain[:2] for o in choices.options] == ["› " if i == selected else "  " for i in range(3)]
        await pilot.press("ctrl+r", "shift+tab")
        assert isinstance(app.screen, SessionPicker) and session.services["execution"].selected_mode_id == original_mode
        assert session.approval_policy == "ask" and "wrap" not in answers and app.screen.current_status == "Waiting"
        await pilot.press("escape")
        assert not app.has_modal and picker.display and app.focused is choices
        await pilot.resize_terminal(40, 16)
        await pilot.pause()
        assert app.transcript.region.height > 0 and choices.region.bottom <= 16 and app.editor.text == draft
        await pilot.resize_terminal(80, 24)
        choices.focus()
        await pilot.press("escape")
        await wait_for(pilot, lambda: answers.get("wrap") == "n" and not picker.display)
        assert app.editor.display and app.focused is app.editor and app.editor.text == draft

        for idx, (keys, expected) in enumerate((
            (("1",), "y"), (("2",), "n"), (("enter",), "n"), (("up", "enter"), "y"),
        )):
            name = f"shortcut-{idx}"
            start(name, ui.confirm, f"Confirm {name}?")
            await wait_for(pilot, lambda: picker.display)
            await pilot.press(*keys)
            await wait_for(pilot, lambda name=name: name in answers and not picker.display)
            assert answers[name] == expected

        await pilot.resize_terminal(36, 14)
        await pilot.pause()
        start("once", ui.confirm_once, "Allow this exact write?")
        await wait_for(pilot, lambda: picker.display)
        assert choices.option_count == 2 and choices.highlighted == 1
        status = app.query_one("#status", Static)
        assert status.display and status.region.bottom <= app.size.height
        assert "No-Limit · Waiting for approval" in status.render_line(0).text
        await pilot.press("a", "3")
        assert "once" not in answers and picker.display
        await pilot.press("y")
        await wait_for(pilot, lambda: answers.get("once") == "y")
        assert session.services["execution"].selected_mode_id == "no-limit"


async def test_approval_and_input_queue_serialization_and_cancellation(run_app, ui, ui_workers):
    start, answers = ui_workers
    async with run_app() as (app, pilot):
        picker = app.query_one(ApprovalPicker)
        start("main", ui.confirm, "Allow main?", "main")
        await wait_for(pilot, lambda: picker.display)
        first = picker.confirmation
        start("helper", ui.confirm, "Allow helper?", "helper")
        await wait_for(pilot, lambda: len(app.state.confirmations) == 1)
        assert ui.resolve_confirmation(first.id, None)
        await wait_for(pilot, lambda: picker.confirmation is not None and picker.confirmation.agent == "helper")
        second = picker.confirmation
        assert len(app.screen_stack) == 1
        picker.post_message(ApprovalPicker.Answered(first, "y"))
        await pilot.pause()
        assert app.active_confirmation == second.id and ui.is_confirmation_pending(second.id)
        assert answers == {"main": None}
        await pilot.press("y")
        await wait_for(pilot, lambda: answers == {"main": None, "helper": "y"} and not picker.display)
        assert app.active_confirmation is None and app.focused is app.editor

        requests = {"approval": (ui.confirm, "Allow helper?", "helper"), "input": (ui.select, "Pick one", ["first", "second"])}
        for round_idx, approval_first in enumerate((False, True)):
            answers.clear()
            first_k, second_k = ("approval", "input") if approval_first else ("input", "approval")
            original_mode = app.session.services["execution"].selected_mode_id
            start(f"{round_idx}:{first_k}", *requests[first_k])
            await wait_for(pilot, lambda: app.active_confirmation is not None or app.active_input is not None)
            await pilot.press("shift+tab", "tab")
            assert app.session.services["execution"].selected_mode_id == original_mode
            start(f"{round_idx}:{second_k}", *requests[second_k])
            await wait_for(pilot, lambda approval_first=approval_first: bool(
                app.state.input_requests if approval_first else app.state.confirmations
            ))
            assert not app.has_modal and picker.display is approval_first
            assert app.query_one("#completions").display is not approval_first
            assert (app.active_input is None) is approval_first and (app.active_confirmation is not None) is approval_first
            await pilot.press("n" if approval_first else "enter")
            await wait_for(pilot, lambda approval_first=approval_first: (
                app.active_input is not None if approval_first else app.active_confirmation is not None
            ))
            await pilot.press("enter" if approval_first else "n")
            await wait_for(pilot, lambda round_idx=round_idx: answers == {f"{round_idx}:approval": "n", f"{round_idx}:input": "first"})
            assert app.active_input is None and app.active_confirmation is None and not picker.display
            assert app.session.services["execution"].selected_mode_id == original_mode and app.focused is app.editor


async def test_exit_releases_approvals_and_slow_shutdown_stays_responsive(ui, make_session, ui_workers):
    start, answers = ui_workers
    session = make_session(ui=ui)
    entered, release = threading.Event(), threading.Event()
    session.bus.on("session_shutdown", lambda _: (entered.set(), release.wait(2)))
    app = VirgoApp(session, ui)
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            app.editor.load_text("Preserve this hidden draft")
            for name in ("main", "helper-one", "helper-two"):
                start(name, ui.confirm, f"Allow {name}?", name)
            await wait_for(pilot, lambda: len(ui._waiting) == 3 and app.query_one(ApprovalPicker).display)
            assert len(app.screen_stack) == 1
            await pilot.press("ctrl+d")
            await wait_for(pilot, entered.is_set)
            await wait_for(pilot, lambda: len(answers) == 3)
            assert all(answer is None for answer in answers.values()) and not ui._waiting
            assert app.controller.closing and not app.controller.closed
            await pilot.resize_terminal(120, 40)
            await wait_for(pilot, lambda: app.size.width == 120)
            await wait_for(pilot, lambda: "Closing services" in str(app.query_one("#hints", Static).content))
            assert "closing" not in str(app.query_one("#status", Static).content)
            release.set()
            await wait_for(pilot, lambda: app.controller.closed)
            assert app.return_value == 0 and app.editor.text == "Preserve this hidden draft"
    finally:
        release.set()


async def test_ctrl_c_can_leave_ui_while_shutdown_hook_is_blocked(ui, make_session):
    session = make_session(ui=ui)
    entered, release = threading.Event(), threading.Event()
    session.bus.on("session_shutdown", lambda _: (entered.set(), release.wait(4)))
    app = VirgoApp(session, ui)
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("ctrl+d")
            await wait_for(pilot, entered.is_set)
            assert app.controller.closing and not app.controller.closed
            await pilot.press("ctrl+c")
            await wait_for(pilot, lambda: app.return_value == 130)
            assert not app.controller.closed
    finally:
        release.set()
        assert await asyncio.to_thread(app.controller.wait_closed, 2)


async def test_layout_topbar_and_status_truncation_across_resizes(ui, broker_session, project, monkeypatch):
    directory = project / ("中文项目" * 15)
    directory.mkdir()
    session = broker_session(ui=ui, cwd=directory)
    session.set_model("anthropic/claude-opus-5-5")
    session.main.model.id = "a-very-long-模型-name-" * 6
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.post_message(events.Paste("\n".join("很长的多行输入" for _ in range(30))))
        await wait_for(pilot, lambda: app.editor.document.line_count == 30)
        lengths = {}
        brand_width = app.query_one("#brand", Static).content.cell_len
        for width, height in ((80, 24), (36, 24), (64, 24), (120, 40), (64, 24)):
            await pilot.resize_terminal(width, height)
            refreshed = asyncio.Event()
            app.call_after_refresh(refreshed.set)
            await asyncio.wait_for(refreshed.wait(), timeout=4)
            await pilot.pause()
            metrics, status = app.query_one("#metrics", Static), app.query_one("#status", Static)
            model_line = str(status.content)
            assert 3 <= app.editor.region.height <= height // 3 and app.transcript.region.bottom <= app.editor.region.y
            assert status.region.height == metrics.region.height == 1 and not app.query_one("#hints").display
            assert app.editor.region.bottom == status.region.y and status.region.bottom == metrics.region.y
            assert metrics.region.bottom == height and app.editor.region.width <= width
            assert app.query_one_optional("#flags") is None and cell_len(model_line) == width - 2
            authority = session.services["execution"].selected_mode.name
            assert model_line.startswith(authority if width - 2 >= cell_len(authority) else authority[:10])
            assert status.render_line(0).text == model_line and "ready" not in model_line
            if width >= 64:
                assert metrics.display and metrics.render_line(0).text.strip().startswith("↑0 ↓0 cache")
            if metrics.display:
                assert metrics.render_line(0).text.strip() == str(metrics.content)
            if width - 2 - cell_len(authority) - 2 >= cell_len(f" · {session.effort}") + 1:
                assert model_line.endswith(f" · {session.effort}")
            cwd = app.query_one("#cwd", Static)
            expected_cwd = display_cwd(directory, Path.home(), max(1, width - 2 - brand_width - 1))
            lengths[width] = cell_len(str(cwd.content))
            assert str(cwd.content) == str(expected_cwd)
            assert lengths[width] <= cwd.region.width
            assert str(cwd.content).startswith("…") and str(cwd.content).endswith(directory.name[-7:])
            assert cwd.render_line(0).text.lstrip() == str(expected_cwd)
            assert cwd.region.y == app.query_one("#brand").region.y == 0
            assert app.query_one("#topbar").region.height == app.transcript.region.y == 1
            assert "faux/" not in model_line and str(directory) not in model_line
        assert lengths[120] > lengths[80] > lengths[64] > lengths[36]
        assert app.editor.text.count("\n") == 29

        label = app.query_one("#cwd", Static)
        for home in (PurePosixPath("/home/alex"), PureWindowsPath("C:/Users/Alex")):
            for cwd, expected in (
                (home, "~"), (home / "src" / "Virgo", str(type(home)("~/src/Virgo"))),
                (home.with_name(home.name + "2"), str(home.with_name(home.name + "2"))),
            ):
                with monkeypatch.context() as patch:
                    patch.setattr(Path, "home", lambda home=home: home)
                    patch.setattr(session, "cwd", cwd)
                    app.update_status()
                    assert label.content.no_wrap and label.render_line(0).text == expected.rjust(label.size.width)


def test_shortcut_hints_style_the_entire_shortcut():
    keys = "Ctrl+O/T Ctrl+O Ctrl+T Ctrl+R Shift+Tab Shift+Enter Ctrl+J Enter/Tab Enter Esc / /help /exit Backspace ↑↓ ←→ s".split()
    hint = shortcut_hints(" · ".join(keys))
    assert [hint.plain[span.start:span.end] for span in hint.spans if span.style == "bold"] == keys


async def test_footer_metrics_usage_context_and_localization(ui, make_session, monkeypatch):
    assert EN_UI.keys() == ZH_UI.keys()

    monkeypatch.setenv("TERM_PROGRAM", "xterm")
    session = make_session("done", ui=ui, settings={"execution": {"mode": "no-limit"}})
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.update_status()
        metrics, status, hints = app.query_one("#metrics", Static), app.query_one("#status", Static), app.query_one("#hints", Static)
        assert str(metrics.content).startswith("↑0 ↓0 cache 0.0%  0.0%/") and session.context_tokens() > 0
        app.editor.load_text("unsent draft")
        await pilot.pause()
        assert "  0.0%/" in str(metrics.content) and not faux.CALLS["test"]
        await pilot.press("enter")
        await wait_for(pilot, lambda: has_reply(app, "done") and not app.controller.busy)
        app.update_status()
        assert "  ~" in str(metrics.content) and session.main.messages
        app.editor.load_text("/new")
        await pilot.press("enter")
        await wait_for(pilot, lambda: not session.main.messages and not app.controller.busy)

        session.set_model("deepseek/deepseek-flash")
        app.update_status()
        assert str(metrics.content).startswith("↑0 ↓0 cache 0.0%  0.0%/") and "~" not in str(metrics.content)
        session.store.append("custom", kind="model_call", data={
            "purpose": "permission", "usage": {"input": 12, "output": 3, "cache_read": 45, "cache_write": 3},
        })
        app.update_status()
        assert str(metrics.content).startswith("↑60 ↓3 cache 75.0%")
        session.store.append("custom", kind="model_call", data={"purpose": "agent", "usage": {"input": 40, "output": 7}})
        app.update_status()
        assert str(metrics.content).startswith("↑100 ↓10 cache 45.0%")
        assert metrics.styles.text_align == "right" and status.styles.text_align == "left"
        await pilot.pause()
        assert metrics.render_line(0).text.strip() == str(metrics.content)
        assert metrics.region.right == app.editor.region.right and metrics.region.y == status.region.bottom
        assert app.editor.region.bottom == status.region.y and not hints.display and not app.query_one("#jump").display
        status_line = status.render_line(0).text
        assert status_line.startswith("No-Limit  ") and status_line.endswith("deepseek-flash · high")
        assert app.query_one_optional("#flags") is None and cell_len(status_line) == app.editor.region.width

        # Narrow busy hints in both languages and localized Chinese /status.
        for language, messages in (("en", EN_UI), ("zh-CN", ZH_UI)):
            session.set_language(language, persist=False)
            await pilot.resize_terminal(40, 16)
            await pilot.pause()
            app.controller.busy = True
            app.update_status()
            await pilot.pause()
            assert hints.display and hints.render_line(0).text.rstrip() == messages["ui.hints.busy"]
            app.controller.busy = False
            app.update_status()
        await pilot.resize_terminal(64, 24)
        await pilot.pause()
        assert "缓存" in str(metrics.content) and not hints.display and app.query_one_optional("#flags") is None


@pytest.mark.parametrize("has_saved", [False, True], ids=["empty-cancel", "restore-and-run"])
async def test_startup_session_picker_restores_or_cancels_before_initial_prompt(run_app, make_session, has_saved):
    path = make_session("saved answer", persist=True, first_prompt="saved question").store.path if has_saved else None
    replies = ("continued answer",) if has_saved else ()
    initial = "continue here" if has_saved else "must not run"
    async with run_app(*replies, initial=initial, pick_session=True) as (app, pilot):
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        assert not faux.CALLS["test"]
        if not has_saved:
            assert not app.screen.sessions
            await pilot.press("escape")
            await wait_for(pilot, lambda: app.controller.closed)
            assert app.return_value == 1 and not faux.CALLS["test"]
            return
        await pilot.press("enter")
        await wait_for(pilot, lambda: has_reply(app, "continued answer") and not app.controller.busy)
        assert app.session.store.path == path and has_reply(app, "saved answer")
        assert [m.text() for m in app.session.main.messages if isinstance(m, UserMessage)] == [
            "saved question", "continue here",
        ]
        assert len(app.transcript.query(".user-message")) == 2
