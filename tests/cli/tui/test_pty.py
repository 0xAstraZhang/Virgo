"""Drive the installed fullscreen CLI through a real, isolated pseudo terminal.

Unlike Pilot tests these exercise the terminal driver, paste decoder, resize
signals, and terminal restoration. No user Terminal window is opened or changed.
"""

from __future__ import annotations

import json
import re
import struct
import sys
import time

import pytest

from tests.support.http import bypass_proxies, fake_api
from tests.support.sdk_streams import PARTIAL, POST_PATH, PROVIDERS, RECOVERED, cli_args, text_reply
from tests.support.terminal import ENTER_SCREEN, PtyClient, fcntl, plain, termios

pytestmark = pytest.mark.pty


@pytest.mark.parametrize("draft", ["", "unfinished draft "])
def test_fullscreen_pty_history_round_trip_past_slash_command(project, tmp_path, draft):
    home = tmp_path / "pty-history-home"
    home.mkdir()
    entries = ["older input", "/login", "newer input"]
    (home / "tui-history.jsonl").write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8"
    )
    with PtyClient(project, home) as terminal:
        terminal.wait_for(lambda data: ENTER_SCREEN in data and b"No-Limit" in data)
        if draft:
            terminal.send_and_expect(draft.encode(), draft)
        # Both directions must cross a slash command without its menu stealing arrows.
        for key, expected in [
            (b"\x1b[A", "newer input"),
            (b"\x1b[A", "/login"),
            (b"\x1b[A", "older input"),
            (b"\x1b[B", "/login"),
            (b"\x1b[B", "newer input"),
        ]:
            terminal.send_and_expect(key, expected)
        terminal.send(b"\x1b[B")
        terminal.pump(0.2)
        # Submitting a suffix proves we restored exactly the draft (including blank).
        terminal.send_and_expect(b"history-sentinel\r", f"(faux) You said: {draft}history-sentinel")
        terminal.exit_cleanly()


def test_fullscreen_pty_paste_resize_and_clean_exit(project, tmp_path):
    with PtyClient(project, tmp_path / "pty-home") as terminal:
        terminal.wait_for(lambda data: ENTER_SCREEN in data and b"No-Limit" in data)
        assert b"\x1b[?2004h" in terminal.output
        assert b"V_" in terminal.output
        assert not termios.tcgetattr(terminal.slave)[3] & termios.ICANON
        assert not termios.tcgetattr(terminal.slave)[3] & termios.ECHO
        assert re.search(rb"\x1b\[24;\d+H", terminal.output)

        for mode in ("Read-Only", "Workspace-Edit", "No-Limit"):
            painted = terminal.send_and_expect(b"\x1b[Z", mode)
            assert "Permission modes" not in plain(painted)

        # A single bracketed paste contains a newline but must remain in the editor.
        terminal.send_and_expect(
            b"\x1b[200~" + "你好，Virgo\nsecond line".encode() + b"\x1b[201~", "你好，Virgo", "second line"
        )
        terminal.pump(0.2)
        assert "(faux)" not in plain(bytes(terminal.output))

        response = terminal.send_and_expect(b"\r", "(faux) You said:")
        assert "你好，Virgo" in plain(response)
        assert "second line" in plain(response)

        # Resize the actual PTY and deliver the OS signal, rather than changing a test-only size.
        before_resize = len(terminal.output)
        terminal.resize(120, 40)
        terminal.wait_for(lambda data: bool(re.search(rb"\x1b\[40;\d+H", data)), start=before_resize)
        assert struct.unpack("HHHH", fcntl.ioctl(terminal.slave, termios.TIOCGWINSZ, b"\0" * 8))[:2] == (
            40,
            120,
        )

        terminal.exit_cleanly()
        assert not list((tmp_path / "pty-home").glob("sessions/**/*.jsonl"))


def test_fullscreen_pty_exception_restores_terminal(project, tmp_path):
    # Raise from an actual Textual callback after the terminal driver has entered
    # fullscreen mode. Keep the real CLI, App.run(), and run_fullscreen finally.
    script = """
from virgo.cli.main import main
from virgo.cli.tui.app import VirgoApp

original_mount = VirgoApp.on_mount

def fail():
    raise RuntimeError('intentional-pty-render-failure')

def mount(self):
    original_mount(self)
    self.set_timer(0.15, fail)

VirgoApp.on_mount = mount
raise SystemExit(main(['--ui', 'fullscreen', '--no-extensions', '--no-session', '--permission', 'no-limit', '--model', 'faux/demo']))
"""
    with PtyClient(project, tmp_path / "pty-error-home", [sys.executable, "-c", script]) as terminal:
        terminal.wait_for(lambda data: ENTER_SCREEN in data)
        assert terminal.finish() != 0
        assert "intentional-pty-render-failure" in plain(bytes(terminal.output))
        terminal.assert_restored()


def test_fullscreen_pty_animates_while_waiting_and_keeps_elapsed_summary(project, tmp_path):
    script = """
from virgo.ai.providers import faux
from virgo.cli.main import main

faux.script('activity', faux.reply('Finished waiting.', delay=1.6))
raise SystemExit(main(['--ui', 'fullscreen', '--no-extensions', '--no-session', '--permission', 'no-limit',
                      '--model', 'faux/activity', '--effort', 'high', 'hello']))
"""
    with PtyClient(project, tmp_path / "pty-activity-home", [sys.executable, "-c", script]) as terminal:
        terminal.wait_for(lambda data: "Thinking…" in plain(data))
        output = terminal.wait_for(lambda data: "Worked for" in plain(data))
        text = plain(output)
        assert "thinking with " not in text
        assert "(1s" in text
        assert len(set(text) & set("✢✳✶✻✽")) >= 2
        assert "Finished waiting." in text
        assert re.search(r"Worked for \d+s · done \d\d:\d\d", text)
        terminal.exit_cleanly()


def test_fullscreen_pty_session_browser_and_empty_session_cleanup(project, tmp_path, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    home = tmp_path / "pty-session-home"
    argv = [sys.executable, "-m", "virgo", "--ui", "fullscreen", "--no-extensions",
            "--permission", "no-limit", "--model", "faux/demo"]
    with PtyClient(project, home, argv) as terminal:
        terminal.wait_for(lambda data: ENTER_SCREEN in data and b"No-Limit" in data)
        browser = terminal.send_and_expect(b"/sessions\r", "G Ungroup", "Untitled session")
        text = plain(browser)
        assert "Sessions" not in text and "Group:" not in text and "All 1" not in text
        # The initial input submission can repaint the editor border before the modal.
        assert "─" not in text[text.index("Session ") :]
        assert "Esc Back" in text and "↑/↓ Select" in text and "Enter Open" in text
        assert "N New session" in text and "Ctrl+X Move to trash" in text
        assert b"38;2;37;99;235" in browser  # Workspace path is blue (#2563EB).
        terminal.send_and_expect(b"g", "G Group by workspace")

        terminal.send_and_expect(b"n", "No-Limit")
        terminal.send_and_expect(b"/model faux/demo\r", "model: faux/demo")
        terminal.wait_for(lambda _: bool(list(home.glob("sessions/**/*.jsonl"))))
        paths = list(home.glob("sessions/**/*.jsonl"))
        assert any('"type": "model_change"' in path.read_text() for path in paths)

        terminal.exit_cleanly(b"/exit\r")
        assert not list(home.glob("sessions/**/*.jsonl"))

    with PtyClient(project, home, argv) as terminal:
        terminal.wait_for(lambda data: ENTER_SCREEN in data and b"No-Limit" in data)
        terminal.send_and_expect(b"/sessions\r", "G Group by workspace")
        terminal.exit_cleanly()


def test_fullscreen_pty_new_session_while_first_reply_is_running(project, tmp_path):
    home = tmp_path / "pty-concurrent-home"
    script = """
from pathlib import Path
from virgo.ai.providers import faux
from virgo.cli.main import main
from virgo.cli.tui.app import VirgoApp

change_conversation = VirgoApp.change_conversation

async def observe_switch(self, *args, **kwargs):
    previous = self.session
    await change_conversation(self, *args, **kwargs)
    if self.session is not previous:
        Path('conversation-ready').write_text(self.session.store.id)

VirgoApp.change_conversation = observe_switch
faux.script('concurrent', faux.reply('old-terminal-answer', delay=30), faux.reply('new-terminal-answer'))
raise SystemExit(main(['--ui', 'fullscreen', '--no-extensions', '--permission', 'no-limit', '--model', 'faux/concurrent', 'old-terminal-question']))
"""
    with PtyClient(project, home, [sys.executable, "-c", script]) as terminal:
        terminal.wait_for(lambda data: ENTER_SCREEN in data and "Thinking" in plain(data))
        terminal.send_and_expect(b"\x12", "Session", "Updated", "Running")
        before_new = terminal.send(b"n")
        # Dismissing the picker repaints the old status before asynchronous
        # construction finishes. Observe completion without changing its timing.
        terminal.wait_for(
            lambda data: (project / "conversation-ready").exists() and "No-Limit" in plain(data),
            start=before_new,
        )
        terminal.send_and_expect(b"new-terminal-question\r", "new-terminal-answer")
        assert "old-terminal-answer" not in plain(bytes(terminal.output))
        terminal.send_and_expect(b"\x12", "old-terminal-question", "Running")
        terminal.exit_cleanly()
        files = list(home.glob("sessions/**/*.jsonl"))
        assert len(files) == 2
        texts = [path.read_text(encoding="utf-8") for path in files]
        old = next(text for text in texts if 'old-terminal-question' in text)
        new = next(text for text in texts if 'new-terminal-question' in text)
        assert 'new-terminal-answer' in new and 'old-terminal-question' not in new
        assert 'new-terminal-question' not in old and 'new-terminal-answer' not in old


# Only the steering case widens the interval between provider teardown and session
# queue handback. Release the real Agent.prompt caller once Session.steer accepted
# the bytes from the PTY, so a fast cancel cannot turn this into an idle submit.
STEERING_GATE = """
from pathlib import Path
from threading import Event
from virgo.agent.agent import Agent
from virgo.harness.session import AgentSession

accepted = Event()
prompt, steer = Agent.prompt, AgentSession.steer

def hold_handback(self, messages):
    prompt(self, messages)
    if self.signal.is_set():
        assert accepted.wait(4), "no input submitted while cancelling"

def observe_steer(self, text):
    queued = steer(self, text)
    if queued:
        Path("accepted-steering").write_text(text)
        accepted.set()
    return queued

Agent.prompt, AgentSession.steer = hold_handback, observe_steer
"""


# Keep every SDK on the real terminal; Esc and Ctrl+C share the controller's abort path.
@pytest.mark.parametrize(("provider", "key", "submit_while_cancelling"), [
    *[pytest.param(p, b"\x1b", False, id=f"{p}-esc") for p in PROVIDERS],
    pytest.param("openai", b"\x03", False, id="openai-ctrl-c"),
    pytest.param("openai", b"\x03", True, id="queued-while-cancelling"),
])
def test_fullscreen_pty_cancel_stalled_sdk_stream(project, tmp_path, monkeypatch, provider, key, submit_while_cancelling):
    bypass_proxies(monkeypatch)
    home = tmp_path / "pty-sdk"
    prefix, _ = text_reply(provider, PARTIAL)
    with fake_api(stall=True, stall_at="delta", prefix=prefix) as server:
        args = cli_args(home, provider, server["url"])
        # Isolate model discovery from user-configured account environment variables.
        script = """
from virgo.harness import preferences
preferences.start_model_refresh = lambda session: session.models.refresh_done.set()
"""
        if submit_while_cancelling:
            script += STEERING_GATE
        script += "\nfrom virgo.cli.main import main\nraise SystemExit(main())"
        argv = [sys.executable, "-c", script, *args[3:], "--ui", "fullscreen", "First prompt"]
        with PtyClient(project, home, argv) as terminal:
            terminal.wait_for(lambda data: ENTER_SCREEN in data and PARTIAL in plain(data))
            assert server["started"].is_set()
            server.update(stall=False, body=b"".join(text_reply(provider, RECOVERED)))
            start = len(terminal.output)
            deadline = time.monotonic() + 2
            terminal.send(key)
            if submit_while_cancelling:
                terminal.wait_for(lambda data: "Interrupted." in plain(data), start=start,
                                  timeout=max(0, deadline - time.monotonic()))
                terminal.send(b"Say hello\r")
            # This summary is rendered only when RunController consumes the worker's
            # done update. The immediate "Interrupted." notice is insufficient.
            terminal.wait_for(lambda data: "Interrupted after" in plain(data) and server["peer_closed"].is_set(),
                              start=start, timeout=max(0, deadline - time.monotonic()))
            assert time.monotonic() < deadline and terminal.process.poll() is None
            assert not server["expired"].is_set()
            if submit_while_cancelling:
                assert (project / "accepted-steering").read_text() == "Say hello"
            else:
                assert len(server["requests"]) == 1
                terminal.send(b"Say hello\r")
            terminal.wait_for(lambda data: RECOVERED in plain(data), start=start)
            before_exit = time.monotonic()
            terminal.send(b"\x04")
            assert terminal.finish(timeout=2) == 0
            assert time.monotonic() - before_exit < 2
            terminal.assert_restored()
            assert "A worker is still stopping" not in plain(bytes(terminal.output))
        assert [r["path"].split("?")[0] for r in server["requests"]] == [POST_PATH[provider]] * 2
        wire = server["requests"][1]["json"]
        turn = (wire["input"] if provider == "responses" else wire["messages"])[-1]
        assert turn["role"] == "user" and "Say hello" in json.dumps(turn["content"])
