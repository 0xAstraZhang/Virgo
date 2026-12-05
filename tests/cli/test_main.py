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

import pytest

from virgo.ai import resolve_model
from virgo.ai.catalog import CatalogError, CatalogModel
from virgo.ai.model_metadata import cache_path, write_metadata
from virgo.ai.providers import faux, openai
from virgo.ai.types import AssistantMessage, TextContent, Usage
from virgo.cli import main as cli
from virgo.harness import preferences
from virgo.harness.store import SessionStore

from tests.support.harness import (
    TORN_MESSAGE,
    install_responses,
    tool_reply,
    wait_until,
    write_legacy_session,
)
from tests.support.http import fake_api, sse
from tests.support.persistence import diagnostic_records
from tests.support.sdk_streams import chat_chunk

COMMAND = Path(sysconfig.get_path("scripts")) / ("virgo.exe" if os.name == "nt" else "virgo")
MODULE = [sys.executable, "-m", "virgo"]


@pytest.fixture(params=[[str(COMMAND)], MODULE], ids=["command", "module"])
def entry(request):
    return request.param


def run_cli(project, entry, *args, stdin="", check=True):
    return subprocess.run([*entry, *args], cwd=project, input=stdin, capture_output=True,
                          text=True, check=check, timeout=10)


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


def test_permission_output_stays_independent(entry, project):
    result = run_cli(project, entry, "--no-session", "--no-extensions", "--model", "faux/demo", "-p",
                     "--format", "json", "--permission", "no-limit", "/permissions")
    assert "Host" in result.stdout
    assert all(isinstance(json.loads(line), dict) for line in result.stdout.splitlines())


def test_cli_reports_removed_flag_error(project):
    rejected = run_cli(project, [str(COMMAND)], "--no-session", "--plan", check=False)
    assert rejected.returncode == 2 and "unrecognized arguments" in rejected.stderr


@pytest.mark.parametrize("language_args", [[], ["--language", "en"]])
def test_cli_applies_execution_override_before_validating_user_preset(project, monkeypatch, capsys, language_args):
    home = Path(os.environ["VIRGO_HOME"])
    executor = SimpleNamespace(backend="not-launched", close=lambda: None, close_idle=lambda: None)
    monkeypatch.setattr("virgo.harness.execution.SandboxExecutor", lambda: executor)
    if sys.platform == "win32":
        monkeypatch.setattr("virgo.sandbox.windows_sandbox.precheck_windows_sandbox", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    # Retired permissions.preset fails clearly with exit code 2 instead of silent migration.
    (home / "private").mkdir(parents=True, exist_ok=True)
    (home / "private" / "settings.json").write_text(json.dumps({"language": "zh-CN", "permissions": {"preset": "workspace-edit"}}))
    rejected = cli.main(["-C", str(project), "--permission", "workspace-edit", "--no-session", "-m", "faux/demo",
                         *language_args, "-p", "/permissions show"])
    assert rejected == 2

    # Valid user settings accept --permission override cleanly.
    (home / "private").mkdir(parents=True, exist_ok=True)
    (home / "private" / "settings.json").write_text(json.dumps({"language": "zh-CN", "execution": {"mode": "no-limit"}}))
    result = cli.main(["-C", str(project), "--permission", "workspace-edit", "--no-session", "-m", "faux/demo",
                       *language_args, "-p", "/permissions show"])
    assert result == 0
    assert '"provider": "sandbox"' in capsys.readouterr().out


@pytest.mark.parametrize("grouping", [[], {}], ids=["array", "object"])
def test_cli_reports_invalid_tui_session_grouping(project, monkeypatch, capsys, grouping):
    settings = Path(os.environ["VIRGO_HOME"]) / "private" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"tui": {"sessionGrouping": grouping}}), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO())

    code = cli.main(["-C", str(project), "--no-session", "-m", "faux/demo", "-p", "/permissions show"])

    assert code == 2
    assert "tui.sessionGrouping must be 'workspace' or 'none'" in capsys.readouterr().err


def test_localized_help_works_before_migrating_execution_settings(project, capsys):
    (Path(os.environ["VIRGO_HOME"]) / "private").mkdir(parents=True, exist_ok=True)
    (Path(os.environ["VIRGO_HOME"]) / "private" / "settings.json").write_text(
        json.dumps({"permissions": {"preset": "read-only"}})
    )
    (project / ".virgo").mkdir()
    (project / ".virgo/settings.json").write_text(json.dumps({"language": "zh-CN"}))
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["-C", str(project), "--help"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.startswith(cli.build_parser("zh-CN").format_usage().rstrip())


def test_cli_identity(entry, project):
    result = run_cli(project, entry, "--version")
    assert result.stdout.strip() == f"virgo {version('virgo')}"
    help_result = run_cli(project, entry, "--help")
    assert help_result.stdout.startswith("usage: virgo ")


def test_cli_loads_features_and_streams_json(entry, project):
    (project / "sample.py").write_text('print("hello")\n')
    result = run_cli(project, entry, "--no-session", "--no-extensions", "--model", "faux/demo",
                     "-p", "--ui", "fullscreen", "--format", "json", "find python files")
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert events and "sample.py" in result.stdout


def test_fullscreen_rejects_non_terminal_before_starting_session(entry, project):
    result = run_cli(project, entry, "--ui", "fullscreen", "--model", "faux/demo", check=False)
    assert result.returncode == 2
    assert "--ui plain or -p" in result.stderr
    assert not result.stdout
    assert not (Path(os.environ["VIRGO_HOME"]) / "sessions").exists()


@pytest.mark.parametrize("ui", ["auto", "plain"])
def test_non_terminal_uses_plain_repl(entry, ui, project):
    result = run_cli(project, entry, "--ui", ui, "--no-session", "--no-extensions", "--model", "faux/demo",
                     stdin="/exit\n")
    assert "Virgo" in result.stdout and "bye" in result.stdout
    assert "\x1b[?1049h" not in result.stdout


def test_plain_repl_permissions_summary_and_detail_aliases(project):
    result = run_cli(project, MODULE, "--ui", "plain", "--no-session", "--no-extensions",
                     "-m", "faux/demo", "--permission", "no-limit",
                     stdin="/permissions\n/permissions show\n/permissions status\n/exit\n")
    assert "Permissions: No-Limit · approval: ask\nHost · OS permissions\nWeb: on · Shell network: on" in result.stdout
    assert "Read roots:" not in result.stdout and "Write roots:" not in result.stdout
    show, status = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert show == status and show["provider"] == "host"


def test_print_bare_permissions_retains_detailed_json(project, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    assert cli.main(["-C", str(project), "--no-session", "-m", "faux/demo", "--permission", "no-limit",
                     "-p", "--format", "json", "/permissions"]) == 0
    result, telemetry = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert telemetry["type"] == "run_telemetry" and telemetry["model_calls"] == []
    assert result["type"] == "command_result"
    label, raw = result["text"].split("\n", 1)
    assert label == "No-Limit (Host)"
    detail = json.loads(raw)
    assert detail["provider"] == "host"
    assert detail["current_mode"] == detail["next_mode"] == "No-Limit"
    assert detail["web_allowed"] is True and detail["shell_network"] is True


def test_print_text_ignores_fullscreen_option(entry, project):
    result = run_cli(project, entry, "--ui", "fullscreen", "-p", "--no-session", "--no-extensions",
                     "-m", "faux/demo", stdin="hello")
    assert result.stdout.strip() == "(faux) You said: hello"


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize(("prompt", "reason"), [
    ("/unknown-command", "unknown-command"),
    ("/skill:missing", "Unknown skill 'missing'"),
    ("blocked prompt", "Prompt blocked by hook: request rejected"),
])
def test_rejected_print_prompt_cannot_return_an_answer_from_a_resumed_session(
    project, monkeypatch, capsys, python_command, fmt, prompt, reason,
):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    args = ["-p", "-C", str(project), "-m", "faux/test", "--permission", "no-limit", "--format", fmt]
    faux.script("test", faux.reply("prior answer"))
    assert cli.main([*args, "first question"]) == 0
    capsys.readouterr()
    if prompt == "blocked prompt":
        hook = python_command('import sys\nprint("request rejected", file=sys.stderr)\nsys.exit(2)')
        settings = {"hooks": {"UserPromptSubmit": [{"command": hook}]}}
        (Path(os.environ["VIRGO_HOME"]) / "private").mkdir(parents=True, exist_ok=True)
        (Path(os.environ["VIRGO_HOME"]) / "private" / "settings.json").write_text(json.dumps(settings))

    code = cli.main([*args, "--continue", prompt])
    output = capsys.readouterr()
    assert code == 1
    assert reason in output.err
    assert "prior answer" not in output.out
    assert len(faux.CALLS["test"]) == 1


@pytest.mark.parametrize("reply", ["extension answer", None])
def test_print_accepts_input_fully_handled_by_an_extension(project, monkeypatch, capsys, reply):
    extensions = Path(os.environ["VIRGO_HOME"]) / "extensions"
    extensions.mkdir(exist_ok=True)
    (extensions / "respond.py").write_text(
        "from virgo.harness.extensions import Handled\n"
        "def setup(api):\n"
        f'    api.on("input", lambda text, session: Handled({reply!r}))\n'
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    assert cli.main(["-p", "-C", str(project), "-m", "faux/test", "--permission", "no-limit", "question"]) == 0
    assert capsys.readouterr().out.strip() == (reply or "")
    assert not faux.CALLS["test"]


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_print_fails_if_background_work_is_pending_at_the_idle_deadline(project, monkeypatch, capsys, fmt):
    from virgo.harness.session import AgentSession

    extensions = Path(os.environ["VIRGO_HOME"]) / "extensions"
    extensions.mkdir(exist_ok=True)
    (extensions / "pending.py").write_text(
        'def setup(api):\n    api.on("pending_work", lambda session: True)\n'
    )
    wait_idle = AgentSession.wait_idle
    monkeypatch.setattr(AgentSession, "wait_idle", lambda session: wait_idle(session, timeout=0.01))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    faux.script("test", faux.reply("working in the background"))
    code = cli.main(["-p", "--format", fmt, "-C", str(project), "-m", "faux/test",
                     "--permission", "no-limit", "start"])
    output = capsys.readouterr()
    assert code == 1
    assert "pending" in output.err.lower()
    if fmt == "text":
        assert not output.out
    else:
        assert json.loads(output.out.splitlines()[-1])["complete"] is False


@pytest.mark.skipif(os.name != "posix", reason="requires SIGINT delivery to a PID and POSIX process groups")
def test_print_sigint_cleans_live_process_group_and_skips_queued_shell(project, python_command, monkeypatch):
    monkeypatch.setenv("VIRGO_SHELL", "/bin/bash")
    payload = python_command(
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "slot = sys.argv[1]\n"
        "Path(f'started-{slot}-{os.getpid()}').touch()\n"
        "time.sleep(20)\n"
        "Path(f'late-{slot}').touch()\n"
    )
    calls = [("bash", {"command": f"exec {payload} {slot}"}) for slot in ("one", "two")]
    # Only the provider is scripted. The second process must see the saved tool calls.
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

    def started_pids():
        return {int(path.name.rsplit("-", 1)[1]) for path in project.glob("started-*")}

    reaped = set()
    with subprocess.Popen(
        [*argv, "start"],
        cwd=project,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as proc:
        try:

            wait_until(lambda: any(project.glob("started-one-*")) or proc.poll() is not None, timeout=15)
            assert proc.poll() is None, proc.stdout.read()
            pids = started_pids()
            assert len(pids) == 1 and not list(project.glob("started-two-*"))
            for pid in pids:
                assert os.getpgid(pid) == pid  # exec made the payload the live group leader

            start = time.monotonic()
            proc.send_signal(signal.SIGINT)
            try:
                code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pytest.fail("Virgo was still running 5.0s after SIGINT with a live shell and a queued call")
            assert time.monotonic() - start < 5.0
            assert code == 130, proc.stdout.read()
            for pid in pids:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
                with pytest.raises(ProcessLookupError):
                    os.killpg(pid, 0)
                reaped.add(pid)
            assert not list(project.glob("late-*"))

            resumed = subprocess.run(
                [*argv, "--continue", "resume"],
                cwd=project,
                input="",
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            assert resumed.stdout.strip() == "resumed interrupted batch"
            assert started_pids() == pids
            assert not list(project.glob("late-*"))
        finally:
            # A failed cancellation (including replay on resume) must not leave a payload running.
            for pid in started_pids() - reaped:
                with suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            proc.kill()


@pytest.mark.parametrize(("responses", "expected"), [
    pytest.param([faux.reply("inter", stop_reason="length"), faux.reply("face")],
                 "interface", id="one-continuation"),
    pytest.param([faux.reply("def get_", stop_reason="length"), faux.reply("value():\n", stop_reason="length"),
                  faux.reply("    return 42")], "def get_value():\n    return 42", id="two-continuations"),
    pytest.param([faux.reply(thinking="reasoning", stop_reason="length"), faux.reply("done")],
                 "done", id="thinking-only"),
    pytest.param([faux.reply("Looking for files", stop_reason="length"),
                  faux.reply(tools=[("glob", {"pattern": "*"})]), faux.reply("Found the files.")],
                 "Found the files.", id="tool-result"),
])
def test_print_text_after_length_continuation(project, monkeypatch, capsys, responses, expected):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    faux.script("limited", *responses)
    code = cli.main(["-p", "--format", "text", "--no-session", "-C", str(project),
                     "--permission", "no-limit", "-m", "faux/limited", "hello"])
    assert code == 0
    assert capsys.readouterr().out == expected + "\n"


def test_print_text_after_auto_compaction_of_length_fragment(project, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    (Path(os.environ["VIRGO_HOME"]) / "private").mkdir(parents=True, exist_ok=True)
    (Path(os.environ["VIRGO_HOME"]) / "private" / "settings.json").write_text(json.dumps({
        "compaction": {"triggerTokens": 50_000, "keepRecentTokens": 1},
    }))
    seen = install_responses(
        monkeypatch,
        AssistantMessage([TextContent("inter")], stop_reason="length", usage=Usage(input=50_000)),
        AssistantMessage([TextContent("Earlier progress")]),
        AssistantMessage([TextContent("face")]),
    )
    code = cli.main(["-p", "--format", "text", "-C", str(project),
                     "--permission", "no-limit", "-m", "faux/limited", "hello"])

    continuation = seen[-1][1].messages
    assert continuation[0].kind == "summary"
    assert not any(isinstance(message, AssistantMessage) for message in continuation)
    assert code == 0
    assert capsys.readouterr().out == "interface\n"


@pytest.mark.parametrize(("fmt", "language", "partial", "prefix", "warning"), [
    ("text", "en", "unfinished", "virgo: ", "output token limit"),
    ("json", "zh-CN", "", "virgo：", "输出 token 上限"),
])
def test_print_reports_incomplete_response_after_length_continuations(project, monkeypatch, capsys,
                                                                       fmt, language, partial, prefix, warning):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    truncated = faux.reply(partial, thinking="reasoning", stop_reason="length")
    faux.script("limited", truncated, truncated, truncated)
    code = cli.main(["-p", "--format", fmt, "--language", language, "--no-session", "-C", str(project),
                     "--permission", "no-limit", "-m", "faux/limited", "hello"])
    output = capsys.readouterr()
    assert code == 1
    requests = faux.CALLS["limited"]
    assert len(requests) == 3
    if not partial:
        assert requests[1]["messages"][-1]["content"] != requests[2]["messages"][-1]["content"]
    assert prefix in output.err and warning in output.err
    if fmt == "text":
        assert output.out == ""
    else:
        events = [json.loads(line) for line in output.out.splitlines()]
        assert events[-2]["type"] == "agent_end"
        assert events[-1]["type"] == "run_telemetry"


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_print_reports_search_paused_after_continuations(project, monkeypatch, capsys, fmt):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    faux.script("pausing", *[faux.reply(stop_reason="pause_turn") for _ in range(4)])
    code = cli.main(["-p", "--format", fmt, "--no-session", "-C", str(project),
                     "--permission", "no-limit", "-m", "faux/pausing", "Research this"])
    output = capsys.readouterr()
    assert len(faux.CALLS["pausing"]) == 4
    assert code == 1
    assert "Send another message to resume" in output.err
    if fmt == "text":
        assert output.out == ""
    else:
        events = [json.loads(line) for line in output.out.splitlines()]
        messages = [event["message"] for event in events if event["type"] == "message_end"]
        assert messages[-1]["stop_reason"] == "search_paused"


@pytest.mark.parametrize("mode", ["--print", "--ui=plain"])
@pytest.mark.parametrize("scenario", ["cold", "stale", "explicit_budget", "unavailable", "missing_output"])
def test_first_request_uses_server_capacity(project, monkeypatch, capsys, mode, scenario):
    calls = []
    capacities = []

    def reply(request):
        if request["json"] is None:
            calls.append(request["path"])
            row = {"id": "active", "context_window": 1048576}
            if scenario != "missing_output":
                row["max_output_tokens"] = 393216
            return {"status": 503 if scenario == "unavailable" else 200,
                    "content_type": "application/json", "body": json.dumps({"data": [row]}).encode()}
        calls.append((request["path"], request["json"]["max_tokens"]))
        return {"body": sse([chat_chunk({"content": "ok"}, finish="stop", model="active", chunk_id="chat-test")])}

    build = openai.build_params

    def capture(model, context, options):
        capacities.append(model.context_window)
        return build(model, context, options)

    monkeypatch.setattr(openai, "build_params", capture)

    def run_repl(session, ui, broker, initial):
        try:
            session.prompt(initial)
        finally:
            session.shutdown()

    monkeypatch.setattr("virgo.cli.repl.run_repl", run_repl)
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    with fake_api(replies=reply) as server:
        url = server["url"]
        home = Path(os.environ["VIRGO_HOME"])
        providers = {"local": {"api": "openai", "baseUrl": url, "apiKey": "fixture"}}
        model = resolve_model("local/active", providers)
        if scenario != "cold":
            write_metadata(cache_path(home, model), [
                CatalogModel(model.id, {"context_window": 234567, "max_tokens": 88000})
            ])
        settings = {"providers": providers}
        if scenario == "explicit_budget":
            settings["maxTokens"] = 700
        (home / "private").mkdir(parents=True, exist_ok=True)
        (home / "private" / "settings.json").write_text(json.dumps(settings))
        output = ["--format", "json"] if mode == "--print" else []
        assert cli.main([mode, *output, "--no-session", "--no-extensions", "--permission", "no-limit",
                         "-C", str(project), "-m", "local/active", "hello"]) == 0

    expected_budget = {"explicit_budget": 700, "unavailable": 88000, "missing_output": 88000}.get(scenario, 393216)
    assert calls == ["/models", ("/chat/completions", expected_budget)]
    assert capacities == [234567 if scenario == "unavailable" else 1048576]
    if mode == "--print":
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        start, = (e for e in events if e["type"] == "model_call_start")
        final, = events[-1]["model_calls"]
        assert start["output_budget"] == final["output_budget"] == {"field": "max_tokens", "value": calls[1][1]}


@pytest.mark.parametrize(("flag", "fmt"), [("-p", "text"), ("--print", "json")])
def test_print_uses_cache_without_querying_an_unconnected_or_unrelated_provider(flag, fmt, project, monkeypatch, capsys):
    model = resolve_model("deepseek/deepseek-flash")
    home = cli.Paths(project).user
    write_metadata(cache_path(home, model), [CatalogModel(model.id, {"context_window": 234567})])
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-test-key")
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    fetch_calls = []

    def fail_fetch(*_args, **_kwargs):
        fetch_calls.append(True)
        raise CatalogError("Model directory returned HTTP 401.", 401)

    monkeypatch.setattr(preferences, "fetch_model_catalog", fail_fetch)

    assert cli.main([flag, "--format", fmt, "-C", str(project), "-m", model.spec,
                     "--permission", "no-limit", "/status"]) == 0
    output = capsys.readouterr()
    assert "234,567" in output.out
    assert output.err == ""
    assert diagnostic_records(home / "logs" / "diagnostics.sqlite3") == []
    assert not fetch_calls


def terminal_environment(monkeypatch, platform, term, indicators, stdin_tty=True, stdout_tty=True):
    for name, tty in (("stdin", stdin_tty), ("stdout", stdout_tty)):
        stream = io.StringIO()
        stream.isatty = lambda tty=tty: tty
        monkeypatch.setattr(sys, name, stream)
    monkeypatch.setattr(sys, "platform", platform)
    for name in ("TERM", "WT_SESSION", "TERM_PROGRAM", "TERMINAL_EMULATOR", "ConEmuANSI", "ANSICON"):
        monkeypatch.delenv(name, raising=False)
    if term is not None:
        monkeypatch.setenv("TERM", term)
    for name, value in indicators.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize(
    ("stdin_tty", "stdout_tty", "term", "platform", "indicators", "expected"),
    [
        (True, True, "xterm-256color", "linux", {}, True),
        (False, True, "xterm-256color", "linux", {}, False),
        (True, False, "xterm-256color", "linux", {}, False),
        (True, True, None, "win32", {"WT_SESSION": "session-id"}, True),
        (True, True, "", "win32", {"WT_SESSION": "session-id"}, True),
        (False, True, None, "win32", {"WT_SESSION": "session-id"}, False),
        (True, False, None, "win32", {"WT_SESSION": "session-id"}, False),
        (True, True, "dumb", "win32", {"WT_SESSION": "session-id"}, False),
        (True, True, "unknown", "win32", {"TERM_PROGRAM": "vscode"}, False),
        (True, True, None, "win32", {"TERM_PROGRAM": "vscode"}, True),
        (True, True, "", "win32", {"TERM_PROGRAM": "WezTerm"}, True),
        (True, True, None, "win32", {"TERM_PROGRAM": "Dumb"}, False),
        (True, True, None, "win32", {"TERM_PROGRAM": "UNKNOWN"}, False),
        (True, True, None, "win32", {"TERMINAL_EMULATOR": "JetBrains-JediTerm"}, True),
        (True, True, None, "win32", {"ConEmuANSI": "on"}, True),
        (True, True, None, "win32", {"ConEmuANSI": "OFF"}, False),
        (True, True, None, "win32", {"ANSICON": "1"}, True),
        (True, True, None, "win32", {}, False),
        (True, True, None, "linux", {"WT_SESSION": "session-id"}, False),
    ],
)
def test_fullscreen_terminal_detection(monkeypatch, stdin_tty, stdout_tty, term, platform, indicators, expected):
    terminal_environment(monkeypatch, platform, term, indicators, stdin_tty, stdout_tty)
    assert cli._fullscreen_available() is expected


@pytest.mark.parametrize(
    ("platform", "term", "indicators", "vt_supported", "expected"),
    [
        ("win32", None, {}, True, True),
        ("win32", "", {}, True, True),
        ("win32", None, {}, False, False),
        ("win32", "dumb", {}, True, False),
        ("win32", None, {"TERM_PROGRAM": "dumb"}, True, False),
        ("win32", None, {"TERM_PROGRAM": "unknown"}, True, False),
        ("linux", None, {}, True, False),
    ],
)
def test_fullscreen_windows_vt_console_fallback(monkeypatch, platform, term, indicators, vt_supported, expected):
    terminal_environment(monkeypatch, platform, term, indicators)
    monkeypatch.setattr(cli, "_windows_console_supports_vt", lambda: vt_supported)
    assert cli._fullscreen_available() is expected


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 console mode probe")
@pytest.mark.parametrize(
    ("in_init", "out_init", "fail_on", "expected", "expected_sets"),
    [
        (0x0207, 0x0007, None, True, []),
        (0x0007, 0x0003, None, True, [(200, 0x0007), (100, 0x0207), (100, 0x0007), (200, 0x0003)]),
        (0x0007, 0x0003, 100, False, [(200, 0x0007), (100, 0x0207), (200, 0x0003)]),
        (0x0007, 0x0003, 200, False, [(200, 0x0007)]),
        (None, 0x0003, None, False, []),
    ],
    ids=["already-vt", "enable-and-restore", "stdin-vt-fails-restores-stdout", "stdout-vt-fails", "not-console"],
)
def test_windows_console_vt_probe_restores_modes(monkeypatch, in_init, out_init, fail_on, expected, expected_sets):
    import ctypes
    import msvcrt

    sets = []
    modes = {100: in_init, 200: out_init}

    def get_mode(handle, pointer):
        if modes[handle] is None:
            return False
        pointer._obj.value = modes[handle]
        return True

    def set_mode(handle, mode):
        sets.append((handle, mode))
        return handle != fail_on

    kernel = SimpleNamespace(GetConsoleMode=get_mode, SetConsoleMode=set_mode)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(fileno=lambda: 10))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(fileno=lambda: 20))
    monkeypatch.setattr(msvcrt, "get_osfhandle", lambda fd: 100 if fd == 10 else 200)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel)
    assert cli._windows_console_supports_vt() is expected
    assert sets == expected_sets


@pytest.mark.parametrize("ui", ["auto", "fullscreen"])
@pytest.mark.parametrize(
    ("session_args", "expected_session", "pick_session"),
    [
        ([], "new", False),
        (["-r"], "new", True),
        (["-r", "saved.jsonl"], Path("saved.jsonl"), False),
        (["-c", "-r"], "continue", False),
        (["--no-session", "-r"], None, False),
    ],
)
def test_fullscreen_route_and_resume_picker(monkeypatch, ui, session_args, expected_session, pick_session):
    calls = {}
    session = object()
    bridge = ModuleType("virgo.cli.tui.bridge")
    bridge.FullscreenUI = object
    tui = ModuleType("virgo.cli.tui")

    def make_session(cwd, **kwargs):
        calls["kwargs"] = kwargs
        return session

    def run_fullscreen(actual_session, actual_ui, *, initial, pick_session):
        calls["run"] = (actual_session, actual_ui, initial, pick_session)
        return 17

    tui.run_fullscreen = run_fullscreen
    monkeypatch.setitem(sys.modules, "virgo.cli.tui", tui)
    monkeypatch.setitem(sys.modules, "virgo.cli.tui.bridge", bridge)
    monkeypatch.setattr("virgo.harness.session.AgentSession", make_session)
    monkeypatch.setattr(cli, "_fullscreen_available", lambda: True)
    monkeypatch.setattr(cli, "_pick_session", lambda _: pytest.fail("plain picker must not run"))

    assert cli.main(["--ui", ui, "initial prompt", *session_args]) == 17
    assert calls["kwargs"]["session"] == expected_session
    assert calls["run"] == (session, calls["kwargs"]["ui"], "initial prompt", pick_session)


@pytest.mark.parametrize(("mode", "damage"), [
    ("continue", "torn"), ("path", "torn"), ("continue", "corrupt"), ("path", "corrupt"), ("continue", "empty-dir"),
])
def test_print_resume_reports_recovery_on_stderr(project, monkeypatch, capsys, mode, damage):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    directory = cli.Paths(project).sessions
    path = directory / "20250101-000000_latest" / "session.jsonl"
    directory.mkdir(parents=True)
    if damage != "empty-dir":
        older = directory / "20250101-000000_older" / "session.jsonl"
        write_legacy_session(older, project, "2025-01-01")
        os.utime(older, (100, 100))
        write_legacy_session(path, project, "2025-01-02", "prior question")
        original = path.read_bytes() + TORN_MESSAGE + (b"\n" if damage == "corrupt" else b"")
        path.write_bytes(original)
    faux.script("test", faux.reply("answer"))
    arg = ["--continue"] if mode == "continue" else ["-r", str(path)]
    code = cli.main(["-p", "--format", "json", "--language", "en", "--permission", "no-limit",
                     "-C", str(project), "-m", "faux/test", *arg, "next question"])
    output = capsys.readouterr()
    if damage == "corrupt":
        assert code == 2 and output.out == "" and not faux.CALLS["test"]
        assert str(path) in output.err and "line 3" in output.err
        assert path.read_bytes() == original and set(directory.glob("*/session.jsonl")) == {path, older}
        return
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

def test_json_telemetry_counts_dispatched_requests_and_local_tools(project, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    faux.script("telemetry", faux.reply(tools=[("glob", {"pattern": "*"})]), faux.reply("done"))
    assert cli.main(["-p", "--format", "json", "--no-session", "-C", str(project),
                     "--permission", "no-limit", "-m", "faux/telemetry", "hello"]) == 0
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record["type"] == "run_telemetry" and record["complete"] is True
    assert len(record["model_calls"]) == 2
    assert len({call["id"] for call in record["model_calls"]}) == 2
    assert all(call["usage_source"] == "synthetic" for call in record["model_calls"])
    assert all(call["usage"]["input_tokens"] is None for call in record["model_calls"])
    assert record["tool_calls"] == record["tool_executions"] == 1


@pytest.mark.parametrize("background", [False, True])
def test_print_delegated_completion_waits_for_foreground_and_background(project, monkeypatch, capsys, background):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    deliveries = []

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            return faux.reply("Child finding.")
        for message in ctx.messages:
            if "Child finding." in message.text():
                deliveries.append(message.role)
                return faux.reply("Integrated the finding.")
        if any(message.role == "toolResult" for message in ctx.messages):
            return faux.reply("Started the review.")
        return tool_reply("agent", {"description": "Review", "prompt": "Inspect the report.", "background": background})

    faux.handler("test", respond)
    code = cli.main(["-p", "--format", "json", "-C", str(project), "-m", "faux/test",
                     "--permission", "no-limit", "delegate"])
    output = capsys.readouterr()
    assert code == 0, output.err
    assert json.loads(output.out.splitlines()[-1])["complete"] is True
    assert deliveries == ["user" if background else "toolResult"]
