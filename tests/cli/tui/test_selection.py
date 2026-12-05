"""Mouse selection reaches the real clipboard path; Enter stays distinct from newline."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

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
        assert kwargs["timeout"] == 1 and kwargs["check"]
        assert kwargs["stderr"] == subprocess.DEVNULL
        copied.append(kwargs["input"].decode("utf-8"))

    # Replace only the clipboard module adapter; shell discovery also uses subprocess.run.
    monkeypatch.setattr(selection_module, "subprocess", SimpleNamespace(
        run=run, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    return copied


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
        cases = [
            (transcript.query_one(".user-message"), "中文 user words"),
            (card.body.query_one("MarkdownParagraph"), "answer words"),
            (thought.output, "private reasoning"),
            (result.output, "tool words"),
        ]
        for widget, expected in cases:
            before = len(copied)
            if gesture == "drag":
                await pilot.mouse_down(widget, offset=(0, 0))
                assert len(copied) == before
                await pilot.mouse_up(widget, offset=(min(widget.size.width - 1, 30), 0))
            else:
                await pilot.double_click(widget, offset=(3, 0))
            await pilot.pause()
            assert len(copied) == before + 1
            assert expected in copied[-1]
            assert app.clipboard == copied[-1]
        before = len(copied)
        await pilot.click(card.thought_body, offset=(3, 0))
        assert len(copied) == before
        secret = app.query_one("#secret", Input)
        await pilot.mouse_down(secret, offset=(1, 1))
        await pilot.mouse_up(secret, offset=(8, 1))
        await pilot.double_click(secret, offset=(3, 1))
        await pilot.triple_click(secret, offset=(3, 1))
        assert len(copied) == before
        assert not any("secret-value" in text for text in copied)


async def test_editor_selection_copies_only_nonempty_mouse_selection(copied, tmp_path):
    app = CopyApp(tmp_path)
    async with app.run_test(size=(80, 24)) as pilot:
        await app.query_one(Transcript).add_notice("unrelated transcript text")
        editor = app.query_one(ChatEditor)
        editor.load_text("editor words")
        await pilot.pause()
        word_start = editor.cursor_screen_offset - editor.region.offset
        await pilot.mouse_down(editor, offset=word_start)
        await pilot.mouse_up(editor, offset=(word_start.x + len("editor"), word_start.y))
        assert copied == ["editor"]
        inside_word = (word_start.x + 1, word_start.y)
        await pilot.click(editor, offset=inside_word)
        await pilot.double_click(editor, offset=inside_word)
        await pilot.triple_click(editor, offset=inside_word)
        assert copied == ["editor"]


@pytest.mark.parametrize("gesture", ["drag", "double_click"])
async def test_scrollbar_does_not_recopy_old_selection_but_new_selection_copies_again(copied, tmp_path, gesture):
    async with mounted_copy_app(tmp_path, (80, 24)) as (app, pilot, transcript):
        await transcript.add_notice("\n".join(f"line {i}" for i in range(100)))
        row = transcript.query_one(".notice")

        async def show_first_line():
            transcript.action_scroll_home()
            # Home is deferred to a refresh; an idle pause alone does not
            # guarantee the row's click target has reached the viewport.
            await wait_for(pilot, lambda: (
                transcript.scroll_y == transcript.scroll_target_y == 0
                and row.region.width > 0
                and row.region.y == transcript.scrollable_content_region.y
            ))

        async def select():
            if gesture == "drag":
                await pilot.mouse_down(row, offset=(0, 0))
                await pilot.mouse_up(row, offset=(5, 0))
            else:
                await pilot.double_click(row, offset=(3, 0))

        await show_first_line()
        await select()
        selected_text = app.screen.get_selected_text()
        assert selected_text and selected_text.startswith("line 0")
        assert copied == [selected_text]
        scrollbar = transcript.vertical_scrollbar
        await pilot.mouse_down(scrollbar, offset=(0, 1))
        await pilot.mouse_up(scrollbar, offset=(0, 4))
        await pilot.pause()
        assert copied == [selected_text]
        await pilot.click(scrollbar, offset=(0, 6))
        assert copied == [selected_text]
        await show_first_line()
        await select()
        assert copied == [selected_text, selected_text]


async def test_triple_click_copies_the_expanded_selection(copied, tmp_path):
    async with mounted_copy_app(tmp_path, (80, 24)) as (app, pilot, transcript):
        await transcript.add_notice("first line")
        await transcript.add_notice("second line")
        await pilot.pause()
        await pilot.triple_click(transcript.query(".notice").first(), offset=(3, 0))
        assert copied[0] == "first line"
        assert len(copied) == 2
        assert "first line" in copied[-1] and "second line" in copied[-1]
        assert app.clipboard == app.screen.get_selected_text() == copied[-1]


class _FakeWin32ClipboardError(Exception):
    pass


class _FakeWin32Clipboard:
    error = _FakeWin32ClipboardError
    CF_UNICODETEXT = 13

    def __init__(self, *, open_failures=0, write_error=False):
        self.open_failures = open_failures
        self.write_error = write_error
        self.opened = False
        self.data = {}

    def OpenClipboard(self):
        if self.open_failures > 0:
            self.open_failures -= 1
            raise _FakeWin32ClipboardError("clipboard busy")
        if self.opened:
            raise AssertionError("OpenClipboard called while already open")
        self.opened = True

    def EmptyClipboard(self):
        assert self.opened
        self.data.clear()

    def SetClipboardData(self, fmt, text):
        assert self.opened
        if self.write_error:
            raise OSError("write failed")
        self.data[fmt] = text

    def CloseClipboard(self):
        assert self.opened
        self.opened = False


@asynccontextmanager
async def mounted_osc52_app(tmp_path, monkeypatch):
    for name in ("SSH_CONNECTION", "SSH_TTY", "WSL_DISTRO_NAME", "WAYLAND_DISPLAY", "DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    app = CopyApp(tmp_path)
    writes = []
    async with app.run_test(size=(80, 24), notifications=True) as pilot:
        monkeypatch.setattr(app._driver, "write", writes.append)
        yield app, pilot, writes


@pytest.mark.parametrize("outcome", ["success", "locked", "write_error", "import_error"])
async def test_windows_clipboard_retry_cleanup_and_fallback_behavior(monkeypatch, tmp_path, outcome):
    fake = _FakeWin32Clipboard(
        open_failures={"success": 1, "locked": 5, "write_error": 0, "import_error": 0}[outcome],
        write_error=outcome == "write_error",
    )
    monkeypatch.setitem(sys.modules, "win32clipboard", None if outcome == "import_error" else fake)
    monkeypatch.setattr(selection_module, "sys", SimpleNamespace(platform="win32"))
    sleeps = []
    monkeypatch.setattr(selection_module, "time", SimpleNamespace(sleep=sleeps.append))

    text = "复制到剪贴板"
    async with mounted_osc52_app(tmp_path, monkeypatch) as (app, pilot, writes):
        app.copy_to_clipboard(text)
        await pilot.pause()
        toasts = [str(toast.render()) for toast in app.query(Toast)]
        assert app.clipboard == text
        assert not fake.opened
        if outcome == "success":
            assert fake.data == {_FakeWin32Clipboard.CF_UNICODETEXT: text}
            assert sleeps == [0.015]
            assert writes == []
            assert toasts == ["Copied"]
        else:
            encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
            assert writes == [f"\x1b]52;c;{encoded}\a"]
            assert toasts == []
            if outcome == "locked":
                assert sleeps == [0.015, 0.015]
            elif outcome == "write_error":
                assert sleeps == []


@pytest.mark.parametrize("platform,ssh", [("win32", "SSH_CONNECTION"), ("linux", "SSH_TTY"), ("darwin", "SSH_CONNECTION")])
async def test_ssh_copies_via_osc52_with_toast_without_local_clipboard(monkeypatch, tmp_path, platform, ssh):
    monkeypatch.setattr(selection_module, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(selection_module, "_copy_windows", lambda _: pytest.fail("local clipboard over SSH"))
    monkeypatch.setattr(selection_module, "_clipboard_command", lambda: pytest.fail("local clipboard over SSH"))

    async with mounted_osc52_app(tmp_path, monkeypatch) as (app, pilot, writes):
        monkeypatch.setenv(ssh, "remote")
        app.copy_to_clipboard("remote selection")
        await pilot.pause()
        encoded = base64.b64encode(b"remote selection").decode("ascii")
        assert writes == [f"\x1b]52;c;{encoded}\a"]
        assert app.clipboard == "remote selection"
        assert [str(toast.render()) for toast in app.query(Toast)] == ["Copied"]


@pytest.mark.parametrize("wsl,tools,fallback,command,encoding", [
    ("env", ["clip.exe", "wl-copy"], False, ["/bin/clip.exe"], "utf-16-le"),
    ("proc", [], True, ["/mnt/c/Windows/System32/clip.exe"], "utf-16-le"),
    ("", ["wl-copy", "xclip"], False, ["/bin/wl-copy"], "utf-8"),
    ("", ["xclip", "xsel"], False, ["/bin/xclip", "-selection", "clipboard"], "utf-8"),
    ("", ["xsel"], False, ["/bin/xsel", "--clipboard", "--input"], "utf-8"),
])
async def test_linux_clipboard_command_encoding_and_toast_behavior(
    monkeypatch, tmp_path, wsl, tools, fallback, command, encoding
):
    monkeypatch.setattr(selection_module, "sys", SimpleNamespace(platform="linux"))
    version = tmp_path / "version"
    version.write_text("Linux MiCroSoft WSL2" if wsl == "proc" else "Linux generic")
    clip = tmp_path / "clip.exe"
    if fallback:
        clip.touch()
    paths = {"/proc/version": version, "/mnt/c/Windows/System32/clip.exe": clip}
    monkeypatch.setattr(selection_module, "Path", paths.__getitem__)
    monkeypatch.setattr(selection_module.shutil, "which", lambda name: "/bin/" + name if name in tools else None)
    recorded = []

    def run(cmd, **kwargs):
        recorded.append((cmd, kwargs["input"], kwargs["timeout"], kwargs["check"], kwargs["stdout"], kwargs["stderr"]))

    monkeypatch.setattr(selection_module.subprocess, "run", run)
    text = "第一行\n第二行"
    async with mounted_osc52_app(tmp_path, monkeypatch) as (app, pilot, writes):
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        monkeypatch.setenv("DISPLAY", ":0")
        if wsl == "env":
            monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
        app.copy_to_clipboard(text)
        await pilot.pause()
        assert recorded == [(command, text.encode(encoding), 1, True, subprocess.DEVNULL, subprocess.DEVNULL)]
        assert app.clipboard == text
        assert writes == []
        assert [str(toast.render()) for toast in app.query(Toast)] == ["Copied"]


@pytest.mark.parametrize("wsl,available", [(False, True), (False, False), (True, True), (True, False)])
async def test_linux_clipboard_fallback_and_toast_behavior(monkeypatch, tmp_path, wsl, available):
    monkeypatch.setattr(selection_module, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(selection_module, "_is_wsl", lambda: wsl)
    monkeypatch.setattr(selection_module.shutil, "which", lambda name: name if available else None)
    monkeypatch.setattr(selection_module, "Path", lambda _: tmp_path / "absent")
    attempts = []

    def run(cmd, **_kwargs):
        attempts.append(cmd)
        raise subprocess.TimeoutExpired("clipboard", 1)

    monkeypatch.setattr(selection_module.subprocess, "run", run)
    async with mounted_osc52_app(tmp_path, monkeypatch) as (app, pilot, writes):
        monkeypatch.setenv("DISPLAY", ":0")
        app.copy_to_clipboard("fallback")
        await pilot.pause()
        assert len(attempts) == int(available)
        encoded = base64.b64encode(b"fallback").decode("ascii")
        assert writes == [f"\x1b]52;c;{encoded}\a"]
        assert app.clipboard == "fallback"
        assert [str(toast.render()) for toast in app.query(Toast)] == (
            ["Copied"] if (not wsl and not available) else []
        )


async def test_successful_copy_shows_brief_copied_notice_but_failure_does_not(monkeypatch, copied, make_app):

    app = make_app()
    async with app.run_test(notifications=True) as pilot:
        await pilot.pause()
        await app.transcript.add_notice("selected words")
        await pilot.pause()
        await pilot.double_click(app.transcript.query_one(".notice"), offset=(3, 0))
        await pilot.pause()
        notices = list(app.query(Toast))
        assert len(notices) == 1
        assert str(notices[0].render()) == "Copied"
        assert notices[0].region.y == app.query_one("#brand").region.y
        assert notices[0].region.height == 1
        assert notices[0].styles.background.hex == "#7C3AED"
        assert notices[0].styles.color.hex == "#FFFFFF"
        assert copied == ["selected words"]
        assert any("Copied" in strip.text for strip in app.screen._compositor.render_strips())
        await pilot.pause(1.3)
        assert not app.query(Toast)

        def failed(*_args, **_kwargs):
            raise OSError("clipboard unavailable")

        monkeypatch.setattr(selection_module.subprocess, "run", failed)
        app.copy_to_clipboard("not copied to system clipboard")
        app.copy_to_clipboard("")
        await pilot.pause()
        assert not app.query(Toast)


async def click_at(pilot, x, y):
    # Queue the release before Textual can reflow a detached click target.
    post_mouse(pilot.app, MouseDown, x, y)
    post_mouse(pilot.app, MouseUp, x, y)
    await pilot.pause()


async def finish_drag(pilot, x, y, *, delta_x, delta_y=0):
    post_mouse(pilot.app, MouseMove, x, y, delta_x=delta_x, delta_y=delta_y)
    post_mouse(pilot.app, MouseUp, x, y)
    await pilot.pause()


async def render_heading(pilot, transcript):
    message = AssistantMessage([TextContent("# Gold Standard\n\nBody")])
    await commit_message(transcript, message)
    await pilot.pause()
    body = transcript.query_one(AssistantView).body
    return body, body.query_one("MarkdownH1")


def _heading_span(heading) -> tuple[int, int]:
    """Return local x-coordinates spanning centered MarkdownH1 text."""
    text_len = len(str(heading.content))
    start = max(0, (heading.size.width - text_len) // 2)
    return start, min(heading.size.width - 1, start + max(0, text_len - 1))


async def test_mouse_down_on_detached_markdown_heading_does_not_crash(monkeypatch, copied, tmp_path):
    async with mounted_copy_app(tmp_path, (120, 30)) as (app, pilot, transcript):
        body, old_h1 = await render_heading(pilot, transcript)
        reg = old_h1.region
        hit_x, hit_y = reg.x + reg.width // 2, reg.y

        # Reproduce the exact Textual 8.2.8 race: remove() detaches the block inside
        # batch_update() before the compositor reflows, so raw hit-testing still finds
        # old_h1 with parent=None and returns (old_h1, Offset(0, 0)).
        with app.batch_update():
            await old_h1.remove()
            assert old_h1.parent is None
            assert app.screen._compositor.get_widget_and_offset_at(hit_x, hit_y) == (
                old_h1,
                Offset(0, 0),
            )
            old_h1.refresh()
            await click_at(pilot, hit_x, hit_y)
        assert not app.screen.selections and not app.screen.get_selected_text()
        assert not copied

        # Also verify an explicit stale compositor hit outside batch_update().
        await body.update("# Fresh Heading\n\nBody")
        await pilot.pause()
        fresh_h1 = body.query_one("MarkdownH1")
        fresh_reg = fresh_h1.region
        # Use a distinct coordinate so Textual does not chain with the prior click above.
        stale_x = fresh_reg.x + fresh_reg.width // 2 + 2
        with monkeypatch.context() as patch:
            patch.setattr(
                app.screen._compositor,
                "get_widget_and_offset_at",
                lambda _x, _y: (old_h1, Offset(0, 0)),
            )
            await click_at(pilot, stale_x, fresh_reg.y)
        assert not app.screen.selections and not app.screen.get_selected_text()
        assert not copied

        # Subsequent normal drag selection on the replacement heading still copies.
        start_x, end_x = _heading_span(fresh_h1)
        await pilot.mouse_down(fresh_h1, offset=(start_x, 0))
        await pilot.mouse_up(fresh_h1, offset=(end_x, 0))
        await pilot.pause()
        assert copied and "Fresh Heading" in copied[-1]


@pytest.mark.parametrize(
    "case",
    ["stale_move_target", "start_block_replaced", "detached_before_mouse_up", "detached_during_auto_scroll"],
)
async def test_drag_selection_cancels_when_widgets_detach_mid_gesture(copied, tmp_path, case):
    async with mounted_copy_app(tmp_path, (100, 30)) as (app, pilot, transcript):
        await commit_message(transcript, UserMessage("prompt words"))
        body, old_h1 = await render_heading(pilot, transcript)
        user_row = transcript.query_one(".user-message")
        h1_reg = old_h1.region
        start_off, end_off = _heading_span(old_h1)
        h1_start, h1_end = h1_reg.x + start_off, h1_reg.x + end_off

        if case == "stale_move_target":
            user_reg = user_row.region
            post_mouse(app, MouseDown, user_reg.x, user_reg.y)
            await pilot.pause()
            with app.batch_update():
                await old_h1.remove()
                await finish_drag(pilot, h1_end, h1_reg.y, delta_x=4, delta_y=1)
        elif case == "start_block_replaced":
            post_mouse(app, MouseDown, h1_start, h1_reg.y)
            await pilot.pause()
            assert body.is_attached
            await body.update("# Updated Heading\n\nBody")
            await pilot.pause()
            assert body.is_attached and not old_h1.is_attached
            new_h1 = body.query_one("MarkdownH1")
            new_reg = new_h1.region
            _, new_end_off = _heading_span(new_h1)
            await finish_drag(pilot, new_reg.x + new_end_off, new_reg.y, delta_x=8)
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
        assert not app.screen.selections
        assert not app.screen.get_selected_text()
        assert not copied


@pytest.mark.parametrize("same_final_text", [False, True])
async def test_streaming_markdown_replacement_during_drag_does_not_crash_or_copy_stale_text(
    copied, tmp_path, same_final_text
):
    async with mounted_copy_app(tmp_path, (100, 30)) as (app, pilot, transcript):
        initial_text = "# Gold Standard\n\nFirst chunk"
        first = AssistantMessage([TextContent(initial_text)])
        await deliver(transcript, "message_start", message=AssistantMessage())
        await stream_update(transcript, "text_delta", first)
        await pilot.pause()
        card = transcript.query_one(AssistantView)
        stream_row = card.events[0]
        await stream_row.flush_markdown()
        await pilot.pause()
        stream_h1 = stream_row.output.query_one("MarkdownH1")
        reg = stream_h1.region
        start_off, _ = _heading_span(stream_h1)

        post_mouse(app, MouseDown, reg.x + start_off, reg.y)
        await pilot.pause()
        final_text = initial_text if same_final_text else initial_text + "\n\nFinal chunk"
        final = AssistantMessage([TextContent(final_text)])
        await commit_message(transcript, final)
        await pilot.pause()
        assert not stream_row.display
        if not same_final_text:
            assert not stream_h1.is_attached

        final_h1 = card.body.query_one("MarkdownH1")
        final_reg = final_h1.region
        final_start, final_end = _heading_span(final_h1)
        await finish_drag(pilot, final_reg.x + final_end, final_reg.y, delta_x=12)
        assert not copied
        assert not app.screen.selections

        await pilot.mouse_down(final_h1, offset=(final_start, 0))
        await pilot.mouse_up(final_h1, offset=(final_end, 0))
        await pilot.pause()
        assert copied and "Gold Standard" in copied[-1]


async def test_drag_across_session_picker_open_and_close_cancels_gesture(run_app, copied):

    async with run_app(size=(100, 30)) as (app, pilot):
        await pilot.pause()
        default_screen = app.screen
        assert isinstance(default_screen, SelectionScreen)
        assert default_screen.id == "_default"

        _, h1 = await render_heading(pilot, app.transcript)
        reg = h1.region
        start_off, end_off = _heading_span(h1)

        post_mouse(app, MouseDown, reg.x + start_off, reg.y)
        post_mouse(app, MouseMove, reg.x + end_off, reg.y, delta_x=end_off - start_off)
        await pilot.pause()
        assert default_screen.get_selected_text()
        default_screen._start_auto_scroll(app.transcript, 1)
        assert default_screen._auto_select_scroll_timer is not None

        app.action_sessions()
        await wait_for(pilot, lambda: isinstance(app.screen, SessionPicker))
        picker = app.screen
        assert isinstance(picker, SelectionScreenMixin)
        await pilot.pause()
        assert default_screen._auto_select_scroll_timer is None
        assert not default_screen.selections and not default_screen.get_selected_text()

        # SessionPicker itself also guards stale detached hits.
        header = picker.query_one("#session-columns")
        header_reg = header.region
        with app.batch_update():
            await header.remove()
            await click_at(pilot, header_reg.x + 1, header_reg.y)
        assert not picker.selections and not picker.get_selected_text()

        await pilot.press("escape")
        await wait_for(pilot, lambda: app.screen is default_screen)
        await finish_drag(pilot, reg.x + end_off, reg.y, delta_x=2)
        assert not copied

        await pilot.mouse_down(h1, offset=(start_off, 0))
        await pilot.mouse_up(h1, offset=(end_off, 0))
        await pilot.pause()
        assert copied and "Gold Standard" in copied[-1]


@pytest.mark.pty
@pytest.mark.parametrize("sequence", [b"\x1b[13;2u", b"\n", b"\x1b[13;3u", b"\\\r"],
                         ids=["shift-enter", "ctrl-j", "alt-enter", "backslash-enter"])
def test_pty_modified_enter_sequence_inserts_newline_without_submitting(project, tmp_path, sequence):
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
    with PtyClient(project, tmp_path / "shift-enter-home", [sys.executable, "-c", script]) as terminal:
        terminal.wait_for(lambda data: b"No-Limit" in data)
        start = terminal.send(b"first" + sequence + b"second")
        terminal.wait_for(lambda data: "first" in plain(data) and "second" in plain(data), start=start)
        terminal.pump(0.15)
        assert not captured.exists()
        terminal.send(b"\r")
        terminal.wait_for(lambda data: "Received input 1" in plain(data), start=start)
        assert [json.loads(line) for line in captured.read_text().splitlines()] == ["first\nsecond"]
        terminal.wait_for(lambda data: "Worked for" in plain(data), start=start)
        terminal.send_and_expect(b"plain enter\r", "Received input 2")
        assert [json.loads(line) for line in captured.read_text().splitlines()] == [
            "first\nsecond",
            "plain enter",
        ]
        terminal.exit_cleanly()
