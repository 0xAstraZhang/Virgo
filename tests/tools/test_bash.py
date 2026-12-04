"""Managed shell execution: exit codes, timeouts, truncation, environment, and failed downloads."""

from __future__ import annotations

import os
import shlex
import shutil
import threading
import time
from pathlib import Path

import pytest

from virgo.agent.types import ToolContext
from virgo.execution import HostContext
from virgo.i18n import english
from virgo.tools.output import MAX_LINES, CommandOutput
from virgo.tools.shell import (
    Shell,
    default_shell,
    discover_shells,
    make_shell_tool,
    probe_shell,
    sandbox_failure_hint,
)

from tests.support.http import FixtureHandler, serve


def test_auto_selection_uses_platform_preference_over_discovery_order():
    order = ("pwsh", "powershell", "bash", "sh") if os.name == "nt" else ("bash", "zsh", "sh", "dash", "pwsh")
    catalog = [Shell(kind, kind, "") for kind in reversed(order)]
    for kind in order:
        selected = default_shell(catalog)
        assert selected.kind == kind
        catalog.remove(selected)


@pytest.mark.parametrize("kind", ["bash", "zsh", "powershell"])
def test_shell_description_exposes_capabilities_and_result_boundary(kind):
    tool = make_shell_tool(Shell(kind, kind, ""))
    description = tool.spec().description
    assert tool.description == description
    assert "fresh non-interactive process" in tool.shell.environment()
    assert tool.shell.environment() not in description
    guidance = ("pipelines", "scripts", "output_id", "read_output")
    for phrase in guidance:
        assert phrase in description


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


@pytest.fixture(params=["bash", "zsh"])
def shell(request):
    executable = shutil.which(request.param)
    if not executable:
        pytest.skip(f"{request.param} is not installed")
    return probe_shell(executable)


@pytest.fixture
def download():
    curl = shutil.which("curl")
    if not curl:
        pytest.skip("curl is not installed")

    class Handler(FixtureHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/timeout":
                time.sleep(0.5)
                return
            self.send_response(503 if self.path == "/error" else 200)
            body = b"<feed>fresh</feed>"
            self.send_header("Content-Length", str(len(body) + (10 if self.path == "/partial" else 0)))
            self.end_headers()
            self.wfile.write(body)


    with serve(Handler) as url:
        # Ignore personal curl configuration and proxy settings; all traffic stays local.
        yield f"{shlex.quote(curl)} -q --noproxy '*' -fsSL --max-time 0.2 {url}"


def ctx(cwd: Path) -> ToolContext:
    return ToolContext("c1", cwd, threading.Event())


def run(project: Path, command: str, *, interpreter=None, timeout: float | None = None):
    chosen = interpreter or default_shell(discover_shells())
    tool = make_shell_tool(chosen, execution=lambda c: HostContext(c.cwd))
    args = {"command": command}
    if timeout is not None:
        args["timeout"] = timeout
    return tool.execute(args, ctx(project))


@pytest.mark.parametrize(("endpoint", "code"), [("timeout", 28), ("error", 22)])
def test_failed_download_does_not_read_existing_file(project, shell, download, endpoint, code):
    old = project / "kv.xml"
    old.write_text("stale-search-result")
    result = run(project, f"{download}/{endpoint} -o kv.xml; cat kv.xml; touch consumed", interpreter=shell)
    assert result.is_error
    assert result.details["exit_code"] == code
    assert "stale-search-result" not in result.as_text()
    assert not (project / "consumed").exists()
    assert old.read_text() == "stale-search-result"


def test_failed_download_in_pipeline_is_not_reported_as_success(project, shell, download):
    result = run(project, f"{download}/error | cat; touch consumed", interpreter=shell)
    assert result.is_error and result.details["exit_code"] == 22
    assert not (project / "consumed").exists()


@pytest.mark.parametrize("command", [
    "yes sample | head -n 1",
    "cat > input <<'EOF'\nsample\nEOF\nyes sample 2>&1 | head -1",
])
@pytest.mark.skipif(os.name == "nt", reason="requires POSIX signals and utilities")
def test_early_pipeline_reader_explains_possible_sigpipe(project, shell, command):
    result = run(project, command, interpreter=shell)
    assert result.is_error and result.details["exit_code"] == 141
    assert "sample" in result.as_text() and "[Exit code 141]" in result.as_text()
    assert "SIGPIPE" in result.as_text()


@pytest.mark.parametrize(("command", "code"), [
    ("printf 'sample\\n' | head -n 1", 0),
    ("(exit 2) | head -n 1", 2),
    ("printf '%s\\n' 'a | head'; exit 141", 141),
    ("printf 'sample\\n' | head -n 1; exit 141", 141),
    ("exit 141 # pipe illustration: yes | head -n 1", 141),
])
@pytest.mark.skipif(os.name == "nt", reason="requires POSIX shell utilities")
def test_unrelated_shell_results_omit_sigpipe_hint(project, shell, command, code):
    result = run(project, command, interpreter=shell)
    assert result.details["exit_code"] == code and result.is_error == bool(code)
    assert "SIGPIPE" not in result.as_text()


@pytest.mark.parametrize(("endpoint", "code"), [("partial", 18), ("ok", 0)])
def test_download_publishes_only_after_success(project, shell, download, endpoint, code):
    old = project / "kv.xml"
    old.write_text("stale-search-result")
    result = run(
        project,
        'tmp=$(mktemp ./kv.xml.XXXXXX)\n'
        'trap \'rm -f "$tmp"\' EXIT\n'
        f'{download}/{endpoint} -o "$tmp"\n'
        'test -s "$tmp"\n'
        'mv "$tmp" kv.xml\n'
        'cat kv.xml',
        interpreter=shell,
    )
    assert result.details["exit_code"] == code
    assert result.is_error == bool(code)
    assert old.read_text() == ("stale-search-result" if code else "<feed>fresh</feed>")
    assert "stale-search-result" not in result.as_text()
    assert not list(project.glob("kv.xml.*"))
    if not code:
        assert result.as_text() == "<feed>fresh</feed>"


def test_explicit_failure_handling_still_works(project, shell, download):
    result = run(
        project,
        f"if {download}/error -o kv.xml; then cat kv.xml; else printf 'download failed\\n'; fi; "
        "printf 'handled\\n'",
        interpreter=shell,
    )
    assert not result.is_error
    assert "download failed\nhandled" in result.as_text()


def test_background_download_failure_does_not_read_old_file(make_session, project, shell, download):
    (project / "kv.xml").write_text("stale-search-result")
    session = make_session(settings={"shell": {"executable": shell.executable}})
    jobs = session.services["jobs"]
    job = jobs.start_command(f"{download}/timeout -o kv.xml; cat kv.xml; touch consumed", project)
    assert session.ui.woken.wait(5)
    assert job.status == "failed" and job.exit_code == 28
    assert "stale-search-result" not in jobs.output(job)
    assert not (project / "consumed").exists()


def test_bash_exit_codes_timeout_and_truncation(project, python_command):
    interpreter = default_shell(discover_shells())
    exit_cmd = "Write-Output hi; exit 3" if interpreter.tool_name == "powershell" else "echo hi; exit 3"
    r = run(project, exit_cmd, interpreter=interpreter)
    assert r.is_error and "hi" in r.as_text() and "Exit code 3" in r.as_text()
    cwd_out = run(project, python_command("import os; print(os.getcwd())", shell=interpreter), interpreter=interpreter)
    assert not cwd_out.is_error and Path(cwd_out.as_text().strip()).resolve() == project.resolve()
    t = run(project, python_command("import time; time.sleep(5)", shell=interpreter), interpreter=interpreter, timeout=0.3)
    assert t.is_error and "timed out" in t.as_text()
    big_res = run(project, python_command(f"for i in range(1, {MAX_LINES + 101}): print(i)", shell=interpreter), interpreter=interpreter)
    big = big_res.as_text()
    assert "Output truncated" in big and big.rstrip().endswith(str(MAX_LINES + 100))
    output_id = big_res.details["output_id"]
    assert output_id and output_id.startswith("out_") and output_id in big
    assert not (project / ".virgo" / "outputs").exists()


def test_bash_marks_child_processes(project, python_command):
    interpreter = default_shell(discover_shells())
    result = run(project, python_command("import os; print(os.environ['VIRGO'])", shell=interpreter), interpreter=interpreter)
    assert not result.is_error and result.as_text() == "1"


def test_sandbox_failure_hint_explains_tmp_and_write_boundary_denials():
    def boundary(backend, *write_paths):
        native = {"write_paths": list(write_paths), "unrestricted": False}
        return {"provider": "sandbox", "backend": backend, "effective": {"native_process": native}}

    def expect_hint(command, diagnostic, policy, *required, absent=()):
        hint = sandbox_failure_hint(command, diagnostic, policy)
        assert hint is not None, (command, diagnostic)
        for phrase in required:
            assert phrase in hint, (command, phrase, hint)
        for phrase in absent:
            assert phrase not in hint, (command, phrase, hint)

    workspace = "/Users/alice/project"
    seatbelt = boundary("seatbelt", workspace)
    expect_hint('curl -sS "https://example.com/a.xml" -o /tmp/kv.xml',
                "curl: (56) Failure writing output to destination, passed 1369 returned 4294967295",
                seatbelt, "/tmp", "$TMPDIR")
    expect_hint("echo hi > /tmp/out.txt", "bash: /tmp/out.txt: Read-only file system",
                boundary("bubblewrap", workspace), "/tmp", "$TMPDIR")
    expect_hint("touch /tmp/out.txt", "touch: /tmp/out.txt: Permission denied",
                boundary("seatbelt", workspace, "/tmp"), "write_paths", absent=("Host /tmp is read-only",))
    expect_hint("touch a.txt", "touch: a.txt: Operation not permitted",
                boundary("seatbelt"), "read-only", "$TMPDIR")

    assert sandbox_failure_hint('curl -sS "https://example.com" -o /tmp/kv.xml',
                                "curl: (52) Empty reply from server", seatbelt) is None
    assert sandbox_failure_hint("cat /tmp/missing.txt", "cat: /tmp/missing.txt: No such file or directory", seatbelt) is None
    assert sandbox_failure_hint("touch /tmp/x", "touch: /tmp/x: Permission denied", {"provider": "host"}) is None

    expect_hint("Set-Content a.txt hi", "UnauthorizedAccessException: Access to the path is denied.",
                boundary("windows-appcontainer"), "$env:TMPDIR", "$env:TEMP", "%TEMP%", absent=("/tmp",))
    expect_hint(r"Set-Content C:\outside.txt hi", "Access is denied.", boundary("windows-appcontainer", r"C:\work\proj"),
                "$env:TMPDIR", "$env:TEMP", "write_paths", absent=("/tmp",))


_NATIVE_DENIAL_COMMAND = 'ps -p 21839 -o pid=,stat=,command=; status=$?; echo "ps status=$status"; wc -l < ledger.log'
_NATIVE_DENIAL_OUTPUT = "/bin/bash: /bin/ps: Operation not permitted"


@pytest.fixture
def workspace_boundary():
    return {
        "provider": "sandbox",
        "backend": "seatbelt",
        "effective": {"native_process": {
            "read_paths": ["/workspace"], "write_paths": ["/workspace"],
            "network_allowed": True, "unrestricted": False, "web_allowed": True,
        }},
    }


def test_shell_result_preserves_native_denial(project, monkeypatch, workspace_boundary):
    def recorded_run(command, *args, **kwargs):
        assert command == _NATIVE_DENIAL_COMMAND
        return CommandOutput(_NATIVE_DENIAL_OUTPUT, boundary=workspace_boundary), 1, "ok"

    monkeypatch.setattr("virgo.tools.bash.run_command", recorded_run)
    result = make_shell_tool(Shell("bash", "/bin/bash", "3.2")).execute({"command": _NATIVE_DENIAL_COMMAND}, ctx(project))

    assert result.is_error
    assert result.details["exit_code"] == 1
    hint = result.details["boundary"]["hint"]
    assert result.details["boundary"] == {**workspace_boundary, "hint": hint}
    assert result.as_text() == english("tools.output.exit", text=_NATIVE_DENIAL_OUTPUT, code=1) + "\n" + hint["message"]


@pytest.mark.parametrize("command", [
    r"Set-Content -Path 'C:\outside file' hi",
    r"Add-Content 'C:\outside file' hi",
    r"Out-File 'C:\outside file'",
    r"New-Item 'C:\outside file'",
    r"Copy-Item src 'C:\outside file'",
    r"Move-Item src 'C:\outside file'",
    r"Remove-Item 'C:\outside file'",
    r"Rename-Item 'C:\outside file' other",
    r"[IO.File]::WriteAllText('C:\outside file', 'ok')",
])
def test_windows_sandbox_hint_for_file_mutation(command, workspace_boundary):
    boundary = {**workspace_boundary, "backend": "windows-appcontainer"}
    assert sandbox_failure_hint(command, "Access is denied.", boundary) == english("tools.output.sandbox_windows_write_hint")


@pytest.mark.parametrize(("diagnostic", "expected"), [
    (r"Access to the path 'C:\outside file' is denied.", "read"),
    (r"c:\work-old\input: Permission denied", "read"),
    (r"Access to the path 'c:\WORK\input file' is denied.", "windows_write"),
    (r"C:\outside: cannot create directory: Permission denied", "windows_write"),
    ("Access is denied.", "windows_write"),
])
def test_windows_denied_paths_use_policy_roots(diagnostic, expected, workspace_boundary):
    workspace_boundary["backend"] = "windows-appcontainer"
    workspace_boundary["effective"]["native_process"]["read_paths"] = [r"C:\work"]
    assert sandbox_failure_hint("helper", diagnostic, workspace_boundary) == english(f"tools.output.sandbox_{expected}_hint")


@pytest.mark.parametrize(("code", "status"), [(0, "ok"), (1, "timeout"), (None, "aborted")])
def test_shell_only_attaches_write_hint_on_completed_nonzero_exit(project, monkeypatch, workspace_boundary, code, status):
    output = CommandOutput("touch: /tmp/out: Permission denied", boundary=workspace_boundary)
    monkeypatch.setattr("virgo.tools.bash.run_command", lambda *a, **kw: (output, code, status))
    result = make_shell_tool(Shell("bash", "/bin/bash", "3.2")).execute({"command": "touch /tmp/out"}, ctx(project))
    assert result.details["status"] == status
    assert "$TMPDIR" not in result.as_text()
    assert "hint" not in result.details["boundary"]


def test_shell_records_structured_write_hint_in_boundary_details(project, monkeypatch, workspace_boundary):
    from virgo.tools.shell import sandbox_failure_details

    structured = sandbox_failure_details("touch /tmp/out", "touch: /tmp/out: Permission denied", workspace_boundary)
    assert structured is not None
    assert structured.code == "tmp_read_only"
    assert structured.dimension == "write_paths"
    assert structured.message_key == "tools.output.sandbox_tmp_hint"
    assert "$TMPDIR" in structured.message

    original = dict(workspace_boundary)
    output = CommandOutput("touch: /tmp/out: Permission denied", boundary=workspace_boundary)
    monkeypatch.setattr("virgo.tools.bash.run_command", lambda *a, **kw: (output, 1, "ok"))
    result = make_shell_tool(Shell("bash", "/bin/bash", "3.2")).execute({"command": "touch /tmp/out"}, ctx(project))
    assert result.is_error
    assert result.details["boundary"]["hint"] == structured.to_dict()
    assert result.as_text().endswith("\n" + structured.message)
    assert workspace_boundary == original


def test_unrestricted_sandbox_omits_write_hint(workspace_boundary):
    workspace_boundary["effective"]["native_process"]["unrestricted"] = True
    assert sandbox_failure_hint("touch /tmp/out", "touch: /tmp/out: Permission denied", workspace_boundary) is None


def test_network_and_service_hints_require_matching_boundary_and_failure(workspace_boundary):
    native = workspace_boundary["effective"]["native_process"]
    native["network_allowed"] = False
    assert "network_allowed" in sandbox_failure_hint("curl https://example.org", "curl: (6) Could not resolve host", workspace_boundary)
    native["network_allowed"] = True
    assert sandbox_failure_hint("curl https://example.org", "curl: (6) Could not resolve host", workspace_boundary) is None
    assert "service" in sandbox_failure_hint("mdls example", "mdls: couldn't communicate with server", workspace_boundary)
    assert sandbox_failure_hint("mdls example", "mdls: could not find example", workspace_boundary) is None
    native.update(ambient_read_access="POSIX read-only host paths excluding private credential roots",
                  read_deny_paths=["/private-input"])
    assert sandbox_failure_hint("cat /other", "cat: /other: permission denied", workspace_boundary) == english("tools.output.sandbox_write_hint")
    assert "protects" in sandbox_failure_hint("cat /private-input/key", "cat: /private-input/key: permission denied", workspace_boundary)
    workspace_boundary["backend"] = "windows-appcontainer"
    assert "read_paths" in sandbox_failure_hint(r"Get-Content C:\outside", r"Access to the path 'C:\outside' is denied.", workspace_boundary)


def test_foreground_cleanup_timeout_preserves_output(project, monkeypatch):
    import subprocess

    import virgo.tools.bash as bash

    class Stuck:
        returncode = None

        def poll(self):
            return None

        def wait(self, timeout):
            raise subprocess.TimeoutExpired("fixture", timeout)

        def kill_tree(self):
            pass

    def spawn(*args, stdout, **kwargs):
        os.write(stdout.fileno(), b"captured before cleanup\n")
        return Stuck()

    monkeypatch.setattr(bash, "open_deferred_output", lambda *a, **kw: None)
    monkeypatch.setattr(bash, "spawn", spawn)
    result = run(project, "fixture", timeout=0.001)
    assert result.is_error and "captured before cleanup" in result.as_text()
    assert result.details["boundary"]["cleanup"] == "failed" and result.details["output_id"]


def test_unknown_powershell_version_describes_both_native_exit_behaviors():
    description = make_shell_tool(Shell("pwsh", "pwsh", "unknown")).spec().description
    assert "7.4" in description and "$LASTEXITCODE" in description


@pytest.mark.parametrize("kind", ["bash", "pwsh"])
def test_shell_schema_exposes_only_supported_parameters(kind):
    from virgo.ai.validate import validate

    shell = Shell(kind, kind, "unknown")
    for jobs in (None, object()):
        schema = make_shell_tool(shell, jobs).spec().parameters
        expected = {"command", "timeout", "workdir"}
        if jobs is not None:
            expected.add("background")
        assert set(schema["properties"]) == expected and schema["required"] == ["command"]
        for timeout in (0, -1, 3600.1):
            assert validate({"command": "echo ok", "timeout": timeout}, schema)[1]
        for timeout in (0.1, 3600):
            assert not validate({"command": "echo ok", "timeout": timeout}, schema)[1]


@pytest.mark.parametrize(("command", "diagnostic"), [
    ("""python3 -c "open('/private-input/report').read()" """,
     "PermissionError: [Errno 13] Permission denied: '/private-input/report'"),
    ("node report.js", "Error: EACCES: permission denied, open '/private-input/report'\n"
                       "    at Object.readFileSync (node:fs:442:20)"),
])
def test_interpreter_read_hint_requires_matching_policy(workspace_boundary, command, diagnostic):
    native = workspace_boundary["effective"]["native_process"]
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) == english("tools.output.sandbox_write_hint")
    native["read_deny_paths"] = ["/private-input"]
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) == english("tools.output.sandbox_private_read_hint")
    assert sandbox_failure_hint(command, diagnostic.replace("/private-input/report", "/elsewhere"), workspace_boundary) == english("tools.output.sandbox_write_hint")


@pytest.mark.parametrize("deferred", [True, False])
def test_empty_cleanup_failure_keeps_correct_receipt(project, monkeypatch, deferred):
    import virgo.tools.bash as bash
    from virgo.execution_types import ExecutionFailed

    class Completed:
        returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout):
            return 0

        def cleanup_tree(self):
            raise ExecutionFailed("could not confirm cleanup")

    if not deferred:
        monkeypatch.setattr(bash, "open_deferred_output", lambda *a, **kw: None)
    monkeypatch.setattr(bash, "spawn", lambda *a, **kw: Completed())
    policy = HostContext(project)
    tool = make_shell_tool(Shell("bash", "bash", "unknown"), execution=lambda _: policy)
    result = tool.execute({"command": "fixture"}, ctx(project))
    assert result.is_error and result.details["boundary"]["cleanup"] == "failed"
    assert result.details["status"] == "execution_failed" and "could not confirm cleanup" in result.as_text()
    assert result.details["output_bytes"] == 0 and result.details["truncated"] is False
    record = policy.outputs.lookup(result.details["output_id"])
    assert policy.outputs.read(record) == (b"", 0, 0)
    assert "truncated" not in result.as_text().lower()


def test_network_and_service_denials_precede_filesystem_hints(workspace_boundary):
    policy = workspace_boundary["effective"]["native_process"]
    policy.update(network_allowed=False, read_deny_paths=["/tmp/private"])
    assert "network_allowed" in sandbox_failure_hint("client", "connect /tmp/private: Permission denied", workspace_boundary)
    assert "host services" in sandbox_failure_hint("/usr/bin/mdls /tmp/private", "Permission denied", workspace_boundary)
    assert "protects" in sandbox_failure_hint("helper", "/tmp/private: Permission denied", workspace_boundary)


@pytest.mark.parametrize(("kind", "stdout", "min_timeout"), [
    ("pwsh", b"PowerShell 7.5.0\n", 10),
    ("powershell", b"5.1.19041.1\n", 10),
    ("bash", b"5.2.0\n", 3),
])
def test_powershell_version_probe_uses_extended_timeout(tmp_path, monkeypatch, kind, stdout, min_timeout):
    import subprocess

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
