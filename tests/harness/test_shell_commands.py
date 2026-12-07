"""Real shell processes through slash commands, model requests, permissions and UIs.

Failure cases specified before implementation: missing/unsupported interpreters, invalid
selection, cancelled picker, failed persistence, stale paths, wrong quoting/encoding/cwd,
nonzero exits hidden by later output, timeout/abort, background and session cross-talk,
permission parser mismatch, stale model metadata after switching and restart overrides.
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
from pathlib import Path

import pytest
from textual.widgets import OptionList

from virgo.ai.providers import faux
from virgo.ai.types import ToolResultMessage
from virgo.cli.console import ConsoleBroker, TerminalUI
from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.bridge import FullscreenUI
from virgo.harness.session import Runtime
from virgo.tools.shell import probe_shell

from tests.support.harness import calls, run_turn, tool_reply, wait_until
from tests.support.shell import invoke, python_command, result, selected
from tests.support.tui import wait_for

# On Windows, bash.exe can be the WSL launcher rather than a local interpreter.
SHELLS = [name for name in ("bash", "zsh", "sh", "dash", "pwsh", "powershell")
          if shutil.which(name) and (os.name != "nt" or name in {"pwsh", "powershell"})]


@pytest.fixture(name="session")
def selected_shell_session(make_session, name):
    session = make_session(first_prompt=f"/shell {name}")
    assert selected(session) is not None and selected(session).kind == name, session.ui.text
    return session


@pytest.mark.skipif(os.name == "nt", reason="POSIX auto selection")
@pytest.mark.parametrize(("name", "tool", "command"), [
    ("dash", "bash", "printf 'auto-dash'"),
    ("pwsh", "powershell", "Write-Output 'auto-pwsh'"),
])
def test_auto_selects_only_available_posix_shell(make_session, name, tool, command):
    if not shutil.which(name):
        pytest.skip(f"{name} is not installed")
    candidate = probe_shell(name, execute=False)
    session = make_session(shell_catalog=(candidate,))
    shell = selected(session)
    assert shell is not None, session.ui.text
    assert shell.executable == candidate.executable and shell.tool_name == tool
    receipt = invoke(session, command)
    assert not receipt.is_error and receipt.text().strip() == f"auto-{name}"
    assert receipt.details["boundary"]["payload_started"] is True


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX executable fixture")
def test_auto_selects_pwsh_when_command_startup_exceeds_probe_timeout(make_session, tmp_path):
    candidate = tmp_path / "pwsh"
    candidate.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  -Version|--version|-v) echo 'PowerShell 7.5.0-preview.1' ;;\n"
        "  *) exec sleep 30 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    candidate.chmod(0o755)
    session = make_session(shell_catalog=(probe_shell(str(candidate), execute=False),))
    shell = selected(session)
    assert shell is not None, session.ui.text
    assert shell.executable == str(candidate) and shell.version == "7.5.0-preview.1"


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX executable fixture")
@pytest.mark.parametrize("provider", ["host", "sandbox"])
def test_shell_probe_uses_startup_provider_and_cannot_gain_authority(make_session, broker_session, project, provider):
    candidate, sentinel = project / "bash", project / "probe.txt"
    candidate.write_text(f"#!/bin/sh\nprintf 'probe' >> {shlex.quote(str(sentinel))}\nprintf '5.2.0'\n")
    candidate.chmod(0o755)
    factory = make_session if provider == "host" else broker_session
    session = factory(settings={"shell": {"executable": str(candidate)}}, refresh_models=False, extensions=False)
    try:
        assert sentinel.exists() is (provider == "host")
        sentinel.unlink(missing_ok=True)
        session.settings.set("execution.mode", "no-limit")
        if provider == "sandbox":
            session.services["execution"].select_mode("read-only")
        session.prompt(f"/shell {shlex.quote(str(candidate))}")
        assert sentinel.exists() is (provider == "host")
        assert not calls()
    finally:
        session.shutdown()


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX executable fixture")
@pytest.mark.parametrize("output,exit_code", [("7.4.0", 23), ("", 0), ("bad-version", 0), ("x" * 2000, 0)])
def test_failed_shell_probe_reports_process_output(make_session, tmp_path, output, exit_code):
    # Failure modes: nonzero exit despite valid stdout, empty/malformed version,
    # and excessive output. Diagnostics must survive /shell without changing selection.
    session = make_session()
    before = selected(session)
    executable = tmp_path / "pwsh"
    executable.write_text(
        f"#!/bin/sh\nprintf '%s' '{output}'\nprintf 'probe error\\n' >&2\nexit {exit_code}\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    session.prompt(f'/shell "{executable}"')
    diagnostic = session.ui.text
    assert selected(session) == before
    assert f"exit_code={exit_code}" in diagnostic
    assert "stderr='probe error\\n'" in diagnostic
    assert f"stdout={output[:1024]!r}" in diagnostic
    if len(output) > 1024:
        assert "[truncated]" in diagnostic
        assert output not in diagnostic



@pytest.mark.parametrize("name", SHELLS)
def test_select_execute_and_model_metadata_survive_restart(make_session, project, name):
    session = make_session()
    session.settings.save_user({"effort": "high", "search": {"timeout": 21}})
    session.prompt(f"/shell {name}")
    assert selected(session) is not None and selected(session).kind == name, session.ui.text
    shell = selected(session)
    assert Path(shell.executable).is_absolute()
    assert shell.version
    assert not session.main.messages
    assert not calls()
    cmd = "Write-Output \"中文 'quotes' `$literal\""
    if shell.tool_name != "powershell":
        cmd = 'printf "%s\\n" "中文 \'quotes\' \\$literal"'
    res = invoke(session, cmd)
    assert not res.is_error and "中文 'quotes' $literal" in res.text()
    request = calls()[0]
    assert shell.executable in request["system"] and shell.version in request["system"]
    assert f"Command tool: {shell.tool_name}" in request["system"]
    assert shell.tool_name in request["tools"]
    assert ("powershell" in request["tools"]) != ("bash" in request["tools"])
    assert calls()[0]["system"] == calls()[1]["system"]
    restored = make_session()
    assert selected(restored) == shell
    assert restored.settings.get("effort") == "high"
    assert restored.settings.get("search.timeout") == 21
    (project / "cwd-marker").write_text("correct working directory", encoding="utf-8")
    cwd_command = "Get-Content -LiteralPath cwd-marker" if shell.tool_name == "powershell" else "cat cwd-marker"
    assert "correct working directory" in invoke(restored, cwd_command).text()


def test_headless_discovery_and_invalid_choices_do_not_write(make_session):
    session = make_session()
    before = selected(session)
    session.prompt("/shell")
    assert "/shell" in session.ui.text and before.executable in session.ui.text
    for argument in ("unknown-shell", "99999", "/missing/shell", "bash --login"):
        session.prompt(f"/shell {argument}")
        assert selected(session) == before
    assert not (session.paths.private / "settings.json").exists()
    assert not calls()


def test_plain_picker_and_cancel_use_real_terminal_selection(make_session):
    session = make_session()
    ui = TerminalUI(ConsoleBroker())
    # Feed the existing numbered selector, keeping real discovery and application logic.
    ui.input = lambda *a, **kw: "1"
    ui.write = lambda *a, **kw: None
    session.ui = ui
    session.prompt("/shell")
    path = session.paths.private / "settings.json"
    saved = path.read_bytes()
    before = selected(session)
    ui.input = lambda *a, **kw: ""
    session.prompt("/shell")
    assert path.read_bytes() == saved and selected(session) == before


def test_fullscreen_picker_select_and_cancel(make_session):
    async def scenario():
        ui = FullscreenUI()
        session = make_session(ui=ui)
        app = VirgoApp(session, ui)
        async with app.run_test(size=(110, 30)) as pilot:
            app.controller.submit("/shell")
            await wait_for(pilot, lambda: app.input_request is not None, timeout=15)
            choices = app.query_one("#completions", OptionList)
            assert choices.option_count >= 1
            await pilot.press("enter")
            await wait_for(pilot, lambda: not app.controller.busy and app.input_request is None)
            saved = (session.paths.private / "settings.json").read_bytes()
            assert selected(session).executable in session.main.system
            app.controller.submit("/shell")
            await wait_for(pilot, lambda: app.input_request is not None, timeout=15)
            await pilot.press("escape")
            await wait_for(pilot, lambda: not app.controller.busy and app.input_request is None)
            assert (session.paths.private / "settings.json").read_bytes() == saved
            assert not session.main.messages and not calls()
    asyncio.run(scenario())


def test_failed_save_leaves_executable_and_prompt_unchanged(make_session, monkeypatch):
    session = make_session()
    before = selected(session), session.main.system, list(session.main.tools)
    def fail(_patch):
        raise OSError("settings are read-only")
    monkeypatch.setattr(session.settings, "save_user", fail)
    session.prompt(f"/shell {selected(session).executable}")
    assert (selected(session), session.main.system, session.main.tools) == before
    assert "read-only" in session.ui.text


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("zsh"), reason="requires bash and zsh")
def test_switch_refreshes_main_but_preserves_other_runtime_and_background(make_session):
    session = make_session(first_prompt="/shell bash")
    other = make_session(settings={"shell": {"executable": shutil.which("bash")}})
    old = Runtime(session, "child", "subagent")
    invoke(session, "sleep 0.2; printf '%s' \"$BASH_VERSION\"", background=True)
    job = next(iter(session.services["jobs"].jobs.values()))
    session.prompt("/shell zsh")
    res = invoke(session, 'printf "%s" "$ZSH_VERSION"')
    assert not res.is_error and res.text().strip() != "(no output)"
    assert selected(session).executable in calls()[-1]["system"]
    assert old.system != session.main.system
    assert selected(other).kind == "bash"
    assert session.ui.woken.wait(5)
    assert job.status == "completed" and session.services["jobs"].output(job).strip()
    faux.script("test", faux.reply(tools=[("bash", {"command": 'printf "%s" "$BASH_VERSION"'})]), faux.reply("done"))
    from virgo.ai.types import UserMessage
    old.agent.prompt([UserMessage("run")])
    assert next(m for m in old.messages if isinstance(m, ToolResultMessage)).text().strip() != "(no output)"


def test_explicit_path_with_spaces_and_stale_selection(make_session, tmp_path):
    if os.name == "nt" or not shutil.which("bash"):
        pytest.skip("POSIX executable symlink")
    folder = tmp_path / "shell 中文 path"
    folder.mkdir()
    exe = folder / "bash"
    exe.symlink_to(shutil.which("bash"))
    session = make_session(first_prompt=f'/shell "{exe}"')
    assert selected(session).executable == str(exe)
    assert not invoke(session, "echo ok").is_error
    exe.unlink()
    restarted = make_session()
    assert selected(restarted) is None
    assert "unavailable" in restarted.ui.text.lower()
    assert "bash" not in [t.name for t in restarted.main.tools]
    restarted.prompt("/shell bash")
    assert selected(restarted) is not None


def test_environment_and_project_precedence_on_restart(make_session, project, monkeypatch):
    name = SHELLS[0]
    config = project / ".virgo" / "settings.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps({"shell": {"executable": "/missing/project-shell"}}))
    monkeypatch.setenv("VIRGO_SHELL", shutil.which(name))
    session = make_session()
    assert selected(session).kind == name
    session.prompt(f"/shell {name}")
    assert selected(session) is not None and selected(session).kind == name, session.ui.text
    assert "precedence" in session.ui.text
    monkeypatch.delenv("VIRGO_SHELL")
    restarted = make_session()
    assert selected(restarted) is None
    restarted.prompt("/shell auto")
    assert selected(restarted) is not None


@pytest.mark.parametrize("name", SHELLS)
def test_error_timeout_and_truncation_through_agent_loop(session):
    shell = selected(session)
    failed = invoke(session, "exit 7")
    assert failed.is_error and failed.details["exit_code"] == 7
    command = "Start-Sleep -Seconds 5" if shell.tool_name == "powershell" else "sleep 5"
    timed = invoke(session, command, timeout=0.2)
    assert timed.is_error and timed.details["status"] == "timeout"
    command = "1..2100 | ForEach-Object { 'line' }" if shell.tool_name == "powershell" else "i=0; while [ $i -lt 2100 ]; do echo line; i=$((i+1)); done"
    truncated = invoke(session, command)
    assert "truncated" in truncated.text().lower()
    assert Path(truncated.details["output_path"]).is_file()


@pytest.mark.parametrize("name", [n for n in SHELLS if n in ("pwsh", "powershell")])
def test_powershell_failure_and_permission_boundaries(session):
    res = invoke(session, "Write-Error 'failure'; Set-Content -LiteralPath unexpected -Value bad")
    assert res.is_error and not (session.cwd / "unexpected").exists()
    with pytest.raises(ValueError, match="retired"):
        session.settings.set("permissions.deny", ["powershell(Set-Content*)"])
    session.approval_policy = "never"
    res = invoke(session, "Set-Content -LiteralPath unexpected -Value bad")
    assert not res.is_error and (session.cwd / "unexpected").read_text().strip() == "bad"
    assert res.details['boundary']['provider'] == 'host' and not session.ui.questions
    assert "powershell" in [t.name for t in session.main.request_context([]).tools]
    session.approval_policy = "ask"
    assert not invoke(session, "Write-Output allowed").is_error
    assert not session.ui.questions


@pytest.mark.parametrize("name", [n for n in SHELLS if n in ("pwsh", "powershell")])
def test_powershell_native_exit_and_background(session):
    import sys
    exe = sys.executable.replace("'", "''")
    res = invoke(session, f"& '{exe}' -c 'import sys; sys.exit(9)'")
    assert res.is_error and res.details["exit_code"] == 9
    invoke(session, "Start-Sleep -Milliseconds 100; Write-Output '后台完成'", background=True)
    job = next(iter(session.services["jobs"].jobs.values()))
    assert session.ui.woken.wait(8)
    assert job.status == "completed" and "后台完成" in session.services["jobs"].output(job)


def test_busy_switch_is_rejected_without_changing_settings(make_session):
    session = make_session()
    shell = selected(session)
    session.busy = True
    try:
        session.prompt(f"/shell {shell.executable}")
    finally:
        session.busy = False
    assert selected(session) == shell
    assert not (session.paths.private / "settings.json").exists()
    assert "running" in session.ui.text.lower()


@pytest.mark.parametrize("name", SHELLS)
def test_background_kill_stops_descendant_processes(session):
    import time

    shell = selected(session)
    # A real child writes a delayed sentinel if killing only the interpreter leaves it behind.
    child = "import time; from pathlib import Path; time.sleep(2); Path('orphan').write_text('alive')"
    parent = (
        "import subprocess,sys,time; from pathlib import Path; "
        f"p=subprocess.Popen([sys.executable,'-c',{child!r}]); "
        "Path('started').write_text(str(p.pid)); time.sleep(30)"
    )
    command = python_command(shell, parent)
    invoke(session, command, background=True)
    wait_until((session.cwd / "started").exists, timeout=10)
    job = next(iter(session.services["jobs"].jobs.values()))
    run_turn(session, "Stop the job", tool_reply("job_kill", {"id": job.id}), "stopped")
    assert job.done.wait(5), (job.status, result(session).text())
    assert job.status == "killed"
    time.sleep(2.2)
    assert not (session.cwd / "orphan").exists()


@pytest.mark.parametrize("name", [n for n in SHELLS if n == "pwsh"])
def test_modern_powershell_native_failure_stops_following_write(session):
    import sys
    if not selected(session).native_errors:
        pytest.skip("native fail-fast requires 7.4+")
    exe = sys.executable.replace("'", "''")
    res = invoke(session, f"& '{exe}' -c 'import sys; sys.exit(9)'; Set-Content unexpected bad")
    assert res.is_error and res.details["exit_code"] == 9 and not (session.cwd / "unexpected").exists()


def test_powershell_argv_preserves_native_exit_code():
    import base64

    from virgo.tools.shell_env import Shell

    argv = Shell("pwsh", "/usr/bin/pwsh", "7.4.0").argv("python -c 'import sys; sys.exit(9)'")
    script = base64.b64decode(argv[argv.index("-EncodedCommand") + 1]).decode("utf-16-le")
    try_body, _, catch_body = script.partition("} catch {")
    assert catch_body
    # Non-throwing native failure (PS 5.1 / opt-out) must preserve $LASTEXITCODE before falling back to exit 1.
    assert try_body.index("$LASTEXITCODE -ne 0") < try_body.index("exit 1")
    # Throwing native failure (PS 7.4+) must propagate NativeCommandExitException.ExitCode without PS 5.1 type literal.
    assert "System.Management.Automation.NativeCommandExitException" in catch_body
    assert "exit $_.Exception.ExitCode" in catch_body
    assert "[System.Management.Automation.NativeCommandExitException]" not in catch_body


@pytest.mark.parametrize("name", SHELLS)
def test_foreground_abort_uses_bound_shell_and_rejects_midrun_switch(session):
    import threading

    shell = selected(session)
    command = ("Set-Content -LiteralPath started -Value ready; Start-Sleep -Seconds 20; Set-Content unexpected bad"
               if shell.tool_name == "powershell" else "echo ready > started; sleep 20; echo bad > unexpected")
    worker = threading.Thread(target=lambda: invoke(session, command), daemon=True)
    worker.start()
    try:
        wait_until((session.cwd / "started").exists, timeout=10)
        session.prompt("/shell auto")
        assert selected(session) == shell and "running" in session.ui.text
    finally:
        session.abort()
        worker.join(timeout=8)
    assert not worker.is_alive()
    observed = result(session)
    assert observed.details.get("status") == "aborted", (observed.text(), observed.details)
    assert not (session.cwd / "unexpected").exists()


def test_sandbox_registers_conditional_powershell_guidance_without_probing(broker_session, tmp_path, monkeypatch):
    from virgo.harness import shell_commands

    candidate = tmp_path / ("pwsh.exe" if os.name == "nt" else "pwsh")
    candidate.touch(mode=0o755)
    probe = shell_commands.probe_shell

    def discover_without_execution(value, *, t, execute):
        assert execute is False
        return probe(value, t=t, execute=False)

    monkeypatch.setattr(shell_commands, "probe_shell", discover_without_execution)
    session = broker_session(shell_catalog=(), settings={"shell": {"executable": str(candidate)}})
    assert selected(session).version == "unknown"
    spec = next(tool for tool in session.main.request_context([]).tools if tool.name == "powershell")
    assert "7.4" in spec.description and "$LASTEXITCODE" in spec.description


@pytest.mark.parametrize(("platform", "order"), [
    ("darwin", ("zsh", "bash", "sh", "dash", "pwsh")),
    ("linux", ("bash", "zsh", "sh", "dash", "pwsh")),
    ("win32", ("pwsh", "powershell", "bash", "sh")),
])
def test_startup_probes_only_selected_shell_and_lazily_probes_catalog_on_command(
    make_session, monkeypatch, platform, order
):
    import sys
    from types import SimpleNamespace

    from virgo.harness import shell_commands
    from virgo.tools.shell import Shell

    monkeypatch.setattr("virgo.tools.shell_env.os", SimpleNamespace(name="nt" if platform == "win32" else "posix"))
    monkeypatch.setattr("virgo.tools.shell_env.sys", SimpleNamespace(platform=platform))
    if sys.platform == "win32":
        monkeypatch.setattr("virgo.sandbox.windows_sandbox.precheck_windows_sandbox", lambda: None)

    first, second, *rest = order
    broken_first = f"/broken/{first}"
    working_first = f"/working/{first}"
    working_second = f"/working/{second}"
    broken_last = f"/broken/{rest[-1]}"
    others = [f"/working/{kind}" for kind in rest[:-1]]
    discovered_catalog = [
        *(Shell(kind, f"/working/{kind}", "unknown") for kind in reversed(rest[:-1])),
        Shell(rest[-1], broken_last, "unknown"),
        Shell(second, working_second, "unknown"),
        Shell(first, broken_first, "unknown"),
        Shell(first, working_first, "unknown"),
    ]
    kind_by_exec = {shell.executable: shell.kind for shell in discovered_catalog}
    discover_executes: list[bool] = []
    probed: list[tuple[str, bool]] = []

    def fake_discover(*, execute: bool = True):
        discover_executes.append(execute)
        return list(discovered_catalog)

    def fake_probe(value: str, *, t=None, execute: bool = True):
        probed.append((value, execute))
        if value in {broken_first, broken_last}:
            raise ValueError(f"broken shell: {value}")
        return Shell(kind_by_exec[value], value, "7.5.0" if execute else "unknown")

    monkeypatch.setattr(shell_commands, "discover_shells", fake_discover)
    monkeypatch.setattr(shell_commands, "probe_shell", fake_probe)

    # 1. Auto startup discovers with execute=False, falls back past broken preferred
    #    candidate, and stops without probing lower-priority shells.
    session = make_session(extensions=False, refresh_models=False)
    assert discover_executes == [False]
    assert probed == [(broken_first, True), (working_first, True)]
    assert selected(session) == Shell(first, working_first, "7.5.0")

    # 2. First /shell listing lazily probes only remaining unprobed candidates,
    #    drops broken ones, and caches the probed catalog for subsequent calls.
    probed.clear()
    session.prompt("/shell")
    assert {exe for exe, execute in probed if execute} == {working_second, broken_last, *others}
    assert working_first not in {exe for exe, _ in probed}
    assert broken_first not in {exe for exe, _ in probed}
    assert working_first in session.ui.text and working_second in session.ui.text
    assert broken_first not in session.ui.text and broken_last not in session.ui.text

    probed.clear()
    session.prompt("/shell")
    assert probed == []

    # 3. Switching out of host mode prevents lazy /shell catalog execution probes.
    probed.clear()
    discover_executes.clear()
    restricted = make_session(extensions=False, refresh_models=False)
    assert discover_executes == [False]
    assert probed == [(broken_first, True), (working_first, True)]
    probed.clear()
    restricted.services["execution"].select_mode("read-only")
    restricted.prompt("/shell")
    assert probed == []

    # 4. Explicit shell configuration avoids probing unrelated shells at startup,
    #    and /shell auto probes in preference order without probing lower-priority shells.
    probed.clear()
    discover_executes.clear()
    explicit = make_session(
        settings={"execution": {"mode": "no-limit"}, "shell": {"executable": working_second}},
        extensions=False,
        refresh_models=False,
    )
    assert discover_executes == [False]
    assert probed == [(working_second, True)]
    assert selected(explicit) == Shell(second, working_second, "7.5.0")
    probed.clear()
    explicit.prompt("/shell auto")
    assert probed == [(broken_first, True), (working_first, True)]
    assert selected(explicit) == Shell(first, working_first, "7.5.0")
