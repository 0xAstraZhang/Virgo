"""Terminal I/O: one stdin reader thread, an event queue, and a streaming renderer.

Lines typed by the user are routed: pending permission question -> answer; otherwise they are
queued for the REPL (which turns them into prompts, or steering messages while the agent works).
"""

from __future__ import annotations

import json
import os
import queue
import select
import shutil
import sys
import threading
import time
from contextlib import contextmanager

from ..agent.types import AgentEvent
from ..ai.types import AssistantMessage
from ..ai.web import native_event
from ..diagnostics import sanitize
from ..harness.ui import TIMED_OUT, UI

STYLES = {
    "dim": "\033[2m",
    "error": "\033[31m",
    "warn": "\033[33m",
    "agent": "\033[36m",
    "tool": "\033[35m",
    "ok": "\033[32m",
    "bold": "\033[1m",
}
RESET = "\033[0m"
PROMPT = "› "


def _color() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None and os.environ.get("TERM") != "dumb"


class ConsoleBroker:
    def __init__(self):
        self.events: queue.Queue = queue.Queue()
        self._ask_lock = threading.Lock()
        self._waiting: threading.Event | None = None
        self._answer = ""
        self._password = False
        self._read_ready = threading.Event()
        self._reading = False
        self._read_owner: threading.Event | None = None
        self._steering_stop: threading.Event | None = None
        self._idle_prompt = threading.Event()
        self._state_lock = threading.Lock()
        self._cancelled = False
        self._input_timeout_cancelled = False
        self._prompt_ready: threading.Event | None = None
        self._read_complete: threading.Event | None = None
        self._reader: threading.Thread | None = None
        self._terminal_state = None
        self.closed = False
        self.on_line = lambda: None  # the user's Enter moved the cursor to a fresh line
        self.on_pending_line = lambda: None

    def push(self, *item) -> None:
        self.events.put(item)

    def start_reader(self) -> None:
        terminal = sys.stdin.isatty()
        if os.name == "posix" and terminal:
            import termios

            self._terminal_state = (sys.stdin.fileno(), termios.tcgetattr(sys.stdin.fileno()))

        def read():
            while True:
                self._read_ready.wait()
                self._read_ready.clear()
                with self._state_lock:
                    if self.closed:
                        return
                    waiting = self._waiting
                    password = self._password
                    ready = self._prompt_ready
                    idle = self._idle_prompt.is_set()
                    self._idle_prompt.clear()
                    steering = threading.Event() if terminal and waiting is None and not idle else None
                    self._steering_stop = steering
                    self._read_owner = waiting
                    self._reading = True
                try:
                    if waiting is not None and terminal:
                        line = self._read_terminal_answer(waiting, ready, password)
                    elif steering is not None:
                        line = self._read_terminal_answer(steering, None, False, self._idle_prompt)
                    else:
                        if ready is not None:
                            ready.set()
                        line = input()
                except EOFError:
                    self.closed = True
                    self.cancel_pending()
                    self.push("eof")
                    return
                except Exception:  # noqa: BLE001
                    self.cancel_pending()
                    self.resume_reading()
                    continue
                finally:
                    with self._state_lock:
                        recipient = self._read_owner
                        if recipient is not None and recipient is self._waiting:
                            self._read_complete.set()
                        self._read_owner = self._steering_stop = None
                        self._reading = False
                if line is None:
                    continue
                self.on_line()
                if recipient is not None:
                    with self._state_lock:
                        if self._waiting is recipient and not recipient.is_set():
                            self._answer = line
                            recipient.set()
                else:
                    try:
                        import readline

                        if line.strip():
                            readline.add_history(line)
                    except ImportError:
                        pass
                    self.push("line", line)

        self._reader = threading.Thread(target=read, daemon=True, name="virgo-stdin")
        self._reader.start()

    def resume_reading(self) -> None:
        self._read_ready.set()

    def resume_prompt(self) -> None:
        with self._state_lock:
            if self._waiting is None:
                self._idle_prompt.set()
            self.resume_reading()

    def cancel_pending(self) -> None:
        with self._state_lock:
            if self._waiting is not None and not self._waiting.is_set():
                self._cancelled = True
                self._waiting.set()
            if self._prompt_ready is not None:
                self._prompt_ready.set()

    def close(self) -> None:
        with self._state_lock:
            self.closed = True
            if self._steering_stop is not None:
                self._steering_stop.set()
        self.cancel_pending()
        self.resume_reading()
        if self._reader is not None:
            self._reader.join(timeout=0.2)
        if self._terminal_state is not None:
            import termios

            fd, original = self._terminal_state
            termios.tcsetattr(fd, termios.TCSANOW, original)

    def _read_terminal_answer(
        self, waiting: threading.Event, ready: threading.Event | None, password: bool,
        idle_prompt: threading.Event | None = None,
    ) -> str | None:
        """Read forms on the single reader thread, with cancellable hidden input."""
        if os.name == "nt":
            from .windows_console import read_answer

            return read_answer(waiting, ready, password=password, idle_prompt=idle_prompt)

        import termios

        fd = sys.stdin.fileno()
        original = termios.tcgetattr(fd)
        if password:
            hidden = list(original)
            hidden[3] &= ~termios.ECHO
            termios.tcsetattr(fd, termios.TCSANOW, hidden)
        if ready is not None:
            ready.set()
        value = bytearray()
        try:
            while not waiting.is_set() and not self.closed:
                if idle_prompt is not None and idle_prompt.is_set() and not value:
                    return None  # Leave any canonical typeahead for the idle readline prompt.
                if not select.select([fd], [], [], 0.05)[0]:
                    continue
                char = os.read(fd, 1)
                if not char:
                    raise EOFError
                if char in (b"\n", b"\r"):
                    return value.decode(sys.stdin.encoding or "utf-8")
                value.extend(char)
            termios.tcflush(fd, termios.TCIFLUSH)
            return None
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, original)
            if password:
                sys.stdout.write("\n")
                sys.stdout.flush()

    def read_value(
        self, question: str, write, *, password: bool = False, timeout: float | None = None
    ) -> str | None:
        with self._ask_lock:
            with self._state_lock:
                if self.closed:
                    return None
                if password and self._reading:
                    if self._steering_stop is not None:
                        self._steering_stop.set()  # Start a fresh read with echo disabled.
                    elif self._read_owner is None:
                        raise RuntimeError("A password prompt requires the current terminal read to finish")
                # A physical read can belong to only one form, even if that form
                # was cancelled before the input source returned its line.
                handing_off = self._steering_stop is not None and self._idle_prompt.is_set()
                borrowed = self._reading and self._read_owner is None and not password and not handing_off
                steering = self._steering_stop if borrowed else None
                ev = steering or threading.Event()
                self._answer = ""
                self._cancelled = False
                self._input_timeout_cancelled = False
                self._password = password
                self._waiting = ev
                ready = self._prompt_ready = threading.Event()
                complete = self._read_complete = threading.Event()
                if borrowed:
                    self._read_owner = ev
                    ready.set()
            try:
                if not borrowed:
                    self.resume_reading()
                ready.wait()
                write(question + "\n> ")
                if self._wait_for_answer(ev, timeout):
                    return None if self.closed or self._cancelled else self._answer
                write("\n")
                return TIMED_OUT
            finally:
                # A cancelled form must finish flushing partial input and
                # restoring echo before the next command can be submitted.
                if (not borrowed or steering is not None) and not self.closed:
                    complete.wait()
                with self._state_lock:
                    pending_line = self._read_owner is ev and not self.closed
                    self._waiting = None
                    self._answer = ""
                    self._password = False
                    self._prompt_ready = None
                    self._read_complete = None
                if pending_line and sys.stdin.isatty():
                    self.on_pending_line()
                if borrowed and not self.closed:
                    # The question borrowed a read that was serving the REPL (e.g. steering
                    # while the agent works); keep reading lines for it afterwards.
                    self.resume_reading()

    def _wait_for_answer(self, event: threading.Event, timeout: float | None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._state_lock:
                if event.is_set():
                    return True
                wait = None
                if deadline is not None and not self._input_timeout_cancelled:
                    wait = min(threading.TIMEOUT_MAX, max(0.0, deadline - time.monotonic()))
                    if wait <= 0:
                        self._cancelled = True
                        event.set()  # Let the reader flush any partial input and restore echo.
                        return False
            event.wait(wait)

    def cancel_input_timeouts(self) -> None:
        with self._state_lock:
            self._input_timeout_cancelled = True

    def ask(self, question: str, write) -> str | None:
        answer = self.read_value(question, write)
        self.resume_reading()
        if answer is None:
            return None
        a = answer.strip().lower()
        return "a" if a in ("a", "always") else "y" if a in ("y", "yes") else "n"


def _brief(args: dict | None) -> str:
    args = args or {}
    for key in ("command", "path", "pattern", "description", "name", "query", "url", "question"):
        if isinstance(value := args.get(key), str):
            text = value.replace("\n", " ")
            break
    else:
        text = json.dumps(args, ensure_ascii=False)
    return text if len(text) < 100 else text[:97] + "..."


class TerminalUI(UI):
    interactive = True
    supports_confirm = True
    supports_confirm_once = True

    def __init__(self, broker: ConsoleBroker, show_thinking: bool = True):
        self.broker = broker
        self.color = _color()
        self.show_thinking = show_thinking
        self._lock = threading.RLock()
        self._midline = False
        self._block = None  # "text" | "thinking"
        broker.on_line = self.input_done
        broker.on_pending_line = lambda: self.print(self.t("ui.console.discard_pending"), "dim")

    def input_done(self) -> None:
        self._midline = False

    # -- output primitives --------------------------------------------------------
    def _style(self, text: str, style: str | None) -> str:
        if not style or not self.color or style not in STYLES:
            return text
        return f"{STYLES[style]}{text}{RESET}"

    def write(self, text: str, style: str | None = None) -> None:
        with self._lock:
            sys.stdout.write(self._style(text, style))
            sys.stdout.flush()
            if text:
                self._midline = not text.endswith("\n")

    def _newline(self) -> None:
        if self._midline:
            self.write("\n")

    def print(self, text: str, style: str | None = None) -> None:
        with self._lock:
            self._newline()
            self.write(text + "\n", style)

    def save_failed(self, session_id: str, path: str, message: str) -> None:
        with self._lock:
            print(message, file=sys.stderr)

    def confirm(self, question: str, agent: str = "main") -> str | None:
        with self._lock:
            self._newline()
        hint = self.t("ui.approval.prompt_hint")
        question = question.rstrip()
        if not question.endswith(hint):
            question += "\n" + hint
        return self.broker.ask(self._style("? ", "warn") + question, self.write)

    def confirm_once(self, question: str, agent: str = "main") -> str | None:
        with self._lock:
            self._newline()
        answer = self.broker.read_value(self._style("? ", "warn") + question + " [y/N] ", self.write)
        return None if answer is None else "y" if answer.strip().lower() == "y" else "n"

    def input(
        self, question: str, *, password: bool = False, default: str = "", timeout: float | None = None
    ) -> str | None:
        with self._lock:
            self._newline()
        prompt = question + (f" [{default}]" if default and not password else "")
        value = self.broker.read_value(prompt, self.write, password=password, timeout=timeout)
        if value is TIMED_OUT:
            self.print(self.t("ui.console.timeout"), "dim")
            return value
        return default if value == "" else value

    def select(self, question: str, options: list[str], *, timeout: float | None = None) -> str | None:
        if not options:
            return None
        deadline = None if timeout is None else time.monotonic() + timeout
        prompt = "\n".join([question, *(f"  {i}. {label}" for i, label in enumerate(options, 1))])
        while True:
            left = None if deadline is None else max(0.0, deadline - time.monotonic())
            value = self.input(prompt + self.t("ui.console.choose"), timeout=left)
            if value is TIMED_OUT:
                return value
            if value is None or not value.strip():
                return None
            deadline = None  # Any typed response establishes that the user is present.
            value = value.strip()
            if value in options:
                return value
            if value.isdecimal() and 1 <= int(value) <= len(options):
                return options[int(value) - 1]
            self.print(self.t("ui.console.invalid_choice"), "warn")

    def cancel_input_timeouts(self) -> None:
        self.broker.cancel_input_timeouts()

    def wake(self) -> None:
        self.broker.push("wake")

    def prompt(self) -> None:
        with self._lock:
            self._newline()
            # Redirected Windows output may use a legacy code page without the prompt glyph.
            prompt = "> " if os.name == "nt" and not sys.stdout.isatty() else PROMPT
            self.write(self._style(prompt, "bold"))
        self.broker.resume_prompt()

    # -- events -------------------------------------------------------------------
    def on_event(self, ev: AgentEvent) -> None:
        if ev.agent != "main":
            return  # The parent tool call reports sub-agent status and final outcome.
        with self._lock:
            t = ev.type
            if t == "message_update":
                se = ev.stream_event
                if se.type in ("text_start", "thinking_start"):
                    kind = "text" if se.type == "text_start" else "thinking"
                    if self._block != kind:
                        self._newline()
                    self._block = kind
                elif se.type == "text_delta":
                    self.write(se.delta)
                elif se.type == "thinking_delta" and self.show_thinking:
                    self.write(se.delta, "dim")
                elif se.type == "native_tool_end" and 0 <= se.index < len(se.partial.content):
                    block = se.partial.content[se.index]
                    info = native_event(getattr(block, "data", {}))
                    if info:
                        self._block = None
                        self._newline()
                        detail = info.get("result", info["args"])
                        status = info["status"]
                        if status in {"in_progress", "completed", "failed", "incomplete"}:
                            status = self.t("ui.native." + status)
                        self.write(f"● {info['name']} · {status} {_brief(detail)}\n", "dim")
                elif se.type == "retry":
                    self._block = None
                    self._newline()
            elif t == "message_end" and getattr(ev.message, "role", "") == "assistant":
                self._block = None
                self._newline()
                m = ev.message
                if m.stop_reason in ("error", "refusal"):
                    self.print(f"✗ {m.error_message}", "error")
                elif m.stop_reason == "aborted":
                    self.print(self.t("ui.console.aborted"), "warn")
                elif m.stop_reason in ("search_paused", "turn_limit"):
                    self.print(m.text(), "warn")
            elif t == "tool_execution_start":
                self._block = None
                self._newline()
                self.write(f"● {ev.tool_name}", "tool")
                self.write(f"({_brief(ev.args)})\n", "dim")
            elif t == "tool_execution_end":
                text = ev.result.as_text() if ev.result else ""
                if ev.tool_name == "present_file":
                    self.write(f"  ⎿ {text}\n", "error" if ev.is_error else "tool")
                    return
                lines = text.strip().splitlines() or [self.t("ui.no_output")]
                width = shutil.get_terminal_size((100, 20)).columns - 6
                first = lines[0][:width]
                more = self.t("ui.console.more_lines", count=len(lines) - 1) if len(lines) > 1 else ""
                self.write(f"  ⎿ {first}{more}\n", "error" if ev.is_error else "dim")


class PrintUI(UI):
    """`-p` mode: nothing interactive; messages go to stderr, the answer to stdout."""

    prefetch_model_choices = False

    def __init__(self, json_mode: bool = False, *, run_id: str | None = None):
        self.json_mode = json_mode
        self.command_output = False
        self.last_assistant: AssistantMessage | None = None
        self._command_depth = 0
        self._lock = threading.Lock()  # sub-agents emit from other threads
        self._run_id = run_id
        self._sequence = 0
        self._started = time.monotonic() if run_id is not None else None

    def command_begin(self) -> None:
        self._command_depth += 1

    def command_end(self) -> None:
        self._command_depth = max(0, self._command_depth - 1)

    @contextmanager
    def command_suspended(self):
        depth, self._command_depth = self._command_depth, 0
        try:
            yield
        finally:
            self._command_depth = depth

    def command_result(self, text: str) -> None:
        with self._lock:
            self.command_output = True
            if self.json_mode:
                self._write_event({"type": "command_result", "text": text})
            else:
                print(text)

    def print(self, text: str, style: str | None = None) -> None:
        if style in ("error", "warn"):
            with self._lock:
                print(text, file=sys.stderr)
        elif self._command_depth:
            self.command_result(text)

    def save_failed(self, session_id: str, path: str, message: str) -> None:
        self.print(message, "error")
        if self.json_mode:
            self.telemetry_event({"type": "session_save_failed", "session_id": session_id,
                                  "path": path, "message": message})

    def _write_event(self, event: dict) -> None:
        if self._started is not None:
            self._sequence += 1
            event = {**event, "run_id": self._run_id, "seq": self._sequence,
                     "elapsed_s": round(time.monotonic() - self._started, 6)}
        sys.stdout.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        sys.stdout.flush()

    def telemetry_event(self, event: dict) -> None:
        with self._lock:
            self._write_event(event)

    def on_event(self, ev: AgentEvent) -> None:
        if ev.agent == "main":
            if ev.type == "agent_start":
                self.last_assistant = None
            elif ev.type == "message_end" and isinstance(ev.message, AssistantMessage):
                self.last_assistant = ev.message
        if (not self.json_mode and ev.type == "tool_execution_end" and ev.agent == "main"
                and ev.tool_name == "present_file" and ev.result is not None):
            with self._lock:
                print(ev.result.as_text(), file=sys.stderr)
        if self.json_mode:
            self.telemetry_event(event_json(ev))


def event_json(ev: AgentEvent) -> dict:
    from dataclasses import asdict

    d: dict = {"type": ev.type, "agent": ev.agent}
    if ev.type == "message_update" and ev.stream_event is not None:
        d["event"] = ev.stream_event.type
        if ev.stream_event.delta:
            d["delta"] = ev.stream_event.delta
        se = ev.stream_event
        if se.type == "retry" and se.partial.error_details is not None:
            d["error_details"] = sanitize(se.partial.error_details)
        if se.type.startswith("native_tool_") and 0 <= se.index < len(se.partial.content):
            info = native_event(getattr(se.partial.content[se.index], "data", {}))
            if info:
                d["native"] = info
    elif ev.type == "message_end" and ev.message is not None:
        d["message"] = asdict(ev.message)
    elif ev.type.startswith("tool_execution"):
        d.update(tool_call_id=ev.tool_call_id, tool_name=ev.tool_name, args=ev.args)
        if ev.result is not None:
            d.update(result=ev.result.as_text(), is_error=ev.is_error)
            if isinstance(ev.result.details, dict):
                if ev.tool_name == "present_file" and not ev.is_error and "presented_file" in ev.result.details:
                    d["presented_file"] = ev.result.details["presented_file"]
                if ev.result.details.get("error") is not None:
                    d["error_details"] = sanitize(ev.result.details["error"])
                if ev.result.details.get("related_errors"):
                    d["related_errors"] = sanitize(ev.result.details["related_errors"])
    return d
