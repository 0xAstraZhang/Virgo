"""Time one built-in call from dispatch through its journaled model-visible result.

Run this same driver against both source trees (PYTHONPATH=/checkout/src).
Use --powershell PATH to include the alternate Shell registration.
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import statistics
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

import httpx

import virgo
from virgo.ai.providers import faux
from virgo.ai.types import ToolResultMessage
from virgo.harness.session import AgentSession
from virgo.harness.ui import UI
from virgo.tools.output import save_output

MODEL = "builtin-timing"
MARKER = "fixture-needle"


class TimingUI(UI):
    interactive = supports_confirm = True

    def __init__(self):
        self.measurement = None
        self.result = None
        self.started = None
        self.questions = []

    def on_event(self, event):
        if event.agent != "main":
            return
        if event.type == "tool_execution_start":
            self.started = time.perf_counter_ns()
        elif event.type == "message_end" and isinstance(event.message, ToolResultMessage):
            self.measurement = (time.perf_counter_ns() - self.started) / 1e6
            self.result = event.message

    def print(self, *_args, **_kwargs):
        pass

    def input(self, _question, **_kwargs):
        return MARKER

    def confirm(self, question, agent="main"):
        self.questions.append(question)
        return "y" if "fixture-external.txt" in question else "n"


@contextmanager
def web_fixture():
    """Replace the remote transport only. Retain client setup and response parsing."""
    def respond(request):
        if request.url.host == "html.duckduckgo.com":
            body = '<a class="result__a" href="https://example.com/">fixture-needle</a>'
        elif request.url.host == "93.184.216.34":
            body = '<html><title>fixture</title><p>fixture-needle</p></html>'
        else:
            raise AssertionError(f"Unexpected test host: {request.url.host}")
        return httpx.Response(200, headers={"content-type": "text/html"},
                              stream=httpx.ByteStream(body.encode()))

    with patch.object(httpx.HTTPTransport, "handle_request", lambda _transport, req: respond(req)):
        yield


def fixture(root):
    workspace = root / "workspace"
    repo = workspace / "src"
    for i in range(1000):
        path = repo / f"pkg{i % 20:02}" / f"mod{i:04}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"VERSION = {i}\n" + "value = VERSION\n" * 32, encoding="utf-8")
    sample = repo / "pkg19" / "mod0999.py"
    with sample.open("a", encoding="utf-8") as handle:
        handle.write(f"# {MARKER}\n")
    (workspace / "module.py").write_text("".join(f"value_{i} = {i}\n" for i in range(4096)),
                                        encoding="utf-8")
    return workspace


def measure(session, name, args, expected, *, child=False, record_failure=False):
    replies = [faux.reply(tools=[(name, args)])]
    if child:
        replies.append(faux.reply(MARKER))
    faux.script(MODEL, *replies, faux.reply("done"))
    ui = session.ui
    ui.result = ui.measurement = None
    previous = len(session.main.messages)
    started = time.perf_counter_ns()
    session.prompt("Perform the specified fixture operation.")
    turn_ms = (time.perf_counter_ns() - started) / 1e6
    results = [msg for msg in session.main.messages[previous:] if isinstance(msg, ToolResultMessage)]
    if len(results) != 1 or results[0] is not ui.result or ui.result.tool_name != name:
        raise RuntimeError(f"{name}: expected one journaled tool result, got {results!r}")
    timing = {"tool_ms": ui.measurement, "turn_ms": turn_ms}
    if record_failure and ui.result.is_error:
        return {**timing, "error": ui.result.text()[:1000]}
    if ui.result.is_error or expected not in ui.result.text():
        raise RuntimeError(f"{name}: unexpected result {ui.result.text()[:1000]}")
    return timing


def sample(root, workspace, shell, *, shell_name="bash", live_web=False):
    ui = TimingUI()
    settings = {"execution": {"mode": "workspace-edit"}, "shell": {"executable": shell}}
    if shell_name == "bash":
        peer = Path(__file__).resolve().parents[1] / "tests" / "support" / "mcp_echo_server.py"
        settings["mcpServers"] = {"fixture": {"command": sys.executable, "args": [str(peer)],
                                               "includeTools": ["echo"]}}
    s = AgentSession(workspace, home=root / "home", ui=ui, model=f"faux/{MODEL}",
                     refresh_models=False, settings=settings)
    try:
        current = s.services["shell"].current
        if current is None or current.tool_name != shell_name:
            raise RuntimeError(f"Expected {shell_name} for {shell!r}, got {current!r}")
        shell_op = ({"command": f"echo {MARKER}"}, MARKER)
        if shell_name == "powershell":
            return {shell_name: measure(s, shell_name, *shell_op)}
        external = root / "fixture-external.txt"
        external.touch()
        log = save_output("ordinary log line\n" * 8192 + MARKER + "\n", workspace, "sample",
                          execution_context=s.main.execution_context)
        s.main.diagnostic_access.remember({"error_id": "bench-error", "message": MARKER})
        jobs = s.services["jobs"]
        done = jobs.start_callable("completed fixture", lambda signal: MARKER)
        if not done.done.wait(5):
            raise RuntimeError("background fixture timed out")
        scratch = workspace / "result.txt"
        scratch.write_text("before", encoding="utf-8")
        module = workspace / "module.py"
        original = module.read_bytes()
        ops = {
            "read": ({"path": "module.py", "offset": 2000, "limit": 50}, "2000|value_1999"),
            "write": ({"path": "result.txt", "content": MARKER}, "result.txt"),
            "edit": ({"path": "module.py", "edits": [{"old_text": "value_2048 = 2048",
                                                       "new_text": "value_2048 = 0"}]}, "module.py"),
            "present_file": ({"path": "module.py"}, str(module)),
            "glob": ({"path": "src", "pattern": "**/mod?999.py"}, "mod0999.py"),
            "grep": ({"path": "src", "pattern": MARKER, "fixed_strings": True}, "mod0999.py:"),
            "read_output": ({"output_id": str(log), "pattern": MARKER, "fixed_strings": True}, MARKER),
            shell_name: shell_op,
            "session_info": ({}, s.store.id),
            "mcp_status": ({"server": "fixture"}, '"state": "ready"'),
            "diagnostic_get": ({"error_id": "bench-error"}, MARKER),
            "ask_user": ({"question": "Which marker?"}, MARKER),
            "agent": ({"description": "fixture task", "prompt": "Reply with the fixture marker."}, MARKER),
            "job_output": ({"id": done.id}, MARKER),
            "todo_write": ({"todos": [{"content": "Review fixture", "status": "pending"}]}, "Todos updated"),
            "web_search": ({"query": "Python documentation" if live_web else MARKER}, '"results":'),
            "web_fetch": ({"url": "https://1.1.1.1/cdn-cgi/trace" if live_web else "http://93.184.216.34/"},
                          "h=1.1.1.1" if live_web else MARKER),
            "request_permissions": ({"tool": "read", "reason": "Inspect the fixture",
                                     "permissions": {"read_paths": [str(external)]}}, "Approved"),
        }
        offered = {tool.name for tool in s.main.request_context([]).tools}
        expected_tools = set(ops) | {"job_kill", "mcp__fixture__echo"}
        if offered != expected_tools:
            raise RuntimeError(f"Benchmark/registry mismatch: {offered ^ expected_tools}")
        measurements = {}
        try:
            with nullcontext() if live_web else web_fixture():
                for name, (args, expected) in ops.items():
                    measurements[name] = measure(s, name, args, expected, child=name == "agent",
                                                 record_failure=live_web and name in {"web_search", "web_fetch"})
                    if name == "web_search" and not ui.result.is_error and not ui.result.details["count"]:
                        raise RuntimeError("Empty search result")
            if scratch.read_text(encoding="utf-8") != MARKER or module.read_bytes() != original.replace(
                b"value_2048 = 2048", b"value_2048 = 0"
            ):
                raise RuntimeError("File mutation did not reach disk")
            if len(ui.questions) != 1:
                raise RuntimeError(f"Unexpected confirmation count: {len(ui.questions)}")
            running = jobs.start_callable("cancel fixture", lambda signal: str(signal.wait(10)))
            measurements["job_kill"] = measure(s, "job_kill", {"id": running.id}, running.id)
            if not running.done.wait(5) or running.status != "killed":
                raise RuntimeError("Job cancellation did not complete")
            return measurements
        finally:
            module.write_bytes(original)
    finally:
        s.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=9)
    parser.add_argument("--bash", default="bash")
    parser.add_argument("--powershell", default=shutil.which("pwsh") or shutil.which("powershell"))
    parser.add_argument("--live-web", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    report = {"platform": platform.platform(), "python": sys.version,
              "source": str(Path(virgo.__file__).resolve()), "live_web": args.live_web, "samples": []}
    with tempfile.TemporaryDirectory(prefix="virgo-builtin-") as tmp:
        root = Path(tmp).resolve()
        workspace = fixture(root)
        for index in range(args.samples + 1):
            run = root / f"sample-{index}"
            run.mkdir()
            row = sample(run, workspace, args.bash, live_web=args.live_web)
            if args.powershell:
                row.update(sample(run, workspace, args.powershell, shell_name="powershell"))
            if index:  # one unreported warm-up, then independent fresh sessions
                report["samples"].append(row)
    report["median_ms"] = {}
    for name in row:
        successful = [sample[name] for sample in report["samples"] if "error" not in sample[name]]
        report["median_ms"][name] = {
            key: statistics.median(s[key] for s in successful) if successful else None
            for key in ("tool_ms", "turn_ms")
        }
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["median_ms"], indent=2))


if __name__ == "__main__":
    main()
