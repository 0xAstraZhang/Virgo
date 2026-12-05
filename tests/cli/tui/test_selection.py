"""Mouse selection reaches the real clipboard path; Enter stays distinct from newline."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from textual.app import App, ComposeResult
from textual.events import MouseDown, MouseMove, MouseUp
from textual.geometry import Offset
from textual.widgets import Input
from textual.widgets._toast import Toast

from virgo.agent.types import ToolResult
from virgo.ai.types import AssistantMessage, TextContent, ThinkingContent, UserMessage
from virgo.cli.tui import selection as selection_module
from virgo.cli.tui.editor import ChatEditor, InputHistory
from virgo.cli.tui.selection import SelectionCopyMixin, SelectionScreen, SelectionScreenMixin
from virgo.cli.tui.sessions import SessionPicker
from virgo.cli.tui.transcript import AssistantView, ToolView, Transcript

from tests.support.terminal import PtyClient, plain
from tests.support.tui import commit_message, deliver, post_mouse, stream_update, wait_for


class CopyApp(SelectionCopyMixin, App):
    def __init__(self, directory):
        super().__init__()
        self.history = InputHistory(directory)

    def compose(self) -> ComposeResult:
        yield Transcript()
        yield ChatEditor(self.history)
        yield Input("secret-value", password=True, id="secret")


@asynccontextmanager
async def mounted_copy_app(directory, size):
    app = CopyApp(directory)
    async with app.run_test(size=size) as pilot:
        yield app, pilot, app.query_one(Transcript)


@pytest.fixture
def copied(monkeypatch):
    """Record the exact text sent to the mock macOS clipboard."""
    copied = []
    monkeypatch.setattr(selection_module, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)

    def run(command, **kwargs):
        assert command == ["/usr/bin/pbcopy"]
        assert kwargs["timeout"] == 1 and kwargs["check"] and kwargs["stderr"] == subprocess.DEVNULL
        copied.append(kwargs["input"].decode("utf-8"))

    monkeypatch.setattr(selection_module, "subprocess", SimpleNamespace(
        run=run, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    return copied


@pytest.fixture
def clipboard_app(tmp_path, monkeypatch):
    app = CopyApp(tmp_path)
    app._driver = Mock()
    monkeypatch.setattr(app, "notify", Mock())
    for name in ("SSH_CONNECTION", "SSH_TTY", "WSL_DISTRO_NAME", "WAYLAND_DISPLAY", "DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    return app


def assert_terminal_copy(app, text, *, toast):
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    app._driver.write.assert_called_once_with(f"\x1b]52;c;{encoded}\a")
    assert app.clipboard == text
    if toast:
        app.notify.assert_called_once_with("Copied", timeout=1.2, markup=False)
    else:
        app.notify.assert_not_called()


@pytest.mark.parametrize("gesture", ["drag", "double_click"])
async def test_completed_selections_copy_user_answer_thinking_and_tool_text(copied, tmp_path, gesture):
    async with mounted_copy_app(tmp_path, (100, 42)) as (app, pilot, transcript):
        await commit_message(transcript, UserMessage("中文 user words"))
        await commit_message(transcript, AssistantMessage(
            [ThinkingContent("private reasoning"), TextContent("answer words")]
        ))
        transcript.toggle_thinking()
        await deliver(
            transcript, "tool_execution_end",
            tool_call_id="tool", tool_name="read", result=ToolResult.text("tool words"),
        )
        await pilot.pause()
        card = transcript.query_one(AssistantView)
        thought = next(event for event in card.events if event.kind == "thinking")
        thought.set_expanded(True)
        result = next(t for t in transcript.query(ToolView) if t.call_id == "tool")
        result.set_expanded(True)
        await pilot.pause()
        for widget, expected in (
            (transcript.query_one(".user-message"), "中文 user words"),
            (card.body.query_one("MarkdownParagraph"), "answer words"),
            (thought.output, "private reasoning"),
            (result.output, "tool words"),
        ):
            before = len(copied)
            if gesture == "drag":
                await pilot.mouse_down(widget, offset=(0, 0))
                assert len(copied) == before
                await pilot.mouse_up(widget, offset=(min(widget.size.width - 1, 30), 0))
            else:
                await pilot.double_click(widget, offset=(3, 0))
            await pilot.pause()
            assert len(copied) == before + 1 and expected in copied[-1] and app.clipboard == copied[-1]

        before = len(copied)
        await pilot.click(card.thought_body, offset=(3, 0))
        secret = app.query_one("#secret", Input)
        await pilot.mouse_down(secret, offset=(1, 1))
        await pilot.mouse_up(secret, offset=(8, 1))
        await pilot.double_click(secret, offset=(3, 1))
        await pilot.triple_click(secret, offset=(3, 1))
        assert len(copied) == before and not any("secret-value" in text for text in copied)


async def test_editor_triple_click_and_scrollbar_copy_guards(copied, tmp_path):
    async with mounted_copy_app(tmp_path, (80, 24)) as (app, pilot, transcript):
        await transcript.add_notice("first line")
        await transcript.add_notice("second line")
        await pilot.pause()

        # Triple-click expands selection across adjacent notice rows before long scroll content.
        await pilot.triple_click(transcript.query(".notice").first(), offset=(3, 0))
        assert copied[0] == "first line" and len(copied) == 2
        assert "first line" in copied[-1] and "second line" in copied[-1]
        assert app.clipboard == app.screen.get_selected_text() == copied[-1]

        await transcript.load_history([])
        await transcript.add_notice("\n".join(f"line {i}" for i in range(100)))
        editor = app.query_one(ChatEditor)
        editor.load_text("editor words")
        await pilot.pause()

        copied.clear()
        word_start = editor.cursor_screen_offset - editor.region.offset
        await pilot.mouse_down(editor, offset=word_start)
        await pilot.mouse_up(editor, offset=(word_start.x + len("editor"), word_start.y))
        assert copied == ["editor"]
        inside_word = (word_start.x + 1, word_start.y)
        await pilot.click(editor, offset=inside_word)
        await pilot.double_click(editor, offset=inside_word)
        await pilot.triple_click(editor, offset=inside_word)
        assert copied == ["editor"]

        # Scrollbar drag/click never re-copies an existing selection, while a fresh selection does.
        row = transcript.query(".notice").last()

        async def select_row(gesture):
            transcript.action_scroll_home()
            await wait_for(pilot, lambda: (
                transcript.scroll_y == transcript.scroll_target_y == 0
                and row.region.width > 0 and row.region.y == transcript.scrollable_content_region.y
            ))
            if gesture == "drag":
                await pilot.mouse_down(row, offset=(0, 0))
                await pilot.mouse_up(row, offset=(5, 0))
            else:
                await pilot.double_click(row, offset=(3, 0))

        for gesture in ("drag", "double_click"):
            copied.clear()
            await select_row(gesture)
            selected_text = app.screen.get_selected_text()
            assert selected_text and selected_text.startswith("line 0") and copied == [selected_text]
            scrollbar = transcript.vertical_scrollbar
            await pilot.mouse_down(scrollbar, offset=(0, 1))
            await pilot.mouse_up(scrollbar, offset=(0, 4))
            await pilot.click(scrollbar, offset=(0, 6))
            assert copied == [selected_text]
            await select_row(gesture)
            assert copied == [selected_text, selected_text]


@pytest.mark.parametrize("outcome", ["success", "locked", "write_error", "import_error"])
def test_windows_unicode_clipboard_retry_cleanup_and_fallback(monkeypatch, clipboard_app, outcome):
    class ClipboardError(Exception):
        pass

    ops = []

    class FakeClipboard:
        error = ClipboardError
        CF_UNICODETEXT = 13

        def __init__(self):
            self.attempts = 0

        def OpenClipboard(self):
            ops.append("open")
            self.attempts += 1
            if outcome == "locked" or (outcome == "success" and self.attempts == 1):
                raise ClipboardError("busy")

        def EmptyClipboard(self):
            ops.append("empty")

        def SetClipboardData(self, fmt, val):
            ops.append(("set", fmt, val))
            if outcome == "write_error":
                raise OSError("write failed")

        def CloseClipboard(self):
            ops.append("close")

    monkeypatch.setitem(sys.modules, "win32clipboard", None if outcome == "import_error" else FakeClipboard())
    monkeypatch.setattr(selection_module, "sys", SimpleNamespace(platform="win32"))
    sleeps = []
    monkeypatch.setattr(selection_module, "time", SimpleNamespace(sleep=sleeps.append))

    text = "复制到剪贴板"
    clipboard_app.copy_to_clipboard(text)
    if outcome == "success":
        assert ops == ["open", "open", "empty", ("set", 13, text), "close"]
        assert sleeps == [0.015] and clipboard_app.clipboard == text
        clipboard_app.notify.assert_called_once_with("Copied", timeout=1.2, markup=False)
        clipboard_app._driver.write.assert_not_called()
    else:
        assert_terminal_copy(clipboard_app, text, toast=False)
        if outcome == "locked":
            assert ops == ["open", "open", "open"] and sleeps == [0.015, 0.015]
        elif outcome == "write_error":
            assert ops[-1] == "close" and sleeps == []


def test_ssh_and_linux_clipboard_routing_and_fallbacks(monkeypatch, tmp_path, clipboard_app):
    def reset():
        clipboard_app._driver.reset_mock()
        clipboard_app.notify.reset_mock()

    for platform, ssh in (("win32", "SSH_CONNECTION"), ("linux", "SSH_TTY")):
        with monkeypatch.context() as patch:
            reset()
            patch.setattr(selection_module, "sys", SimpleNamespace(platform=platform))
            patch.setenv(ssh, "remote")
            patch.setitem(sys.modules, "win32clipboard", SimpleNamespace(
                error=OSError, CF_UNICODETEXT=13,
                OpenClipboard=lambda: pytest.fail("local clipboard over SSH"),
            ))
            patch.setenv("WAYLAND_DISPLAY", "wayland-0")
            patch.setenv("DISPLAY", ":0")
            patch.setattr(selection_module.shutil, "which", lambda name: f"/bin/{name}")
            patch.setattr(selection_module.subprocess, "run", lambda *a, **kw: pytest.fail("local clipboard over SSH"))
            clipboard_app.copy_to_clipboard("remote selection")
            assert_terminal_copy(clipboard_app, "remote selection", toast=True)

    text = "第一行\n第二行"
    for idx, (wsl, tools, fallback, command, encoding) in enumerate((
        ("env", ["clip.exe", "wl-copy"], False, ["/bin/clip.exe"], "utf-16-le"),
        ("proc", [], True, ["/mnt/c/Windows/System32/clip.exe"], "utf-16-le"),
        ("", ["wl-copy", "xclip"], False, ["/bin/wl-copy"], "utf-8"),
        ("", ["xclip", "xsel"], False, ["/bin/xclip", "-selection", "clipboard"], "utf-8"),
        ("", ["xsel"], False, ["/bin/xsel", "--clipboard", "--input"], "utf-8"),
    )):
        with monkeypatch.context() as patch:
            reset()
            patch.setattr(selection_module, "sys", SimpleNamespace(platform="linux"))
            patch.setenv("WAYLAND_DISPLAY", "wayland-0")
            patch.setenv("DISPLAY", ":0")
            if wsl == "env":
                patch.setenv("WSL_DISTRO_NAME", "Ubuntu")
            version, clip = tmp_path / f"version-{idx}", tmp_path / f"clip-{idx}.exe"
            version.write_text("Linux MiCroSoft WSL2" if wsl == "proc" else "Linux generic")
            if fallback:
                clip.touch()
            patch.setattr(selection_module, "Path", {"/proc/version": version, "/mnt/c/Windows/System32/clip.exe": clip}.__getitem__)
            patch.setattr(selection_module.shutil, "which", lambda name, tools=tools: "/bin/" + name if name in tools else None)
            run = Mock()
            patch.setattr(selection_module.subprocess, "run", run)
            clipboard_app.copy_to_clipboard(text)
            run.assert_called_once_with(command, input=text.encode(encoding), stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=1, check=True)
            assert clipboard_app.clipboard == text and not clipboard_app._driver.write.called
            clipboard_app.notify.assert_called_once_with("Copied", timeout=1.2, markup=False)

    for wsl, available in ((False, True), (False, False), (True, True), (True, False)):
        with monkeypatch.context() as patch:
            reset()
            patch.setattr(selection_module, "sys", SimpleNamespace(platform="linux"))
            if wsl:
                patch.setenv("WSL_DISTRO_NAME", "Ubuntu")
            else:
                patch.delenv("WSL_DISTRO_NAME", raising=False)
            patch.setenv("DISPLAY", ":0")
            patch.setattr(selection_module.shutil, "which", lambda name, available=available: name if available else None)
            patch.setattr(selection_module, "Path", {
                "/proc/version": tmp_path / "absent",
                "/mnt/c/Windows/System32/clip.exe": tmp_path / "absent",
            }.__getitem__)
            run = Mock(side_effect=subprocess.TimeoutExpired("clipboard", 1))
            patch.setattr(selection_module.subprocess, "run", run)
            clipboard_app.copy_to_clipboard("fallback")
            assert run.call_count == int(available)
            assert_terminal_copy(clipboard_app, "fallback", toast=not wsl and not available)


async def test_copy_toast_feedback_and_failure_fallbacks(monkeypatch, copied, make_app):
    app = make_app()
    async with app.run_test(notifications=True) as pilot:
        await pilot.pause()
        await app.transcript.add_notice("selected words")
        await pilot.pause()
        await pilot.double_click(app.transcript.query_one(".notice"), offset=(3, 0))
        await pilot.pause()
        notices = list(app.query(Toast))
        assert len(notices) == 1 and str(notices[0].render()) == "Copied"
        assert copied == ["selected words"] and any("Copied" in s.text for s in app.screen._compositor.render_strips())
        await pilot.pause(1.3)
        assert not app.query(Toast)

        monkeypatch.setattr(selection_module.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(OSError("no pbcopy")))
        app.copy_to_clipboard("fallback words")
        app.copy_to_clipboard("")
        await pilot.pause()
        assert app.clipboard == "fallback words" and not app.query(Toast)
        monkeypatch.setenv("SSH_CONNECTION", "remote connection")
        app.copy_to_clipboard("remote words")
        assert app.clipboard == "remote words" and copied == ["selected words"]


async def click_at(pilot, x, y):
    post_mouse(pilot.app, MouseDown, x, y)
    post_mouse(pilot.app, MouseUp, x, y)
    await pilot.pause()


async def finish_drag(pilot, x, y, *, delta_x, delta_y=0):
    post_mouse(pilot.app, MouseMove, x, y, delta_x=delta_x, delta_y=delta_y)
    post_mouse(pilot.app, MouseUp, x, y)
    await pilot.pause()


async def render_heading(pilot, transcript):
    await commit_message(transcript, AssistantMessage([TextContent("# Gold Standard\n\nBody")]))
    await pilot.pause()
    body = transcript.query_one(AssistantView).body
    return body, body.query_one("MarkdownH1")


def _heading_span(heading) -> tuple[int, int]:
    text_len = len(str(heading.content))
    start = max(0, (heading.size.width - text_len) // 2)
    return start, min(heading.size.width - 1, start + max(0, text_len - 1))


async def test_detached_click_and_mid_drag_replacement_cancel_safely(monkeypatch, copied, tmp_path):
    async with mounted_copy_app(tmp_path, (120, 30)) as (app, pilot, transcript):
        body, old_h1 = await render_heading(pilot, transcript)
        reg = old_h1.region
        hit_x, hit_y = reg.x + reg.width // 2, reg.y
        with app.batch_update():
            await old_h1.remove()
            assert old_h1.parent is None and app.screen._compositor.get_widget_and_offset_at(hit_x, hit_y) == (old_h1, Offset(0, 0))
            old_h1.refresh()
            await click_at(pilot, hit_x, hit_y)
        assert app.screen._select_state is None and not copied

        await body.update("# Fresh Heading\n\nBody")
        await pilot.pause()
        fresh_h1 = body.query_one("MarkdownH1")
        with monkeypatch.context() as patch:
            patch.setattr(app.screen._compositor, "get_widget_and_offset_at", lambda _x, _y: (old_h1, Offset(0, 0)))
            await click_at(pilot, fresh_h1.region.x + fresh_h1.region.width // 2 + 2, fresh_h1.region.y)
        assert app.screen._select_state is None and not copied
        start_x, end_x = _heading_span(fresh_h1)
        await pilot.mouse_down(fresh_h1, offset=(start_x, 0))
        await pilot.mouse_up(fresh_h1, offset=(end_x, 0))
        await pilot.pause()
        assert copied and "Fresh Heading" in copied[-1]

    for case in ("stale_move_target", "start_block_replaced", "detached_before_mouse_up", "detached_during_auto_scroll"):
        copied.clear()
        async with mounted_copy_app(tmp_path, (100, 30)) as (app, pilot, transcript):
            await commit_message(transcript, UserMessage("prompt words"))
            body, old_h1 = await render_heading(pilot, transcript)
            h1_reg = old_h1.region
            start_off, end_off = _heading_span(old_h1)
            h1_start, h1_end = h1_reg.x + start_off, h1_reg.x + end_off

            if case == "stale_move_target":
                user_reg = transcript.query_one(".user-message").region
                post_mouse(app, MouseDown, user_reg.x, user_reg.y)
                await pilot.pause()
                with app.batch_update():
                    await old_h1.remove()
                    await finish_drag(pilot, h1_end, h1_reg.y, delta_x=4, delta_y=1)
            elif case == "start_block_replaced":
                post_mouse(app, MouseDown, h1_start, h1_reg.y)
                await pilot.pause()
                assert app.screen._select_state is not None and body.is_attached
                await body.update("# Updated Heading\n\nBody")
                await pilot.pause()
                assert body.is_attached and not old_h1.is_attached
                new_h1 = body.query_one("MarkdownH1")
                _, new_end_off = _heading_span(new_h1)
                await finish_drag(pilot, new_h1.region.x + new_end_off, new_h1.region.y, delta_x=8)
            else:
                post_mouse(app, MouseDown, h1_start, h1_reg.y)
                post_mouse(app, MouseMove, h1_end, h1_reg.y, delta_x=h1_end - h1_start)
                await pilot.pause()
                assert app.screen.get_selected_text()
                if case == "detached_before_mouse_up":
                    await body.update("# Replaced Before Up\n\nBody")
                    await pilot.pause()
                    post_mouse(app, MouseUp, h1_end, h1_reg.y)
                else:
                    app.screen._start_auto_scroll(transcript, 1)
                    assert app.screen._auto_select_scroll_timer is not None
                    await body.update("# Replaced During Scroll\n\nBody")
                    await pilot.pause()
                    app.screen._update_select()
                await pilot.pause()
            assert app.screen._auto_select_scroll_timer is None
            assert not app.screen.selections and not app.screen._selecting and not copied

    for same_final_text in (False, True):
        copied.clear()
        async with mounted_copy_app(tmp_path, (100, 30)) as (app, pilot, transcript):
            initial_text = "# Gold Standard\n\nFirst chunk"
            await deliver(transcript, "message_start", message=AssistantMessage())
            await stream_update(transcript, "text_delta", AssistantMessage([TextContent(initial_text)]))
            await pilot.pause()
            card = transcript.query_one(AssistantView)
            stream_row = card.events[0]
            await stream_row.flush_markdown()
            await pilot.pause()
            stream_h1 = stream_row.output.query_one("MarkdownH1")
            start_off, _ = _heading_span(stream_h1)

            post_mouse(app, MouseDown, stream_h1.region.x + start_off, stream_h1.region.y)
            await pilot.pause()
            final_text = initial_text if same_final_text else initial_text + "\n\nFinal chunk"
            await commit_message(transcript, AssistantMessage([TextContent(final_text)]))
            await pilot.pause()
            assert not stream_row.display and (same_final_text or not stream_h1.is_attached)

            final_h1 = card.body.query_one("MarkdownH1")
            final_start, final_end = _heading_span(final_h1)
            await finish_drag(pilot, final_h1.region.x + final_end, final_h1.region.y, delta_x=12)
            assert not copied and not app.screen.selections

            await pilot.mouse_down(final_h1, offset=(final_start, 0))
            await pilot.mouse_up(final_h1, offset=(final_end, 0))
            await pilot.pause()
            assert copied and "Gold Standard" in copied[-1]


async def test_drag_across_session_picker_open_and_close_cancels_gesture(run_app, copied):
    async with run_app(size=(100, 30)) as (app, pilot):
        await pilot.pause()
        default_screen = app.screen
        assert isinstance(default_screen, SelectionScreen) and default_screen.id == "_default"
        _, h1 = await render_heading(pilot, app.transcript)
        reg = h1.region
        start_off, end_off = _heading_span(h1)

        post_mouse(app, MouseDown, reg.x + start_off, reg.y)
        post_mouse(app, MouseMove, reg.x + end_off, reg.y, delta_x=end_off - start_off)
        await pilot.pause()
        assert default_screen.get_selected_text()
        default_screen._start_auto_scroll(app.transcript, 1)
        assert default_screen._selecting and default_screen._auto_select_scroll_timer is not None

        app.action_sessions()
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        picker = app.screen
        assert isinstance(picker, SelectionScreenMixin)
        await pilot.pause()
        assert not default_screen._selecting and default_screen._select_state is None
        assert default_screen._auto_select_scroll_timer is None and not default_screen.selections

        header = picker.query_one("#session-columns")
        header_reg = header.region
        with app.batch_update():
            await header.remove()
            await click_at(pilot, header_reg.x + 1, header_reg.y)
        assert picker._select_state is None

        await pilot.press("escape")
        await wait_for(pilot, lambda: app.screen is default_screen)
        await finish_drag(pilot, reg.x + end_off, reg.y, delta_x=2)
        assert not copied
        await pilot.mouse_down(h1, offset=(start_off, 0))
        await pilot.mouse_up(h1, offset=(end_off, 0))
        await pilot.pause()
        assert copied and "Gold Standard" in copied[-1]


@pytest.mark.pty
def test_pty_modified_enter_sequences_insert_newline_without_submitting(project, tmp_path):
    captured = tmp_path / "captured.jsonl"
    script = """
import json
from pathlib import Path
from virgo.ai.providers import faux
from virgo.cli.main import main

def answer(context):
    with CAPTURE.open('a') as output:
        output.write(json.dumps(context.messages[-1].text()) + '\\n')
    return faux.reply('Received input ' + str(len(faux.CALLS['keys'])))

faux.handler('keys', answer)
raise SystemExit(main(['--ui', 'fullscreen', '--no-extensions', '--no-session', '--permission', 'no-limit', '--model', 'faux/keys']))
""".replace("CAPTURE", f"Path({str(captured)!r})")
    sequences = (b"\x1b[13;2u", b"\n", b"\x1b[13;3u", b"\\\r")
    with PtyClient(project, tmp_path / "shift-enter-home", [sys.executable, "-c", script]) as terminal:
        terminal.wait_for(lambda data: b"No-Limit" in data)
        expected = []
        for idx, seq in enumerate(sequences, 1):
            a, b = f"a{idx}", f"b{idx}"
            start = terminal.send(a.encode() + seq + b.encode())
            terminal.wait_for(lambda data, a=a, b=b: a in plain(data) and b in plain(data), start=start)
            terminal.pump(0.15)
            assert (len(captured.read_text().splitlines()) if captured.exists() else 0) == idx - 1
            terminal.send(b"\r")
            terminal.wait_for(lambda data, idx=idx: f"Received input {idx}" in plain(data), start=start)
            expected.append(f"{a}\n{b}")
        terminal.wait_for(lambda data: "Worked for" in plain(data), start=start)
        terminal.send_and_expect(b"plain enter\r", f"Received input {len(sequences) + 1}")
        expected.append("plain enter")
        assert [json.loads(line) for line in captured.read_text().splitlines()] == expected
        terminal.exit_cleanly()
