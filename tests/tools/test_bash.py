"""Managed shell execution: exit codes, timeouts, truncation, environment, and standard POSIX semantics."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from virgo.agent.types import ToolContext
from virgo.execution import HostContext
from virgo.execution_types import ExecutionFailed
from virgo.i18n import english
from virgo.tools import bash as bash_mod
from virgo.tools.output import MAX_BYTES, MAX_LINES, CommandOutput
from virgo.tools.shell import (
    Shell,
    default_shell,
    discover_shells,
    make_shell_tool,
    preferred_shells,
    probe_shell,
    sandbox_failure_details,
    sandbox_failure_hint,
)


def ctx(cwd: Path) -> ToolContext:
    return ToolContext("c1", cwd, threading.Event())


def run(project: Path, command: str, *, interpreter=None, timeout: float | None = None):
    chosen = interpreter or default_shell(discover_shells())
    tool = make_shell_tool(chosen, execution=lambda c: HostContext(c.cwd))
    args = {"command": command}
    if timeout is not None:
        args["timeout"] = timeout
    return tool.execute(args, ctx(project))


def _boundary(backend="seatbelt", *write_paths, read_paths=("/workspace",), network_allowed=True, unrestricted=False):
    native = {
        "read_paths": list(read_paths),
        "write_paths": list(write_paths),
        "network_allowed": network_allowed,
        "unrestricted": unrestricted,
        "web_allowed": True,
    }
    return {"provider": "sandbox", "backend": backend, "effective": {"native_process": native}}


@pytest.mark.parametrize(("platform", "order"), [
    ("darwin", ("zsh", "bash", "sh", "dash", "pwsh")),
    ("linux", ("bash", "zsh", "sh", "dash", "pwsh")),
    ("win32", ("pwsh", "powershell", "bash", "sh")),
])
def test_auto_selection_uses_platform_preference_over_discovery_order(monkeypatch, platform, order):
    monkeypatch.setattr("virgo.tools.shell_env.os", SimpleNamespace(name="nt" if platform == "win32" else "posix"))
    monkeypatch.setattr(sys, "platform", platform)
    catalog = [Shell(kind, f"/first/{kind}", "") for kind in reversed(order)] + [Shell(order[0], f"/second/{order[0]}", "")]
    ordered = preferred_shells(catalog)
    assert [(s.kind, s.executable) for s in ordered[:2]] == [(order[0], f"/first/{order[0]}"), (order[0], f"/second/{order[0]}")]
    assert tuple(s.kind for s in ordered[2:]) == order[1:]
    unique = [Shell(kind, kind, "") for kind in reversed(order)]
    for kind in order:
        selected = default_shell(unique)
        assert selected.kind == kind
        unique.remove(selected)


@pytest.mark.parametrize(("kind", "version"), [
    ("bash", "5.2.0"), ("zsh", "5.9"), ("sh", "POSIX"),
    ("pwsh", "7.5.0"), ("pwsh", "unknown"), ("powershell", "5.1.19041"),
])
def test_shell_tool_spec_descriptions_and_schema(kind, version):
    from virgo.ai.validate import validate

    tool = make_shell_tool(Shell(kind, kind, version))
    description = tool.spec().description
    assert tool.description == description
    assert tool.shell.environment() not in description
    assert "pipefail" not in description and "set -e" not in description
    if tool.shell.tool_name == "powershell":
        if version == "unknown":
            assert "7.4" in description and "$LASTEXITCODE" in description
        else:
            assert ("Cmdlet and native failures stop execution." in description) == bool(tool.shell.native_errors)
            assert ("$LASTEXITCODE" in description) != bool(tool.shell.native_errors)
    else:
        assert "Cmdlet" not in description and "$LASTEXITCODE" not in description

    with_bg = make_shell_tool(tool.shell, jobs=object()).spec().description
    assert "background=true" in with_bg

    for jobs in (None, object()):
        schema = make_shell_tool(tool.shell, jobs).spec().parameters
        expected = {"command", "timeout", "workdir", "unsandboxed"} | ({"background"} if jobs else set())
        assert schema["properties"]["unsandboxed"]["type"] == "boolean"
        assert set(schema["properties"]) == expected and schema["required"] == ["command"]
        for timeout in (0, -1, float("nan"), float("inf"), True):
            assert validate({"command": "echo ok", "timeout": timeout}, schema)[1]
        for timeout in (0.1, 3600, 7200, 86400):
            assert not validate({"command": "echo ok", "timeout": timeout}, schema)[1]


@pytest.mark.parametrize(("kind", "expected"), [
    ("bash", ["/bin/bash", "--noprofile", "--norc", "-c", "echo hi"]),
    ("zsh", ["/bin/zsh", "-f", "-c", "echo hi"]),
    ("sh", ["/bin/sh", "-c", "echo hi"]),
    ("dash", ["/bin/dash", "-c", "echo hi"]),
])
def test_posix_shell_argv_omits_errexit_and_pipefail(kind, expected):
    assert Shell(kind, f"/bin/{kind}", "1.0").argv("echo hi") == expected


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX directory permissions")
def test_discovery_continues_past_inaccessible_path_entry(tmp_path, monkeypatch):
    blocked = tmp_path / "blocked"
    blocked.mkdir(mode=0o000)
    try:
        if os.access(blocked, os.X_OK):
            pytest.skip("current user can traverse mode-000 directories")
        candidate = tmp_path / "bash"
        candidate.touch(mode=0o755)
        monkeypatch.setenv("PATH", os.pathsep.join((str(blocked), str(tmp_path))))

        shells = discover_shells(execute=False)
        assert str(candidate) in {shell.executable for shell in shells}
    finally:
        blocked.chmod(0o700)


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX signals and shell utilities")
@pytest.mark.parametrize("kind", ["bash", "zsh", "sh"])
def test_posix_shell_runs_standard_semantics_without_errexit_or_pipefail(project, kind):
    executable = shutil.which(kind)
    if not executable:
        pytest.skip(f"{kind} is not installed")
    shell = probe_shell(executable)

    for pipeline in ("yes sample | head -n 1", "cat > input <<'EOF'\nsample\nEOF\nyes sample 2>&1 | head -1"):
        early = run(project, pipeline, interpreter=shell)
        assert not early.is_error and early.details["exit_code"] == 0 and early.as_text().strip() == "sample"

    # Nonzero intermediate commands before ';' continue and return the final command's exit status.
    continued = run(project, "false; printf 'after\\n'", interpreter=shell)
    assert not continued.is_error and continued.details["exit_code"] == 0 and continued.as_text() == "after"

    no_match = run(project, "grep absent_needle /dev/null; printf 'ok\\n'", interpreter=shell)
    assert not no_match.is_error and no_match.as_text() == "ok"

    # Pipelines report the rightmost command's status by default.
    pipe_ok = run(project, "(exit 2) | cat", interpreter=shell)
    assert not pipe_ok.is_error and pipe_ok.details["exit_code"] == 0
    pipe_fail = run(project, "true | (exit 2)", interpreter=shell)
    assert pipe_fail.is_error and pipe_fail.details["exit_code"] == 2

    # Explicit '&&' and explicit 'set -e' / 'set -e -o pipefail' still stop on error.
    chained = run(project, "false && touch skipped", interpreter=shell)
    assert chained.is_error and chained.details["exit_code"] == 1 and not (project / "skipped").exists()

    strict_cmd = "set -e; (exit 2); touch skipped" if kind == "sh" else "set -e -o pipefail; (exit 2) | cat; touch skipped"
    strict = run(project, strict_cmd, interpreter=shell)
    assert strict.is_error and strict.details["exit_code"] == 2 and not (project / "skipped").exists()


def test_background_nonzero_exit_reports_failure(make_session, project):
    shells = discover_shells()
    if not shells:
        pytest.skip("no supported shell installed")
    chosen = default_shell(shells)
    session = make_session(settings={"shell": {"executable": chosen.executable}})
    jobs = session.services["jobs"]
    job = jobs.start_command("printf 'boom\\n'; exit 28" if chosen.tool_name == "bash"
                             else "Write-Output 'boom'; exit 28", project)
    assert session.ui.woken.wait(5)
    assert job.status == "failed" and job.exit_code == 28
    assert "boom" in jobs.output(job)


def test_bash_exit_codes_cwd_env_timeout_and_truncation(project, python_command):
    interpreter = default_shell(discover_shells())
    exit_cmd = "Write-Output hi; exit 3" if interpreter.tool_name == "powershell" else "echo hi; exit 3"
    r = run(project, exit_cmd, interpreter=interpreter)
    assert r.is_error and "hi" in r.as_text() and "Exit code 3" in r.as_text()

    env_cwd = run(project, python_command("import os; print(os.environ['VIRGO']); print(os.getcwd())", shell=interpreter),
                  interpreter=interpreter)
    assert not env_cwd.is_error
    marker, actual_cwd = env_cwd.as_text().splitlines()
    assert marker == "1" and Path(actual_cwd).resolve() == project.resolve()

    t = run(project, python_command("import time; time.sleep(5)", shell=interpreter), interpreter=interpreter, timeout=0.3)
    assert t.is_error and "timed out" in t.as_text()

    big_res = run(project, python_command(f"for i in range(1, {MAX_LINES + 101}): print(i)", shell=interpreter),
                  interpreter=interpreter)
    big = big_res.as_text()
    assert "Output truncated" in big and big.rstrip().endswith(str(MAX_LINES + 100))
    output_path = big_res.details["output_path"]
    assert output_path and Path(output_path).is_file() and output_path in big
    assert not (project / ".virgo" / "outputs").exists()


def test_sandbox_failure_details_classifies_policy_denials():
    workspace = "/Users/alice/project"
    seatbelt = _boundary("seatbelt", workspace)

    # POSIX /tmp, read-only, and write-outside denials.
    cases = [
        ('curl -sS "https://example.com/a.xml" -o /tmp/kv.xml', "curl: (56) Failure writing output to destination",
         seatbelt, ("/tmp", "$TMPDIR"), ()),
        ("echo hi > /tmp/out.txt", "bash: /tmp/out.txt: Read-only file system",
         _boundary("bubblewrap", workspace), ("/tmp", "$TMPDIR"), ()),
        ("touch /tmp/out.txt", "touch: /tmp/out.txt: Permission denied",
         _boundary("seatbelt", workspace, "/tmp"), ("write_paths",), ("Host /tmp is read-only",)),
        ("touch a.txt", "touch: a.txt: Operation not permitted", _boundary("seatbelt"), ("read-only", "$TMPDIR"), ()),
        ("Set-Content a.txt hi", "UnauthorizedAccessException: Access to the path is denied.",
         _boundary("windows-appcontainer"), ("$env:TMPDIR", "$TMPDIR", "$env:TEMP", "%TEMP%", "write_paths"),
         ("/tmp", "(no write_paths)")),
        (r"Set-Content C:\outside.txt hi", "Access is denied.",
         _boundary("windows-appcontainer", r"C:\work\proj"), ("$env:TMPDIR", "$env:TEMP", "write_paths"), ("/tmp",)),
    ]
    for cmd, diag, policy, required, absent in cases:
        hint = sandbox_failure_hint(cmd, diag, policy)
        assert hint is not None and all(p in hint for p in required) and all(p not in hint for p in absent), (cmd, hint)

    for boundary in (
        {**_boundary("seatbelt", "/Users/alice/.virgo/sessions/proj/20260101_abc123/scratch"), "workspace": workspace, "mode": "read-only"},
        {**_boundary("seatbelt", "/Users/alice/.virgo/sessions/proj/20260101_abc123/scratch"), "workspace": workspace},
    ):
        readonly = sandbox_failure_details("touch a.txt", "touch: a.txt: Operation not permitted", boundary)
        assert readonly is not None and readonly.code == "read_only_mode"
        assert readonly.message_key == "tools.output.sandbox_readonly_hint"
        assert "write_paths" in readonly.message and "(no write_paths)" not in readonly.message

    granted_workspace = {**_boundary("seatbelt", workspace, "/Users/alice/.virgo/sessions/proj/20260101_abc123/scratch"), "workspace": workspace, "mode": "read-only"}
    outside = sandbox_failure_details("touch /outside.txt", "touch: /outside.txt: Operation not permitted", granted_workspace)
    assert outside is not None and outside.code == "write_outside_boundary"

    scratch_only = {**_boundary("seatbelt", "/Users/alice/.virgo/sessions/proj/20260101_abc123/scratch"), "workspace": workspace, "mode": "read-only"}
    for diagnostic in (
        "/bin/bash: cannot create temp file for here document: Operation not permitted",
        "sh: cannot create temp file for here-document",
        "sh: here-document in /tmp: Read-only file system",
    ):
        hint = sandbox_failure_details("cat <<'EOF'\nhello\nEOF", diagnostic, scratch_only)
        assert hint is not None and hint.code == "heredoc_tmp_denied" and hint.dimension == "write_paths"
        assert hint.message_key == "tools.output.sandbox_heredoc_hint"
        assert "unsandboxed=true" not in hint.message

    win = _boundary("windows-appcontainer", workspace, read_paths=(r"C:\work",))
    for cmd, diag, suffix in (
        (r"[IO.File]::WriteAllText('C:\outside file', 'ok')", "Access is denied.", "windows_write"),
        ("helper", r"Access to the path 'C:\outside file' is denied.", "read"),
        ("helper", r"c:\work-old\input: Permission denied", "read"),
        ("helper", r"Access to the path 'c:\WORK\input file' is denied.", "windows_write"),
        ("helper", r"C:\outside: cannot create directory: Permission denied", "windows_write"),
    ):
        assert sandbox_failure_hint(cmd, diag, win) == english(f"tools.output.sandbox_{suffix}_hint")

    with_deny = _boundary("seatbelt", workspace)
    with_deny["effective"]["native_process"]["read_deny_paths"] = ["/private-input"]
    for cmd, diag in (
        ("cat /private-input/report", "cat: /private-input/report: permission denied"),
        ('python3 -c "open(\'/private-input/report\').read()"', "PermissionError: [Errno 13] Permission denied: '/private-input/report'"),
        ("node report.js", "Error: EACCES: permission denied, open '/private-input/report'"),
    ):
        assert sandbox_failure_hint(cmd, diag, seatbelt) == english("tools.output.sandbox_write_hint")
        assert sandbox_failure_hint(cmd, diag, with_deny) == english("tools.output.sandbox_private_read_hint")
        assert sandbox_failure_hint(cmd, diag.replace("/private-input/report", "/elsewhere"), with_deny) == english("tools.output.sandbox_write_hint")

    # Precedence: network_allowed=False > seatbelt host service > private read_deny_paths.
    precedence = _boundary("seatbelt", workspace, network_allowed=False)
    precedence["effective"]["native_process"]["read_deny_paths"] = ["/tmp/private"]
    assert "Shell network access is disabled" in sandbox_failure_hint("client", "connect /tmp/private: Permission denied", precedence)
    precedence["effective"]["native_process"]["network_allowed"] = True
    assert "host services" in sandbox_failure_hint("/usr/bin/mdls /tmp/private", "Permission denied", precedence)
    assert "service" in sandbox_failure_hint("mdls example", "mdls: couldn't communicate with server", seatbelt)
    assert "protects" in sandbox_failure_hint("helper", "/tmp/private: Permission denied", precedence)

    for cmd, diag, policy in (
        ("cat <<EOF", "sh: cannot create temp file for here-document", _boundary("bubblewrap", "/tmp")),
        ("cat <<EOF", "sh: cannot create temp file for here-document", win),
        ("cat <<EOF", "sh: cannot create temp file for here-document: No space left on device", scratch_only),
        ('curl -sS "https://example.com" -o /tmp/kv.xml', "curl: (52) Empty reply from server", seatbelt),
        ("cat /tmp/missing.txt", "cat: /tmp/missing.txt: No such file or directory", seatbelt),
        ("mdls example", "mdls: could not find example", seatbelt),
        ("curl https://example.org", "curl: (6) Could not resolve host", seatbelt),
        ("touch /tmp/x", "touch: /tmp/x: Permission denied", {"provider": "host"}),
        ("touch /tmp/out", "touch: /tmp/out: Permission denied", _boundary("seatbelt", workspace, unrestricted=True)),
    ):
        assert sandbox_failure_hint(cmd, diag, policy) is None


def test_long_sandbox_hint_and_hook_expansion_keep_shell_tail(make_session, monkeypatch):
    from tests.support.shell import invoke

    session = make_session()
    boundary = _boundary("windows-appcontainer", r"C:\work")
    command = r"Set-Content C:\outside.txt hi"
    raw = ("FIRST" + "x" * (MAX_BYTES - 256 - len("FIRST\nAccess is denied.")) + "\nAccess is denied.").encode()
    out = CommandOutput(raw.decode(), total_bytes=len(raw), boundary=boundary, source_tail=raw)
    monkeypatch.setattr(bash_mod, "run_command", lambda *a, **kw: (out, 1, "ok"))
    result = invoke(session, command)
    text = result.text()
    hint = result.details["boundary"]["hint"]["message"]
    assert len(hint.encode()) > 256 and text.endswith("[Exit code 1]\n" + hint)
    assert result.details["truncated"] and "FIRST" not in text and "Access is denied." in text
    assert len(text.encode()) <= MAX_BYTES and len(text.splitlines()) <= MAX_LINES
    [log] = session.main.execution_context.outputs.directory.glob("*.log")
    assert result.details["output_path"] == str(log) and log.read_bytes() == raw

    def expand(result, *_):
        result.content[0].text = "FIRST" + "y" * MAX_BYTES + "LAST"
        return result

    session.bus.on("tool_result", expand)
    monkeypatch.setattr(bash_mod, "run_command", lambda *a, **kw: (CommandOutput("ok"), 0, "ok"))
    expanded = invoke(session, "echo ok").text()
    assert "showing the last" in expanded and "LAST" in expanded and "FIRST" not in expanded


def test_shell_tool_attaches_structured_sandbox_hint_only_on_completed_nonzero_exit(project, monkeypatch):
    workspace_boundary = _boundary("seatbelt", "/workspace")
    original = {**workspace_boundary}
    structured = sandbox_failure_details("touch /tmp/out", "touch: /tmp/out: Permission denied", workspace_boundary)
    assert structured is not None
    assert (structured.code, structured.dimension, structured.message_key) == (
        "tmp_read_only", "write_paths", "tools.output.sandbox_tmp_hint"
    )
    assert "$TMPDIR" in structured.message

    tool = make_shell_tool(Shell("bash", "/bin/bash", "3.2"))
    monkeypatch.setattr(
        "virgo.tools.bash.run_command",
        lambda *a, **kw: (CommandOutput("touch: /tmp/out: Permission denied", boundary=workspace_boundary), 1, "ok"),
    )
    failed = tool.execute({"command": "touch /tmp/out"}, ctx(project))
    assert failed.is_error and failed.details["exit_code"] == 1
    assert failed.details["boundary"] == {**workspace_boundary, "hint": structured.to_dict()}
    assert failed.as_text() == english("tools.output.exit", text="touch: /tmp/out: Permission denied", code=1) + "\n" + structured.message
    assert workspace_boundary == original

    for code, status in ((0, "ok"), (1, "timeout"), (None, "aborted")):
        monkeypatch.setattr(
            "virgo.tools.bash.run_command",
            lambda *a, c=code, s=status, **kw: (CommandOutput("touch: /tmp/out: Permission denied", boundary=workspace_boundary), c, s),
        )
        res = tool.execute({"command": "touch /tmp/out"}, ctx(project))
        assert res.details["status"] == status and "$TMPDIR" not in res.as_text()
        assert "hint" not in res.details["boundary"]

    host_policy = HostContext(project, fallback="user_approved_unsandboxed")
    monkeypatch.setattr(
        "virgo.tools.bash.run_command",
        lambda *a, **kw: (CommandOutput("touch: /tmp/out: Permission denied", boundary={"provider": "host"}), 1, "ok"),
    )
    host_tool = make_shell_tool(Shell("bash", "bash", "unknown"), execution=lambda _: host_policy)
    host_res = host_tool.execute({"command": "touch /tmp/out", "unsandboxed": True}, ctx(project))
    assert host_res.is_error
    assert host_res.as_text() == english("tools.output.exit", text="touch: /tmp/out: Permission denied", code=1)
    assert host_res.details["boundary"]["fallback"] == "user_approved_unsandboxed"
    assert "hint" not in host_res.details["boundary"]


@pytest.mark.parametrize("case", ["stuck-captured", "empty-deferred", "empty-spooled"])
def test_foreground_cleanup_failure_preserves_output_receipt(project, monkeypatch, case):
    class FakeProc:
        returncode = None if case == "stuck-captured" else 0

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            if case == "stuck-captured":
                raise subprocess.TimeoutExpired("fixture", timeout)
            return 0

        def kill_tree(self):
            pass

        def cleanup_tree(self):
            if case != "stuck-captured":
                raise ExecutionFailed("could not confirm cleanup")

    def spawn(*args, stdout, **kwargs):
        if case == "stuck-captured":
            os.write(stdout.fileno(), b"captured before cleanup\n")
        return FakeProc()

    if case != "empty-deferred":
        monkeypatch.setattr(bash_mod, "open_deferred_output", lambda *a, **kw: None)
    monkeypatch.setattr(bash_mod, "spawn", spawn)

    tool = make_shell_tool(Shell("bash", "bash", "unknown"), execution=lambda c: HostContext(c.cwd))
    result = tool.execute({"command": "fixture", "timeout": 0.001}, ctx(project))
    assert result.is_error and result.details["status"] == "execution_failed"
    assert result.details["boundary"]["cleanup"] == "failed" and result.details["output_path"]
    if case == "stuck-captured":
        assert "captured before cleanup" in result.as_text()
    else:
        assert "could not confirm cleanup" in result.as_text()
        assert result.details["output_bytes"] == 0 and result.details["truncated"] is False
        assert Path(result.details["output_path"]).read_bytes() == b""
        assert "truncated" not in result.as_text().lower()


@pytest.mark.parametrize(("kind", "stdout", "min_timeout"), [
    ("pwsh", b"PowerShell 7.5.0\n", 10),
    ("powershell", b"5.1.19041.1\n", 10),
    ("bash", b"5.2.0\n", 3),
])
def test_powershell_version_probe_uses_extended_timeout(tmp_path, monkeypatch, kind, stdout, min_timeout):
    import virgo.tools.shell_env as shell_env

    candidate = tmp_path / (f"{kind}.exe" if os.name == "nt" else kind)
    candidate.touch(mode=0o755)
    seen = []

    def fake_run(argv, **kwargs):
        seen.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr=b"")

    monkeypatch.setattr(shell_env.subprocess, "run", fake_run)
    shell = probe_shell(str(candidate))
    assert shell.kind == kind and seen
    assert seen[0] >= min_timeout if kind in {"pwsh", "powershell"} else seen[0] == min_timeout
