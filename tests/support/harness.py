"""Doubles and helpers for driving a real AgentSession offline with the faux provider."""

from __future__ import annotations

import copy
import itertools
import json
import os
import queue
import threading
import time
from pathlib import Path

from virgo import ai
from virgo.agent.types import ToolCallEvent
from virgo.ai.providers import faux
from virgo.ai.stream import EventStream, StreamEvent
from virgo.ai.types import AssistantMessage, TextContent, ToolResultMessage
from virgo.harness.ui import UI


class RecordingUI(UI):
    """Collects output; answers permission questions from a list (default: deny)."""

    supports_confirm = True

    def __init__(self, answers=None):
        self.lines: list[str] = []
        self.events = []
        self.questions: list[str] = []
        self.answers = list(answers or [])
        self.woken = threading.Event()
        self._lock = threading.Lock()

    def on_event(self, ev):
        with self._lock:
            self.events.append(ev)

    def print(self, text, style=None):
        with self._lock:
            self.lines.append(text)

    def confirm(self, question, agent="main"):
        with self._lock:
            self.questions.append(question)
            return self.answers.pop(0) if self.answers else "n"

    def wake(self):
        self.woken.set()

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


class ReplUI(RecordingUI):
    def prompt(self):
        pass


class ScriptedBroker:
    """Stands in for the terminal reader: the test decides when each line arrives."""

    def __init__(self):
        self.events: queue.Queue = queue.Queue()

    def push(self, *item):
        self.events.put(item)

    def start_reader(self):
        pass

    resume_prompt = resume_reading = cancel_pending = close = start_reader


class PickerUI(UI):
    """Answers preference pickers with a fixed choice or a function of the request."""

    supports_preferences = True

    def __init__(self, answer=None):
        self.answer = answer
        self.requests = []
        self.lines = []

    def choose_preferences(self, request):
        self.requests.append(request)
        return self.answer(request) if callable(self.answer) else self.answer

    def print(self, text, style=None):
        self.lines.append(text)


def calls(model_id: str = "test") -> list[dict]:
    """Requests the faux provider received for ``faux/<model_id>``."""
    return faux.CALLS[model_id]


def faux_replies(responses):
    """Text and single-tool turns use the same script format across session tests."""
    def reply(response):
        if isinstance(response, str):
            return faux.reply(response)
        if isinstance(response, tuple):
            return faux.reply(tools=[response])
        return response

    return [reply(response) for response in responses]


def run_turn(session, prompt, *responses, reset=False):
    """Drive one user turn. Reset also clears the faux provider's request history."""
    enqueue = faux.script if reset else faux.push
    enqueue("test", *faux_replies(responses))
    session.prompt(prompt)


def tool_reply(name, arguments):
    """A model turn requesting one tool."""
    return faux.reply(tools=[(name, arguments)])


_run_tool_ids = itertools.count(1)


def run_tool(session, prompt, tool, arguments, *, reset=True):
    """Dispatch a tool through the session and return its result."""
    call_id = f"run_tool_{next(_run_tool_ids)}"
    run_turn(session, prompt, (tool, arguments, call_id), "done", reset=reset)
    return next(r for r in reversed(tool_results(session)) if r.tool_call_id == call_id)


def read_all_output(session, identifier):
    """Check that the retained record can be paged through the model-facing reader."""
    store = session.main.execution_context.outputs
    with store.open_read(store.lookup(identifier)) as (stream, size):
        original = stream.read(size).decode()

    lines = original.split("\n")
    if not lines[-1]:
        lines.pop()
    offset = 1
    while offset <= len(lines):
        page = run_tool(session, "Read saved lines", "read_output",
                        {"output_id": identifier, "offset": offset, "limit": 2000})
        assert not page.is_error, page.text()
        following = page.details["next_offset"]
        end = following - 1 if following is not None else len(lines)
        assert end >= offset
        body = page.text().partition("\n[Showing lines ")[0]
        shown = body.split("\n")
        for n, row in zip(range(offset, end + 1), shown, strict=True):
            source = lines[n - 1].removesuffix("\r")
            preview = source[:4000]
            if len(preview) < len(source):
                preview += f" ... [+{len(source) - 4000} chars]"
            expected = f"{n}|{preview}"
            if len((expected + "\n").splitlines()) >= 2000:
                expected = repr(expected)[1:-1]
            assert row == expected
        offset = end + 1
    return original


def last_message_text(request: dict) -> str:
    """The content of the newest message in a recorded faux request."""
    return str(request["messages"][-1]["content"])


def tool_results(session) -> list[ToolResultMessage]:
    return [m for m in session.main.messages if isinstance(m, ToolResultMessage)]


def tool_call_event(session, name, args, *, agent="main") -> ToolCallEvent:
    return ToolCallEvent("1", name, args, session.tool(name), agent, session.cwd)


def wait_until(predicate, timeout: float = 5.0) -> None:
    """Poll a condition owned by another thread; fail the test if it never holds."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition did not become true"
        time.sleep(0.005)


def response_stream(message) -> EventStream:
    kind = "error" if message.stop_reason in {"error", "aborted"} else "done"
    return EventStream(iter([StreamEvent("start", message), StreamEvent(kind, message)]), message)


def install_responses(monkeypatch, *messages) -> list[tuple]:
    """Script plain text or complete messages at the stream boundary and capture each request."""
    seen = []
    replies = iter([AssistantMessage([TextContent(item)]) if isinstance(item, str) else item for item in messages])

    def stream(model, context, opts):
        seen.append((model, copy.deepcopy(context)))
        return response_stream(next(replies))

    monkeypatch.setattr(ai, "stream", stream)
    return seen


def write_session_records(path, cwd, *entries, **header_fields):
    """Write literal v1 records without passing through the current store's encoder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {"type": "session", "version": 1, "id": path.parent.name.split("_")[-1] if path.name == "session.jsonl" else path.stem, "cwd": str(cwd), **header_fields}
    body = "\n".join(json.dumps(row) for row in [header, *entries]) + "\n"
    path.write_text(body)
    return body


def write_legacy_session(path, cwd, created, title="saved") -> None:
    message = {"type": "message", "id": "user", "parent_id": None, "message": {"role": "user", "content": title}}
    write_session_records(path, cwd, message, timestamp=created)


TORN_MESSAGE = b'{"type":"message","id":"trunc-1","parent_id":"ae4d615c","message":{"role":"assistan'


def configure_settings(project, *, local, user=None):
    """Write settings to the project and the user directory isolated by the test fixture."""
    if user is not None:
        (Path(os.environ["VIRGO_HOME"]) / "settings.json").write_text(json.dumps(user))
    directory = project / ".virgo"
    directory.mkdir(exist_ok=True)
    (directory / "settings.json").write_text(json.dumps(local))
