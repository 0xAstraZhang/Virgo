"""Plain-console output and login forms, driven through an actual terminal without credentials."""

from __future__ import annotations

import json
import queue
import signal
import sys
import threading

import pytest

from virgo.agent.types import ToolResult
from virgo.ai.types import TextContent

from tests.support.terminal import PtyClient, plain, termios

LOGIN_SCRIPT = """
from virgo.cli.console import ConsoleBroker, TerminalUI
from virgo.cli.repl import run_repl
from virgo.harness.session import AgentSession

broker = ConsoleBroker()
ui = TerminalUI(broker)
session = AgentSession(ui=ui, model='faux/demo', session=None, extensions=False)

def login(session, args):
    method = ui.select('Connection method', ['Auth', 'API'])
    if method is None:
        ui.print('Login cancelled.')
        return
    secret = ui.input('Secret key', password=True)
    if secret is None:
        ui.print('Login cancelled.')
        return
    model = ui.input('Default model', default='demo-model')
    if model is None:
        ui.print('Login cancelled.')
        return
    ui.print(f'Configured {method} / {model}; key length={len(secret)}')

session.commands._cmds['login'].fn = login  # Replace the test fixture callback, not registration.
run_repl(session, ui, broker)
"""


def assert_terminal_restored(restored: list, original: list) -> None:
    # macOS marks buffered input for redisplay after SIGINT. PENDIN is kernel
    # bookkeeping that may remain after restoring the echo and canonical modes.
    for attributes in (restored, original):
        attributes[3] &= ~getattr(termios, "PENDIN", 0)
    assert restored == original


def begin_login(terminal: PtyClient) -> None:
    start = len(terminal.output)
    terminal.send(b"/login\r")
    terminal.wait_for(lambda data: "Connection method" in plain(data), start=start)
    assert termios.tcgetattr(terminal.slave)[3] & termios.ECHO
    terminal.send(b"2\r")
    terminal.wait_for(lambda data: "Secret key" in plain(data), start=start)
    assert not termios.tcgetattr(terminal.slave)[3] & termios.ECHO


def finish_login(terminal: PtyClient, secret: bytes) -> None:
    start = len(terminal.output)
    terminal.send(secret + b"\r")
    terminal.wait_for(lambda data: "Default model [demo-model]" in plain(data), start=start)
    assert termios.tcgetattr(terminal.slave)[3] & termios.ECHO
    terminal.send(b"\r")
    terminal.wait_for(
        lambda data: f"Configured API / demo-model; key length={len(secret)}" in plain(data), start=start
    )


@pytest.mark.pty
def test_plain_forms_hide_password_keep_defaults_and_exclude_answers_from_history(project, tmp_path):
    home = tmp_path / "plain-auth-home"
    secret = b"sk-private-key-123"
    with PtyClient(project, home, [sys.executable, "-c", LOGIN_SCRIPT]) as terminal:
        terminal.wait_for(lambda data: " /help for commands" in plain(data))
        begin_login(terminal)
        finish_login(terminal, secret)

        start = len(terminal.output)
        terminal.send(b"normal chat after login\r")
        terminal.wait_for(lambda data: "(faux) You said: normal chat after login" in plain(data), start=start)
        terminal.send(b"/exit\r")
        assert terminal.finish() == 0
        restored, original = termios.tcgetattr(terminal.slave), terminal.before
        assert secret not in terminal.output

    history = (home / "history").read_text().replace(r"\040", " ")  # macOS libedit escapes spaces.
    assert "normal chat after login" in history
    assert "/login" in history
    assert secret.decode() not in history
    assert "demo-model" not in history
    assert "2" not in history.splitlines()
    assert_terminal_restored(restored, original)


@pytest.mark.pty
def test_plain_password_cancel_restores_terminal_and_allows_another_login(project, tmp_path):
    home = tmp_path / "plain-cancel-home"
    abandoned = b"unfinished-private-key"
    secret = b"replacement-private-key"
    with PtyClient(project, home, [sys.executable, "-c", LOGIN_SCRIPT]) as terminal:
        terminal.wait_for(lambda data: " /help for commands" in plain(data))
        begin_login(terminal)
        terminal.send(abandoned)
        terminal.pump(0.1)
        start = len(terminal.output)
        terminal.process.send_signal(signal.SIGINT)
        terminal.wait_for(lambda data: "Login cancelled." in plain(data), start=start)

        begin_login(terminal)
        finish_login(terminal, secret)
        terminal.send(b"/exit\r")
        assert terminal.finish() == 0
        restored, original = termios.tcgetattr(terminal.slave), terminal.before
        assert abandoned not in terminal.output
        assert secret not in terminal.output

    history = (home / "history").read_text()
    assert abandoned.decode() not in history
    assert secret.decode() not in history
    assert_terminal_restored(restored, original)


@pytest.mark.pty
@pytest.mark.parametrize("partial", [b"", b"abandoned"])
def test_cancel_borrowed_terminal_read_before_submit_preserves_next_command(project, tmp_path, partial):
    script = """
import threading
from virgo.cli.console import ConsoleBroker, TerminalUI
from virgo.cli.repl import run_repl
from virgo.harness.session import AgentSession

started = threading.Event()
class SteeringBroker(ConsoleBroker):
    def _read_terminal_answer(self, waiting, ready, password, idle_prompt=None):
        if idle_prompt is not None:
            started.set()
        return super()._read_terminal_answer(waiting, ready, password, idle_prompt)

broker = SteeringBroker()
ui = TerminalUI(broker)
session = AgentSession(ui=ui, model='faux/demo', session=None, extensions=False)
def question(session, args):
    broker.resume_reading()
    assert started.wait(5)
    assert ui.input('Borrowed form') is None
    ui.print('Form cancelled')
session.commands.register('question', question)
run_repl(session, ui, broker)
"""
    with PtyClient(project, tmp_path / "borrowed-home", [sys.executable, "-c", script]) as terminal:
        terminal.wait_for(lambda data: " /help for commands" in plain(data))
        terminal.send(b"/question\r")
        terminal.wait_for(lambda data: "Borrowed form" in plain(data))
        if partial:
            terminal.send(partial)
            terminal.wait_for(lambda data: partial in data)
        terminal.process.send_signal(signal.SIGINT)
        terminal.wait_for(lambda data: "Form cancelled" in plain(data))
        terminal.send(b"fresh command\r")
        terminal.wait_for(lambda data: "(faux) You said: fresh command" in plain(data))
        terminal.send(b"/exit\r")
        assert terminal.finish() == 0
        assert_terminal_restored(termios.tcgetattr(terminal.slave), terminal.before)


@pytest.mark.pty
def test_form_cancel_during_idle_read_explains_handoff_to_hidden_form(project, tmp_path):
    script = """
import builtins
import threading
from virgo.cli.console import ConsoleBroker, TerminalUI
from virgo.harness.ui import TIMED_OUT

broker = ConsoleBroker()
ui = TerminalUI(broker)
began = threading.Event()
readline = builtins.input
def idle_input():
    began.set()
    return readline()
builtins.input = idle_input
broker.start_reader()
try:
    ui.prompt()
    assert began.wait(5)
    assert ui.input('Wakeup question', timeout=0.1) is TIMED_OUT
    assert ui.input('Replacement password', password=True) == 'secret'
    ui.print('Replacement accepted')
finally:
    broker.close()
"""
    with PtyClient(project, tmp_path / "wake-home", [sys.executable, "-c", script]) as terminal:
        terminal.wait_for(lambda data: "Press Enter to discard the pending input line" in plain(data))
        assert "Replacement password" not in plain(terminal.output)
        terminal.send(b"\r")
        terminal.wait_for(lambda data: "Replacement password" in plain(data))
        assert not termios.tcgetattr(terminal.slave)[3] & termios.ECHO
        terminal.send(b"secret\r")
        terminal.wait_for(lambda data: "Replacement accepted" in plain(data))
        assert terminal.finish() == 0
        assert b"secret" not in terminal.output
        assert_terminal_restored(termios.tcgetattr(terminal.slave), terminal.before)


@pytest.mark.parametrize(("borrow_read", "pause_in_input"), [(False, False), (True, False), (True, True)])
def test_cancelled_answer_cannot_reach_the_next_form_or_command(monkeypatch, borrow_read, pause_in_input):
    from virgo.cli.console import ConsoleBroker

    broker = ConsoleBroker()
    lines = queue.Queue()
    reading, delivery, release = (threading.Event() for _ in range(3))
    first_shown, next_requested, next_shown = (threading.Event() for _ in range(3))
    answers = []

    def read_line():
        reading.set()
        line = lines.get(timeout=5)
        if line is None:
            raise EOFError
        if pause_in_input and line == "abandoned":
            at_delivery()
        return line

    def at_delivery():
        delivery.set()
        assert release.wait(5)

    def show_next(_):
        next_requested.set()
        next_shown.set()

    def ask_next():
        answers.append(broker.read_value("Next", show_next))

    monkeypatch.setattr("builtins.input", read_line)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    if not pause_in_input:
        broker.on_line = at_delivery
    first = threading.Thread(target=lambda: answers.append(broker.read_value("First", lambda _: first_shown.set())))
    second = threading.Thread(target=ask_next)
    broker.start_reader()
    try:
        if borrow_read:
            broker.resume_reading()
            assert reading.wait(3)
        first.start()
        assert first_shown.wait(3)
        lines.put("abandoned")
        assert delivery.wait(3)
        broker.cancel_pending()
        first.join(3)
        assert answers == [None]

        resume = broker.resume_reading

        def request_next_read():
            next_requested.set()
            resume()

        monkeypatch.setattr(broker, "resume_reading", request_next_read)
        second.start()
        assert next_requested.wait(3)
        release.set()
        assert next_shown.wait(3)
        lines.put("replacement")
        second.join(3)
        assert answers == [None, "replacement"]

        broker.resume_reading()
        lines.put("ordinary")
        assert broker.events.get(timeout=3) == ("line", "ordinary")
    finally:
        release.set()
        lines.put(None)
        broker.close()
        for worker in (first, second):
            if worker.ident is not None:
                worker.join(3)


def test_answer_delivered_before_cancel_is_returned_once(monkeypatch):
    from virgo.cli.console import ConsoleBroker

    broker = ConsoleBroker()
    lines = queue.Queue()
    shown, delivered, release = (threading.Event() for _ in range(3))
    wait = broker._wait_for_answer

    def wait_after_delivery(event, timeout):
        answered = wait(event, timeout)
        delivered.set()
        assert release.wait(5)
        return answered

    monkeypatch.setattr(broker, "_wait_for_answer", wait_after_delivery)
    monkeypatch.setattr("builtins.input", lambda: lines.get(timeout=5))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    answers = []
    worker = threading.Thread(target=lambda: answers.append(broker.read_value("Form", lambda _: shown.set())))
    broker.start_reader()
    worker.start()
    try:
        assert shown.wait(3)
        lines.put("answer")
        assert delivered.wait(3)
        broker.cancel_pending()
        release.set()
        worker.join(3)
        assert answers == ["answer"]
        broker.resume_reading()
        lines.put("ordinary")
        assert broker.events.get(timeout=3) == ("line", "ordinary")
    finally:
        release.set()
        broker.close()
        worker.join(3)


def test_print_mode_json_lines_stay_whole_across_threads(monkeypatch):
    from virgo.agent.types import AgentEvent
    from virgo.cli.console import PrintUI

    class SlowStdout:
        """Writes each record in two halves and, between them, waits for a second writer to arrive.

        Without serialisation the second thread's half lands inside the first record every time;
        with it the second writer cannot enter, so the wait times out and the record stays whole.
        """

        def __init__(self):
            self.parts: list[str] = []
            self.arrived = threading.Semaphore(0)

        def write(self, text: str) -> int:
            half = len(text) // 2
            self.parts.append(text[:half])
            self.arrived.release()  # signal only once our first half is down
            if self.arrived.acquire(timeout=0.3):  # our own release, consumed once
                self.arrived.acquire(timeout=0.3)  # the other writer's arrival, if it can get in
            self.parts.append(text[half:])
            return len(text)

        def flush(self) -> None:
            pass

    out = SlowStdout()
    monkeypatch.setattr(sys, "stdout", out)
    ui = PrintUI(json_mode=True)

    def emit(tag: str):
        result = ToolResult([TextContent(tag * 4000)])
        ui.on_event(AgentEvent("tool_execution_end", "worker", tool_call_id="c", tool_name="t", result=result))

    threads = [threading.Thread(target=emit, args=(tag,)) for tag in "ab"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    lines = "".join(out.parts).splitlines()
    assert sorted(json.loads(line)["result"] for line in lines) == ["a" * 4000, "b" * 4000]


def test_plain_question_timeout_can_be_cancelled_without_answering(monkeypatch):
    from virgo.cli.console import ConsoleBroker, TerminalUI
    from virgo.harness.ui import TIMED_OUT

    broker = ConsoleBroker()
    lines = queue.Queue()
    reading = threading.Event()

    def read_line():
        reading.set()
        line = lines.get(timeout=5)
        if line is None:
            raise EOFError
        return line

    monkeypatch.setattr("builtins.input", read_line)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    broker.start_reader()
    broker.resume_reading()
    assert reading.wait(3)
    ui = TerminalUI(broker)
    shown = threading.Event()
    monkeypatch.setattr(ui, "write", lambda *args: shown.set())
    results = []
    worker = threading.Thread(target=lambda: results.append(ui.input("Where?", timeout=0.2)))
    worker.start()
    try:
        assert shown.wait(3)
        ui.cancel_input_timeouts()
        worker.join(0.4)
        assert worker.is_alive() and results == []
        reading.clear()
        lines.put("staging")
        worker.join(3)
        assert not worker.is_alive() and results == ["staging"]
        # Cancelling one form's deadline does not disable timeouts on future forms.
        assert reading.wait(3)
        assert ui.input("Next?", timeout=0.01) is TIMED_OUT
    finally:
        lines.put(None)
        broker.close()
        worker.join(3)


def test_plain_search_pause_shows_how_to_resume(make_session, capsys):
    from virgo.ai.providers import faux
    from virgo.cli.console import TerminalUI

    from tests.support.harness import ScriptedBroker

    replies = [faux.reply(stop_reason="pause_turn") for _ in range(4)]
    session = make_session(*replies, ui=TerminalUI(ScriptedBroker()))
    session.prompt("Research this")
    assert len(faux.CALLS["test"]) == 4
    assert capsys.readouterr().out.count("Send another message to resume") == 1


def test_native_fetch_event_renders_on_plain_console_and_json(capsys):
    from virgo.agent.types import AgentEvent
    from virgo.ai.stream import StreamEvent
    from virgo.ai.types import AssistantMessage, RawContent
    from virgo.cli.console import PrintUI, TerminalUI

    from tests.support.harness import ScriptedBroker

    block = RawContent(
        "openai-responses",
        {"type": "web_search_call", "id": "read", "status": "completed",
         "action": {"type": "open_page", "url": "https://example.com/page"}},
    )
    event = AgentEvent("message_update", stream_event=StreamEvent("native_tool_end", AssistantMessage([block]), 0))
    TerminalUI(ScriptedBroker()).on_event(event)
    plain_out = capsys.readouterr().out
    assert "web_fetch" in plain_out and "https://example.com/page" in plain_out

    PrintUI(json_mode=True).on_event(event)
    data = json.loads(capsys.readouterr().out)
    assert data["native"]["name"] == "web_fetch"
    assert data["native"]["status"] == "completed"
    assert data["native"]["args"]["url"] == "https://example.com/page"
