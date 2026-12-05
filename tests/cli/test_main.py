"""Exercise the installed command and module entry points in fresh processes."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import sysconfig
import time
from contextlib import suppress
from importlib.metadata import version
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from virgo.ai import resolve_model
from virgo.ai.catalog import CatalogError, CatalogModel
from virgo.ai.model_metadata import cache_path, write_metadata
from virgo.ai.providers import faux, openai
from virgo.ai.types import AssistantMessage, TextContent, Usage
from virgo.cli import main as cli
from virgo.harness import preferences
from virgo.harness.store import SessionStore

from tests.support.harness import TORN_MESSAGE, install_responses, wait_until, write_legacy_session
from tests.support.http import fake_api, sse
from tests.support.persistence import diagnostic_records
from tests.support.sdk_streams import chat_chunk

COMMAND = Path(sysconfig.get_path("scripts")) / ("virgo.exe" if os.name == "nt" else "virgo")
MODULE = [sys.executable, "-m", "virgo"]


@pytest.fixture(params=[[str(COMMAND)], MODULE], ids=["command", "module"])
def entry(request):
    return request.param


def run_cli(project, entry, *args, stdin="", check=True):
    return subprocess.run(
        [*entry, *args], cwd=project, input=stdin, capture_output=True, text=True, check=check, timeout=10,
    )


def test_windows_home_workspace_selection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")
    seen = []
    monkeypatch.setattr("virgo.harness.session.AgentSession", lambda cwd, **kwargs: seen.append(Path(cwd).resolve()))
    monkeypatch.setattr("virgo.cli.repl.run_repl", lambda *args: None)
    workspace = tmp_path / "VirgoWorkspace"
    with pytest.raises(SystemExit) as result:
        cli.main(["--help"])
    assert result.value.code == 0 and not workspace.exists()
    assert cli.main(["--ui", "plain"]) == 0
    assert workspace.is_dir()
    assert cli.main(["--ui", "plain"]) == 0
    assert cli.main(["--ui", "plain", "-C", "."]) == 0
    monkeypatch.chdir(workspace)
    assert cli.main(["--ui", "plain"]) == 0
    assert seen == [workspace, workspace, tmp_path, workspace]


def test_cli_entry_points_and_ui_routing(entry, project):
    assert run_cli(project, entry, "--version").stdout.strip() == f"virgo {version('virgo')}"
    assert run_cli(project, entry, "--help").stdout.startswith("usage: virgo ")

    rejected = run_cli(project, entry, "--ui", "fullscreen", "--model", "faux/demo", check=False)
    assert rejected.returncode == 2 and "--ui plain or -p" in rejected.stderr and not rejected.stdout
    assert not (Path(os.environ["VIRGO_HOME"]) / "sessions").exists()

    (project / "sample.py").write_text('print("hello")\n')
    json_out = run_cli(project, entry, "--no-session", "--no-extensions", "--model", "faux/demo",
                       "-p", "--ui", "fullscreen", "--format", "json", "find python files")
    events = [json.loads(line) for line in json_out.stdout.splitlines()]
    telemetry = events[-1]
    assert "sample.py" in json_out.stdout and telemetry["type"] == "run_telemetry" and telemetry["complete"] is True
    assert len(telemetry["model_calls"]) == 2 and len({c["id"] for c in telemetry["model_calls"]}) == 2
    assert all(c["usage_source"] == "synthetic" and c["usage"]["input_tokens"] is None for c in telemetry["model_calls"])
    assert telemetry["tool_calls"] == telemetry["tool_executions"] == 1

    text_out = run_cli(project, entry, "--ui", "fullscreen", "-p", "--no-session", "--no-extensions",
                       "-m", "faux/demo", stdin="hello")
    assert text_out.stdout.strip() == "(faux) You said: hello"

    for ui in ("auto", "plain"):
        repl = run_cli(project, entry, "--ui", ui, "--no-session", "--no-extensions", "--model", "faux/demo",
                       stdin="/exit\n")
        assert "Virgo" in repl.stdout and "bye" in repl.stdout and "\x1b[?1049h" not in repl.stdout


def test_cli_flags_and_settings_validation(project, monkeypatch, capsys):
    parser = cli.build_parser()
    for value in ("auto-review", "plan", "yolo"):
        with pytest.raises(SystemExit):
            parser.parse_args(["--permission-mode", value])
    assert parser.parse_args(["--approval", "ask"]).approval == "ask"
    assert parser.parse_args(["--approval", "never"]).approval == "never"
    assert "--permission-mode" not in parser.format_help()
    capsys.readouterr()

    rejected = run_cli(project, [str(COMMAND)], "--no-session", "--plan", check=False)
    assert rejected.returncode == 2 and "unrecognized arguments" in rejected.stderr

    home = Path(os.environ["VIRGO_HOME"])
    settings_path = home / "private" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"permissions": {"preset": "read-only"}}))
    (project / ".virgo").mkdir(exist_ok=True)
    (project / ".virgo/settings.json").write_text(json.dumps({"language": "zh-CN"}))
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["-C", str(project), "--help"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.startswith(cli.build_parser("zh-CN").format_usage().rstrip())

    executor = SimpleNamespace(backend="not-launched", close=lambda: None, close_idle=lambda: None)
    monkeypatch.setattr("virgo.harness.execution.SandboxExecutor", lambda: executor)
    if sys.platform == "win32":
        monkeypatch.setattr("virgo.sandbox.windows_sandbox.precheck_windows_sandbox", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO())

    # Retired permissions.preset and invalid tui.sessionGrouping fail cleanly with exit code 2.
    settings_path.write_text(json.dumps({"language": "zh-CN", "permissions": {"preset": "workspace-edit"}}))
    for language_args in ([], ["--language", "en"]):
        assert cli.main(["-C", str(project), "--permission", "workspace-edit", "--no-session", "-m", "faux/demo",
                         *language_args, "-p", "/permissions show"]) == 2
        capsys.readouterr()

    for grouping in ([], {}):
        settings_path.write_text(json.dumps({"tui": {"sessionGrouping": grouping}}), encoding="utf-8")
        assert cli.main(["-C", str(project), "--no-session", "-m", "faux/demo", "-p", "/permissions show"]) == 2
        assert "tui.sessionGrouping must be 'workspace' or 'none'" in capsys.readouterr().err

    # Valid user settings accept --permission override cleanly.
    settings_path.write_text(json.dumps({"language": "zh-CN", "execution": {"mode": "no-limit"}}))
    for language_args in ([], ["--language", "en"]):
        assert cli.main(["-C", str(project), "--permission", "workspace-edit", "--no-session", "-m", "faux/demo",
                         *language_args, "-p", "/permissions show"]) == 0
        assert '"provider": "sandbox"' in capsys.readouterr().out


def test_permissions_output_in_repl_and_print_json(project, monkeypatch, capsys):
    repl_out = run_cli(project, MODULE, "--ui", "plain", "--no-session", "--no-extensions",
                       "-m", "faux/demo", "--permission", "no-limit",
                       stdin="/permissions\n/permissions show\n/permissions status\n/exit\n")
    assert "Permissions: No-Limit · approval: ask\nHost · OS permissions\nWeb: on · Shell network: on" in repl_out.stdout
    assert "Read roots:" not in repl_out.stdout and "Write roots:" not in repl_out.stdout
    show, status = [json.loads(line) for line in repl_out.stdout.splitlines() if line.startswith("{")]
    assert show == status and show["provider"] == "host"

    monkeypatch.setattr(sys, "stdin", io.StringIO())
    assert cli.main(["-C", str(project), "--no-session", "-m", "faux/demo", "--permission", "no-limit",
                     "-p", "--format", "json", "/permissions"]) == 0
    result, telemetry = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert telemetry["type"] == "run_telemetry" and telemetry["model_calls"] == []
    assert result["type"] == "command_result"
    label, raw = result["text"].split("\n", 1)
    assert label == "No-Limit (Host)"
    detail = json.loads(raw)
    assert detail["provider"] == "host" and detail["current_mode"] == detail["next_mode"] == "No-Limit"
    assert detail["web_allowed"] is True and detail["shell_network"] is True


def test_rejected_print_prompt_cannot_return_an_answer_from_a_resumed_session(
    project, monkeypatch, capsys, python_command,
):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    base = ["-p", "-C", str(project), "-m", "faux/test", "--permission", "no-limit"]
    faux.script("test", faux.reply("prior answer"))
    assert cli.main([*base, "--format", "text", "first question"]) == 0
    capsys.readouterr()

    cases = [("/unknown-command", "unknown-command"), ("/skill:missing", "Unknown skill 'missing'")]
    hook = python_command('import sys\nprint("request rejected", file=sys.stderr)\nsys.exit(2)')
    for prompt, reason in (*cases, ("blocked prompt", "Prompt blocked by hook: request rejected")):
        if prompt == "blocked prompt":
            settings = Path(os.environ["VIRGO_HOME"]) / "private" / "settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"command": hook}]}}))
        for fmt in ("text", "json"):
            code = cli.main([*base, "--format", fmt, "--continue", prompt])
            output = capsys.readouterr()
            assert code == 1 and reason in output.err and "prior answer" not in output.out
    assert len(faux.CALLS["test"]) == 1


def test_print_extension_handled_input_and_pending_deadline(project, monkeypatch, capsys):
    extensions = Path(os.environ["VIRGO_HOME"]) / "extensions"
    extensions.mkdir(exist_ok=True)
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    for reply in ("extension answer", None):
        (extensions / "respond.py").write_text(
            "from virgo.harness.extensions import Handled\n"
            f'def setup(api):\n    api.on("input", lambda text, session: Handled({reply!r}))\n'
        )
        assert cli.main(["-p", "-C", str(project), "-m", "faux/test", "--permission", "no-limit", "question"]) == 0
        assert capsys.readouterr().out.strip() == (reply or "")
        assert not faux.CALLS["test"]

    (extensions / "respond.py").unlink()
    (extensions / "pending.py").write_text('def setup(api):\n    api.on("pending_work", lambda session: True)\n')
    monkeypatch.setattr("virgo.harness.session.DEFAULT_IDLE_TIMEOUT", 0.01)
    for fmt in ("text", "json"):
        faux.script("test", faux.reply("working in the background"))
        code = cli.main(["-p", "--format", fmt, "-C", str(project), "-m", "faux/test",
                         "--permission", "no-limit", "start"])
        output = capsys.readouterr()
        assert code == 1 and "pending" in output.err.lower()
        assert (output.out == "") if fmt == "text" else (json.loads(output.out.splitlines()[-1])["complete"] is False)


@pytest.mark.skipif(os.name != "posix", reason="requires SIGINT delivery to a PID and POSIX process groups")
def test_print_sigint_cleans_live_process_group_and_skips_queued_shell(project, python_command, monkeypatch):
    monkeypatch.setenv("VIRGO_SHELL", "/bin/bash")
    payload = python_command(
        "import os, sys, time\nfrom pathlib import Path\n"
        "slot = sys.argv[1]\nPath(f'started-{slot}-{os.getpid()}').touch()\n"
        "time.sleep(20)\nPath(f'late-{slot}').touch()\n"
    )
    calls = [("bash", {"command": f"exec {payload} {slot}"}) for slot in ("one", "two")]
    driver = f"""
from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage
from virgo.cli.main import main

def respond(ctx):
    if ctx.messages[-1].text() == "start":
        return faux.reply(tools={calls!r})
    if any(isinstance(m, AssistantMessage) and len(m.tool_calls()) == 2 for m in ctx.messages):
        return faux.reply("resumed interrupted batch")
    return faux.error("missing interrupted batch in history")

faux.handler("interrupt", respond)
raise SystemExit(main())
"""
    argv = [sys.executable, "-c", driver, "-p", "-m", "faux/interrupt", "--permission", "no-limit"]
    started_pids = lambda: {int(path.name.rsplit("-", 1)[1]) for path in project.glob("started-*")}  # noqa: E731
    reaped = set()
    with subprocess.Popen([*argv, "start"], cwd=project, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        try:
            wait_until(lambda: any(project.glob("started-one-*")) or proc.poll() is not None, timeout=15)
            assert proc.poll() is None, proc.stdout.read()
            pids = started_pids()
            assert len(pids) == 1 and not list(project.glob("started-two-*"))
            for pid in pids:
                assert os.getpgid(pid) == pid

            start = time.monotonic()
            proc.send_signal(signal.SIGINT)
            try:
                code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pytest.fail("Virgo was still running 5.0s after SIGINT with a live shell and a queued call")
            assert time.monotonic() - start < 5.0 and code == 130, proc.stdout.read()
            for pid in pids:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
                with pytest.raises(ProcessLookupError):
                    os.killpg(pid, 0)
                reaped.add(pid)
            assert not list(project.glob("late-*"))

            resumed = subprocess.run([*argv, "--continue", "resume"], cwd=project, input="",
                                     capture_output=True, text=True, timeout=10, check=True)
            assert resumed.stdout.strip() == "resumed interrupted batch"
            assert started_pids() == pids and not list(project.glob("late-*"))
        finally:
            for pid in started_pids() - reaped:
                with suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            proc.kill()


def test_print_length_continuations_and_auto_compaction(project, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    for responses, expected in (
        ([faux.reply("inter", stop_reason="length"), faux.reply("face")], "interface"),
        ([faux.reply("def get_", stop_reason="length"), faux.reply("value():\n", stop_reason="length"),
          faux.reply("    return 42")], "def get_value():\n    return 42"),
        ([faux.reply(thinking="reasoning", stop_reason="length"), faux.reply("done")], "done"),
        ([faux.reply("Looking for files", stop_reason="length"),
          faux.reply(tools=[("glob", {"pattern": "*"})]), faux.reply("Found the files.")], "Found the files."),
    ):
        faux.script("limited", *responses)
        assert cli.main(["-p", "--format", "text", "--no-session", "-C", str(project),
                         "--permission", "no-limit", "-m", "faux/limited", "hello"]) == 0
        assert capsys.readouterr().out == expected + "\n"

    settings = Path(os.environ["VIRGO_HOME"]) / "private" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"compaction": {"triggerTokens": 50_000, "keepRecentTokens": 1}}))
    seen = install_responses(
        monkeypatch,
        AssistantMessage([TextContent("inter")], stop_reason="length", usage=Usage(input=50_000)),
        AssistantMessage([TextContent("Earlier progress")]),
        AssistantMessage([TextContent("face")]),
    )
    assert cli.main(["-p", "--format", "text", "-C", str(project),
                     "--permission", "no-limit", "-m", "faux/limited", "hello"]) == 0
    continuation = seen[-1][1].messages
    assert continuation[0].kind == "summary" and not any(isinstance(m, AssistantMessage) for m in continuation)
    assert capsys.readouterr().out == "interface\n"


def test_print_incomplete_stop_reasons_after_continuations(project, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    for fmt, language, partial, prefix, warning in (
        ("text", "en", "unfinished", "virgo: ", "output token limit"),
        ("json", "zh-CN", "", "virgo：", "输出 token 上限"),
    ):
        faux.CALLS.pop("limited", None)
        truncated = faux.reply(partial, thinking="reasoning", stop_reason="length")
        faux.script("limited", truncated, truncated, truncated)
        code = cli.main(["-p", "--format", fmt, "--language", language, "--no-session", "-C", str(project),
                         "--permission", "no-limit", "-m", "faux/limited", "hello"])
        output = capsys.readouterr()
        assert code == 1 and len(faux.CALLS["limited"]) == 3
        if not partial:
            assert faux.CALLS["limited"][1]["messages"][-1]["content"] != faux.CALLS["limited"][2]["messages"][-1]["content"]
        assert prefix in output.err and warning in output.err
        if fmt == "text":
            assert output.out == ""
        else:
            events = [json.loads(line) for line in output.out.splitlines()]
            assert events[-2]["type"] == "agent_end" and events[-1]["type"] == "run_telemetry"

    for fmt in ("text", "json"):
        faux.CALLS.pop("pausing", None)
        faux.script("pausing", *[faux.reply(stop_reason="pause_turn") for _ in range(4)])
        code = cli.main(["-p", "--format", fmt, "--no-session", "-C", str(project),
                         "--permission", "no-limit", "-m", "faux/pausing", "Research this"])
        output = capsys.readouterr()
        assert len(faux.CALLS["pausing"]) == 4 and code == 1 and "Send another message to resume" in output.err
        if fmt == "text":
            assert output.out == ""
        else:
            events = [json.loads(line) for line in output.out.splitlines()]
            messages = [event["message"] for event in events if event["type"] == "message_end"]
            assert messages[-1]["stop_reason"] == "search_paused"


def test_first_request_uses_server_capacity_and_cache(project, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    build = openai.build_params
    for scenario, mode in (("cold", "--ui=plain"), *(
        (s, "--print") for s in ("cold", "stale", "explicit_budget", "unavailable", "missing_output")
    )):
        calls, capacities = [], []

        def reply(request, scenario=scenario, calls=calls):
            if request["json"] is None:
                calls.append(request["path"])
                row = {"id": "active", "context_window": 1048576}
                if scenario != "missing_output":
                    row["max_output_tokens"] = 393216
                return {"status": 503 if scenario == "unavailable" else 200,
                        "content_type": "application/json", "body": json.dumps({"data": [row]}).encode()}
            calls.append((request["path"], request["json"]["max_tokens"]))
            return {"body": sse([chat_chunk({"content": "ok"}, finish="stop", model="active", chunk_id="chat-test")])}

        def run_repl(session, ui, broker, initial):
            try:
                session.prompt(initial)
            finally:
                session.shutdown()

        with monkeypatch.context() as patch, fake_api(replies=reply) as server:
            patch.setattr(openai, "build_params", lambda m, ctx, opts, capacities=capacities: (
                capacities.append(m.context_window), build(m, ctx, opts),
            )[1])
            patch.setattr("virgo.cli.repl.run_repl", run_repl)
            home = Path(os.environ["VIRGO_HOME"])
            providers = {"local": {"api": "openai", "baseUrl": server["url"], "apiKey": "fixture"}}
            model = resolve_model("local/active", providers)
            meta = cache_path(home, model)
            meta.unlink(missing_ok=True) if scenario == "cold" else write_metadata(
                meta, [CatalogModel(model.id, {"context_window": 234567, "max_tokens": 88000})]
            )
            settings = {"providers": providers, **({"maxTokens": 700} if scenario == "explicit_budget" else {})}
            (home / "private").mkdir(parents=True, exist_ok=True)
            (home / "private" / "settings.json").write_text(json.dumps(settings))
            output = ["--format", "json"] if mode == "--print" else []
            assert cli.main([mode, *output, "--no-session", "--no-extensions", "--permission", "no-limit",
                             "-C", str(project), "-m", "local/active", "hello"]) == 0
            expected_budget = {"explicit_budget": 700, "unavailable": 88000, "missing_output": 88000}.get(scenario, 393216)
            assert calls == ["/models", ("/chat/completions", expected_budget)]
            assert capacities == [234567 if scenario == "unavailable" else 1048576]
            out = capsys.readouterr().out
            if mode == "--print":
                events = [json.loads(line) for line in out.splitlines()]
                start, = (e for e in events if e["type"] == "model_call_start")
                final, = events[-1]["model_calls"]
                assert start["output_budget"] == final["output_budget"] == {"field": "max_tokens", "value": calls[1][1]}

    # Cached metadata avoids querying an unconnected provider even when unrelated keys exist.
    home = cli.Paths(project).user
    (home / "private" / "settings.json").unlink(missing_ok=True)
    before_diag = len(diagnostic_records(home / "logs" / "diagnostics.sqlite3"))
    cached = resolve_model("deepseek/deepseek-flash")
    write_metadata(cache_path(home, cached), [CatalogModel(cached.id, {"context_window": 234567})])
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-test-key")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    fetch = Mock(side_effect=CatalogError("Model directory returned HTTP 401.", 401))
    monkeypatch.setattr(preferences, "fetch_model_catalog", fetch)
    for flag, fmt in (("-p", "text"), ("--print", "json")):
        assert cli.main([flag, "--format", fmt, "-C", str(project), "-m", cached.spec,
                         "--permission", "no-limit", "/status"]) == 0
        output = capsys.readouterr()
        assert "234,567" in output.out and output.err == ""
    assert len(diagnostic_records(home / "logs" / "diagnostics.sqlite3")) == before_diag
    fetch.assert_not_called()


def test_fullscreen_terminal_detection_and_routing(monkeypatch, project):
    for stdin_tty, stdout_tty, term, platform, indicators, vt_supported, expected in (
        (True, True, "xterm-256color", "linux", {}, False, True),
        (False, True, "xterm-256color", "linux", {}, False, False),
        (True, False, "xterm-256color", "linux", {}, False, False),
        (True, True, None, "linux", {"WT_SESSION": "session-id"}, True, False),
        (True, True, None, "win32", {"WT_SESSION": "session-id"}, False, True),
        (False, True, None, "win32", {"WT_SESSION": "session-id"}, False, False),
        (True, True, "dumb", "win32", {"WT_SESSION": "session-id"}, True, False),
        (True, True, "unknown", "win32", {"TERM_PROGRAM": "vscode"}, True, False),
        (True, True, "", "win32", {"TERM_PROGRAM": "WezTerm"}, False, True),
        (True, True, None, "win32", {"TERM_PROGRAM": "Dumb"}, True, False),
        (True, True, None, "win32", {"TERMINAL_EMULATOR": "JetBrains-JediTerm"}, False, True),
        (True, True, None, "win32", {"ConEmuANSI": "on"}, False, True),
        (True, True, None, "win32", {"ConEmuANSI": "OFF"}, False, False),
        (True, True, None, "win32", {"ANSICON": "1"}, False, True),
        (True, True, None, "win32", {}, True, True),
        (True, True, None, "win32", {}, False, False),
    ):
        with monkeypatch.context() as patch:
            for name, tty in (("stdin", stdin_tty), ("stdout", stdout_tty)):
                stream = io.StringIO()
                stream.isatty = lambda tty=tty: tty
                patch.setattr(sys, name, stream)
            patch.setattr(sys, "platform", platform)
            for name in ("TERM", "WT_SESSION", "TERM_PROGRAM", "TERMINAL_EMULATOR", "ConEmuANSI", "ANSICON"):
                patch.delenv(name, raising=False)
            if term is not None:
                patch.setenv("TERM", term)
            for name, value in indicators.items():
                patch.setenv(name, value)
            patch.setattr(cli, "_windows_console_supports_vt", lambda v=vt_supported: v)
            assert cli._fullscreen_available() is expected

    write_legacy_session(cli.Paths(project).sessions / "20250101-000000_saved" / "session.jsonl",
                         project, "2025-01-01", "saved")
    for name in ("stdin", "stdout"):
        stream = io.StringIO()
        stream.isatty = lambda: True
        monkeypatch.setattr(sys, name, stream)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr("builtins.input", lambda *_a: pytest.fail("plain picker must not prompt"))

    calls = {}
    session = object()
    bridge = ModuleType("virgo.cli.tui.bridge")
    bridge.FullscreenUI = object
    tui = ModuleType("virgo.cli.tui")
    tui.run_fullscreen = lambda actual_session, actual_ui, *, initial, pick_session: (
        calls.update(run=(actual_session, actual_ui, initial, pick_session)), 17
    )[1]
    monkeypatch.setitem(sys.modules, "virgo.cli.tui", tui)
    monkeypatch.setitem(sys.modules, "virgo.cli.tui.bridge", bridge)
    monkeypatch.setattr("virgo.harness.session.AgentSession",
                        lambda cwd, **kwargs: (calls.update(kwargs=kwargs), session)[1])

    for ui in ("auto", "fullscreen"):
        for session_args, expected_session, pick_session in (
            ([], "new", False), (["-r"], "new", True), (["-r", "saved.jsonl"], Path("saved.jsonl"), False),
            (["-c", "-r"], "continue", False), (["--no-session", "-r"], None, False),
        ):
            assert cli.main(["-C", str(project), "--ui", ui, "initial prompt", *session_args]) == 17
            assert calls["kwargs"]["session"] == expected_session
            assert calls["run"] == (session, calls["kwargs"]["ui"], "initial prompt", pick_session)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 console mode probe")
def test_windows_console_vt_probe_restores_modes(monkeypatch):
    import ctypes
    import msvcrt

    cases = [
        (0x0207, 0x0007, None, True, []),
        (0x0007, 0x0003, None, True, [(200, 0x0007), (100, 0x0207), (100, 0x0007), (200, 0x0003)]),
        (0x0007, 0x0003, 100, False, [(200, 0x0007), (100, 0x0207), (200, 0x0003)]),
        (0x0007, 0x0003, 200, False, [(200, 0x0007)]),
        (None, 0x0003, None, False, []),
    ]
    for in_init, out_init, fail_on, expected, expected_sets in cases:
        sets = []
        modes = {100: in_init, 200: out_init}

        def get_mode(handle, pointer, modes=modes):
            if modes[handle] is None:
                return False
            pointer._obj.value = modes[handle]
            return True

        def set_mode(handle, mode, sets=sets, fail_on=fail_on):
            sets.append((handle, mode))
            return handle != fail_on

        kernel = SimpleNamespace(GetConsoleMode=get_mode, SetConsoleMode=set_mode)
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdin", SimpleNamespace(fileno=lambda: 10))
            patch.setattr(sys, "stdout", SimpleNamespace(fileno=lambda: 20))
            patch.setattr(msvcrt, "get_osfhandle", lambda fd: 100 if fd == 10 else 200)
            patch.setattr(ctypes, "WinDLL", lambda *args, kernel=kernel, **kwargs: kernel)
            assert cli._windows_console_supports_vt() is expected
            assert sets == expected_sets


def test_print_resume_reports_recovery_on_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    for mode, damage in (("continue", "torn"), ("path", "torn"),
                         ("continue", "corrupt"), ("path", "corrupt"), ("continue", "empty-dir")):
        case_project = tmp_path / f"{mode}-{damage}"
        case_project.mkdir()
        directory = cli.Paths(case_project).sessions
        directory.mkdir(parents=True)
        path = directory / "20250101-000000_latest" / "session.jsonl"
        older = directory / "20250101-000000_older" / "session.jsonl"
        if damage != "empty-dir":
            write_legacy_session(older, case_project, "2025-01-01")
            os.utime(older, (100, 100))
            write_legacy_session(path, case_project, "2025-01-02", "prior question")
            original = path.read_bytes() + TORN_MESSAGE + (b"\n" if damage == "corrupt" else b"")
            path.write_bytes(original)
        faux.CALLS.pop("test", None)
        faux.script("test", faux.reply("answer"))
        arg = ["--continue"] if mode == "continue" else ["-r", str(path)]
        code = cli.main(["-p", "--format", "json", "--language", "en", "--permission", "no-limit",
                         "-C", str(case_project), "-m", "faux/test", *arg, "next question"])
        output = capsys.readouterr()
        if damage == "corrupt":
            assert code == 2 and output.out == "" and not faux.CALLS["test"]
            assert str(path) in output.err and "line 3" in output.err
            assert path.read_bytes() == original and set(directory.glob("*/session.jsonl")) == {path, older}
            continue
        assert code == 0
        events = [json.loads(line) for line in output.out.splitlines()]
        assert events[0]["type"] == "agent_start" and events[-2]["type"] == "agent_end"
        assert events[-1]["type"] == "run_telemetry"
        if damage == "empty-dir":
            assert output.err == "" and len(list(directory.glob("*/session.jsonl"))) == 1
        else:
            warning, = output.err.splitlines()
            assert "line 3" in warning and "83 bytes" in warning and "user" in warning
            assert [msg["content"] for msg in faux.CALLS["test"][0]["messages"]] == ["prior question", "next question"]
            assert SessionStore.load(path).id == "latest" and set(directory.glob("*/session.jsonl")) == {path, older}
