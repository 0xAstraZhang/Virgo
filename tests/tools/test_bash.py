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
    assert result.details["boundary"] == workspace_boundary
    assert result.as_text() == english("tools.output.exit", text=_NATIVE_DENIAL_OUTPUT, code=1)


@pytest.mark.parametrize(("command", "diagnostic"), [
    pytest.param(_NATIVE_DENIAL_COMMAND, _NATIVE_DENIAL_OUTPUT, id="compound-ps-denial"),
    pytest.param("pgrep workers", "pgrep: Operation not permitted", id="pgrep"),
    pytest.param("sysctl -a", "sysctl: EPERM", id="sysctl"),
    pytest.param("cat /root/secret", "cat: /root/secret: Permission denied", id="cat"),
    pytest.param("ls /root", "ls: /root: EACCES", id="ls"),
    pytest.param("./script.sh", "bash: ./script.sh: Permission denied", id="exec"),
    pytest.param(shlex.join(["python", "-c", "open('/tmp/in').read()"]), "PermissionError: [Errno 13] Permission denied: '/tmp/in'",
                 id="python-read"),
    pytest.param("Get-Content secret", "System.UnauthorizedAccessException: Access is denied.", id="powershell-read"),
    pytest.param("echo ok > ok.txt; /bin/ps -p 1", _NATIVE_DENIAL_OUTPUT, id="write-then-ps"),
    pytest.param("echo ok > /tmp/ok.txt; ps -p 1", _NATIVE_DENIAL_OUTPUT, id="tmp-write-then-ps"),
    pytest.param("touch ok.txt && cat /root/secret", "cat: /root/secret: Permission denied", id="write-then-read"),
    pytest.param("touch same && cat same", "cat: same: Permission denied", id="same-target-read"),
    pytest.param("cat /root/secret > out", "cat: /root/secret: Permission denied", id="redirect-but-read-failed"),
    pytest.param("cat < /tmp/in > out", "bash: /tmp/in: Permission denied", id="input-redirect"),
    pytest.param("echo 'touch /tmp/x; > secret'; wc -l < secret", "bash: secret: Permission denied",
                 id="quoted-command-is-data"),
    pytest.param("cp /tmp/in /etc/out", "cp: /tmp/in: Permission denied", id="copy-source"),
    pytest.param("cp /etc/bar bar", "cp: /etc/bar: Permission denied", id="copy-source-same-basename"),
    pytest.param("git status", "fatal: cannot open .git/config: Permission denied", id="git-read"),
    pytest.param("tar -tf /tmp/in.tar", "tar: /tmp/in.tar: Permission denied", id="tar-list"),
    pytest.param("echo hi > same; cat < same", "bash: same: Permission denied", id="same-redirect-target"),
    pytest.param("touch config && git status", "fatal: cannot open config: Permission denied", id="git-read-after-touch"),
    pytest.param("cp /tmp/in /etc/out", "cp: cannot open '/tmp/in' for reading: Permission denied",
                 id="copy-input-diagnostic"),
    pytest.param(shlex.join(["python", "-c", "'text'.replace('in', 'new'); open('in').read()"]),
                 "PermissionError: [Errno 13] Permission denied: 'in'", id="string-replace-is-data"),
    pytest.param("touch ./script && ./script", "./script: Permission denied", id="same-target-exec"),
    pytest.param("helper", "cannot create socket: Operation not permitted", id="socket"),
    pytest.param("cp /tmp/in out", "Permission denied", id="ambiguous-copy"),
    pytest.param("Get-Content file | Set-Content other", "Get-Content : Access to the path 'file' is denied.",
                 id="powershell-pipeline-read"),
    pytest.param("touch -r /tmp/ref out", "touch: failed to get attributes of '/tmp/ref': Permission denied",
                 id="touch-reference-read"),
    pytest.param(r"Copy-Item C:\input C:\out", r"Access to the path 'C:\input' is denied.", id="powershell-copy-input"),
    pytest.param("touch same; cat same", "same: Permission denied", id="ambiguous-path-only"),
    pytest.param(shlex.join(["python", "-c", "open('same', 'w')"]) + "; " + shlex.join(["python", "-c", "open('same')"]),
                 "PermissionError: [Errno 13] Permission denied: 'same'", id="ambiguous-interpreter"),
    pytest.param("touch x; helper", "Permission denied", id="unattributed"),
])
def test_sandbox_hint_requires_write_evidence(command, diagnostic, workspace_boundary):
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) is None


@pytest.mark.parametrize(("command", "diagnostic", "hint"), [
    ("Get-Content in | Set-Content out", "UnauthorizedAccessException: Access to the path 'out' is denied.", "write"),
    ("helper", "EROFS", "write"),
    ("touch /tmp/out", "EROFS", "tmp"),
    ("sh script.sh", "mkdir: /tmp/build: Permission denied", "tmp"),
    ("unzip data.zip -d /tmp/out", "unzip: /tmp/out: Permission denied", "tmp"),
    ("touch /tmp/out", "Permission denied", "tmp"),
    ("rm '/tmp/old'", "rm: cannot remove '/tmp/old': EPERM", "tmp"),
    ("rmdir /etc/old", "rmdir: /etc/old: Operation not permitted", "write"),
    ("ln -s /tmp/in /etc/link", "ln: /etc/link: Permission denied", "write"),
    ("chmod 600 /etc/file", "chmod: /etc/file: Operation not permitted", "write"),
    ("chown me /etc/file", "chown: /etc/file: Operation not permitted", "write"),
    ("install /tmp/in /etc/out", "install: /etc/out: Permission denied", "write"),
    ("git add foo", "fatal: Unable to create '/repo/.git/index.lock': Permission denied", "write"),
    ("tar -cf /tmp/out.tar src", "tar: /tmp/out.tar: Cannot open: Permission denied", "tmp"),
    ("tar -xf archive -C /tmp/out", "tar: member: Cannot open: Permission denied", "tmp"),
    ("echo hi > /tmp/a\\ b", "bash: line 1: /tmp/a b: Permission denied", "tmp"),
    (shlex.join(["python3", "-Ic", "open('/tmp/out', 'ab')"]), "PermissionError: [Errno 1] EPERM: '/tmp/out'", "tmp"),
    ("python script.py", 'Traceback (most recent call last):\n  File "script.py", line 2, in <module>\n'
     '    open(path, "x")\nPermissionError: [Errno 13] Permission denied: \'/tmp/file\'', "tmp"),
    ("python script.py", 'Traceback (most recent call last):\n  File "script.py", line 2, in <module>\n'
     '    open(path, "x")\n    ~~~~^^^^^^^^^^^\nPermissionError: [Errno 13] Permission denied: \'/tmp/file\'', "tmp"),
    ("helper", "OSError: [Errno 30] Read-only file system: '/private/tmp/x'", "tmp"),
    ("helper", "cannot create regular file '/etc/out'", "write"),
    ("(env VAR=1 touch '/tmp/a b')", "touch: /tmp/a b: Operation not permitted", "tmp"),
    ("cat /tmp/in.txt && touch /etc/out.txt", "touch: /etc/out.txt: Permission denied", "write"),
    ("echo /tmp/input; mkdir /etc/build", "/tmp/input\nmkdir: /etc/build: EACCES", "write"),
    ("cat /tmp/in | tee /etc/out", "tee: /etc/out: Permission denied", "write"),
    ("cp /tmp/in /etc/out", "cp: /etc/out: Permission denied", "write"),
    ("cp /tmp/in /etc/out", "cp: error copying '/tmp/in' to '/etc/out': Read-only file system", "write"),
    ("cat in && curl -o /tmp/out url", "Failure writing output to destination", "tmp"),
    ("mv in '/tmp/a b'", "mv: rename in to /tmp/a b: Operation not permitted", "tmp"),
    ("cat /tmp/in\necho hi 2>> '/etc/out file'", "bash: line 2: /etc/out file: Permission denied", "write"),
    ("echo ok >| '/tmp/out file'", "zsh:1: permission denied: /tmp/out file", "tmp"),
    ("echo ok >> /tmp/out", "Permission denied", "tmp"),
    ("echo ok &>/etc/out", "bash: /etc/out: Permission denied", "write"),
    ("echo ok 1>/etc/out", "sh: 1: cannot create /etc/out: Permission denied", "write"),
    ("dd if=/tmp/in of=/etc/out", "dd: /etc/out: Permission denied", "write"),
    ("cat /tmp/in; curl --output /etc/out url", "curl: (23) Failed writing received data", "write"),
    ("curl -o /tmp/feed url; cat in", "curl: (23) Failure writing output to destination", "tmp"),
    ("/usr/bin/curl -o /tmp/feed url", "/usr/bin/curl: (56) Failure writing output to destination", "tmp"),
    (r"C:\Tools\curl.EXE -o /tmp/feed url", r"C:\Tools\curl.EXE: (56) Failure writing output to destination", "tmp"),
    ("/usr/bin/touch /tmp/out", "/usr/bin/touch: /tmp/out: Operation not permitted", "tmp"),
    ("sh script.sh", "/usr/bin/touch.exe: /tmp/out: Operation not permitted", "tmp"),
    ("echo hi > /tmp/out.txt; ps -p 1", "bash: /tmp/out.txt: Operation not permitted\n" + _NATIVE_DENIAL_OUTPUT, "tmp"),
    ("touch /tmp/out; touch /etc/out", "touch: /tmp/out: Permission denied\ntouch: /etc/out: Permission denied", "write"),
    ("wget -O /tmp/feed url", "/tmp/feed: Permission denied", "tmp"),
    ("git init /tmp/repo", "/tmp/repo: Permission denied", "tmp"),
    ("tar -xf /tmp/in.tar -C /etc", "tar: out: Cannot open: Permission denied", "write"),
    ("unzip /tmp/in.zip -d /etc", "error: cannot create /etc/out: Permission denied", "write"),
    (shlex.join(["python", "-c", "open('/etc/out', 'w')"]), "PermissionError: [Errno 13] Permission denied: '/etc/out'", "write"),
    (shlex.join(["python", "-c", "from pathlib import Path; Path('/tmp/out').write_text('ok')"]),
     "PermissionError: [Errno 1] Operation not permitted: '/tmp/out'", "tmp"),
    (shlex.join(["python", "-c", "import os; os.makedirs('/etc/build')"]), "PermissionError: [Errno 13] EACCES: '/etc/build'", "write"),
])
def test_sandbox_hint_uses_failed_write_destination(command, diagnostic, hint, workspace_boundary):
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) == english(f"tools.output.sandbox_{hint}_hint")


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


@pytest.mark.parametrize(("command", "diagnostic", "write"), [
    ("Set-Content -Path 'pwsh_ro_blocked.txt' -Value 'no'",
     r"Access to the path 'C:\Users\alice\proj\pwsh_ro_blocked.txt' is denied.", True),
    ("Get-Content in | Set-Content -Path out -Value value", r"Access to the path 'C:\work\value' is denied.", False),
    ("Set-Content -Value hi out", r"Access to the path 'C:\work\out' is denied.", True),
    (r"[IO.File]::WriteAllText('C:\outside file', 'ok')", r"Access to the path 'C:\outside file' is denied.", True),
    (r"[IO.File]::WriteAllText('C:\outside,file','ok')", r"Access to the path 'C:\outside,file' is denied.", True),
    ("Get-Content in.txt | Set-Content out.txt",
     r"UnauthorizedAccessException: Access to the path 'C:\work\out.txt' is denied.", True),
    ("Get-Content in.txt | Set-Content out.txt", r"Access to the path 'C:\work\in.txt' is denied.", False),
    (r"Get-Content input\out.txt | Set-Content out.txt", r"Access to the path 'C:\work\input\out.txt' is denied.", False),
    ("Copy-Item -Destination dst -Path src", r"Access to the path 'C:\work\src' is denied.", False),
    ("Copy-Item -Destination dst -Path src", r"Access to the path 'C:\work\dst' is denied.", True),
    ("Copy-Item dst -Path src", r"Access to the path 'C:\work\src' is denied.", False),
    ("Copy-Item dst -Path src", r"Access to the path 'C:\work\dst' is denied.", True),
    ("Copy-Item src dst", r"Access to the path 'C:\work\src' is denied.", False),
    ("Copy-Item src dst", r"Access to the path 'C:\work\dst' is denied.", True),
    (r"Copy-Item input\dst dst", r"Access to the path 'C:\work\input\dst' is denied.", False),
])
def test_windows_sandbox_hint_for_resolved_path(command, diagnostic, write, workspace_boundary):
    boundary = {**workspace_boundary, "backend": "windows-appcontainer"}
    expected = english("tools.output.sandbox_windows_write_hint") if write else None
    assert sandbox_failure_hint(command, diagnostic, boundary) == expected


_PATHLIB_OPEN_312 = ('  File "/usr/lib/python3.12/pathlib.py", line 1013, in open\n'
                     '    return io.open(self, mode, buffering, encoding, errors, newline)')
_PATHLIB_OPEN_313 = ('  File "/usr/lib/python3.13/pathlib/_local.py", line 537, in open\n'
                     '    return io.open(self, mode, buffering, encoding, errors, newline)')


def denied_traceback(*frames):
    return "\n".join(("Traceback (most recent call last):", *frames,
                      "PermissionError: [Errno 13] Permission denied: '/tmp/out'"))


@pytest.mark.parametrize(("statement", "write"), [
    ('(Path(d) / "out").write_text("hi")', True),
    ('self.dest.write_text("hi")', True),
    ('open(f"{base}/out", "w")', True),
    ('Path("/tmp/other").write_text("hi")', False),
    ('open(f"{base}/out")', False),
])
@pytest.mark.parametrize("underline", ["", "    ^^^^\n"], ids=["plain", "short-marker"])
def test_python_traceback_uses_failing_statement(statement, write, underline, workspace_boundary):
    diagnostic = denied_traceback('  File "script.py", line 2, in <module>', f"    {statement}", *underline.splitlines())
    expected = english("tools.output.sandbox_tmp_hint") if write else None
    assert sandbox_failure_hint("python script.py", diagnostic, workspace_boundary) == expected


@pytest.mark.parametrize("underline", ["", "    ~~~~^^^^^^\n"], ids=["plain", "caret"])
def test_python_traceback_read_after_write(workspace_boundary, underline):
    command = shlex.join(["python", "-c", 'open("/tmp/out", "w").close()\nopen(path)'])
    diagnostic = denied_traceback('  File "<string>", line 2, in <module>', "    open(path)", *underline.splitlines())
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) is None


def test_python312_pathlib_write_text_traceback(workspace_boundary):
    source = "from pathlib import Path; Path('/root/virgo-review-probe').write_text('x')"
    diagnostic = f"""Traceback (most recent call last):
  File "<string>", line 1, in <module>
    {source}
                             ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~^^^^^
  File "/usr/lib/python3.12/pathlib.py", line 1046, in write_text
    with self.open(mode='w', encoding=encoding, errors=errors, newline=newline) as f:
         ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/usr/lib/python3.12/pathlib.py", line 1013, in open
    return io.open(self, mode, buffering, encoding, errors, newline)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
PermissionError: [Errno 13] Permission denied: '/root/virgo-review-probe'"""
    command = shlex.join(["python3", "-c", source])
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) == english("tools.output.sandbox_write_hint")


@pytest.mark.parametrize(("caller", "writer_frame", "mode"), [
    ("path.write_text('ok')", '"/usr/lib/python3.13/pathlib/_abc.py", line 651, in write_text', "w"),
    ("path.write_bytes(b'ok')", '"/usr/lib/python3.13/pathlib/_abc.py", line 641, in write_bytes', "wb"),
    ("save_report(path)", '"writer.py", line 5, in save_report', "w"),
])
def test_python_script_write_through_open(caller, writer_frame, mode, workspace_boundary):
    diagnostic = denied_traceback('  File "script.py", line 2, in <module>', f"    {caller}",
                                  f"  File {writer_frame}", f"    with self.open(mode='{mode}') as f:", _PATHLIB_OPEN_313)
    hint = sandbox_failure_hint("python script.py", diagnostic, workspace_boundary)
    assert hint == english("tools.output.sandbox_tmp_hint")


@pytest.mark.parametrize(("method", "read_frame"), [
    ("read_text", "    with self.open(mode='r', encoding=encoding, errors=errors) as f:"),
    ("read_bytes", "    with self.open(mode='rb') as f:"),
    ("open", ""),
])
@pytest.mark.parametrize("separator", ["; ", "\n"], ids=["same-line", "next-line"])
def test_pathlib_read_denial_after_same_path_write(method, read_frame, separator, workspace_boundary):
    source = separator.join(["from pathlib import Path; Path('/tmp/out').write_text('ok')", f"Path('/tmp/out').{method}()"])
    statements = source.splitlines()
    frames = [f'  File "<string>", line {len(statements)}, in <module>', f"    {statements[-1]}"]
    if read_frame:
        frames.extend([f'  File "/usr/lib/python3.12/pathlib.py", line 1020, in {method}', read_frame])
    diagnostic = denied_traceback(*frames, _PATHLIB_OPEN_312)
    assert sandbox_failure_hint(shlex.join(["python3", "-c", source]), diagnostic, workspace_boundary) is None


@pytest.mark.parametrize(("source", "lineno", "write"), [
    ("Path('/tmp/out').write_text('ok')\nPath('/tmp/out').open()", 2, False),
    ("Path('/tmp/out').open('w')\nPath('/tmp/out').open()", 1, True),
])
@pytest.mark.parametrize("prefix", ["", "cd /workspace && "])
def test_python312_inline_frame_without_source(source, lineno, write, prefix, workspace_boundary):
    diagnostic = denied_traceback(f'  File "<string>", line {lineno}, in <module>', _PATHLIB_OPEN_312)
    expected = english("tools.output.sandbox_tmp_hint") if write else None
    command = prefix + shlex.join(["python3", "-c", "from pathlib import Path; " + source])
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) == expected


@pytest.mark.parametrize(("earlier", "failing", "write"), [
    ("path.open()", "path.open('w')", True),
    ("path.write_text('ok')", "load_report(path)", False),
])
def test_python_traceback_highlights_failing_call(earlier, failing, write, workspace_boundary):
    caret = "    " + " " * (len(earlier) + 2) + "^" * len(failing)
    diagnostic = denied_traceback('  File "script.py", line 2, in <module>', f"    {earlier}; {failing}", caret,
                                  _PATHLIB_OPEN_313)
    expected = english("tools.output.sandbox_tmp_hint") if write else None
    assert sandbox_failure_hint("python script.py", diagnostic, workspace_boundary) == expected


@pytest.mark.parametrize(("statement", "write"), [
    ("save_report(path)", True),
    ("Path('/tmp/other').write_text('ok')", False),
    ("io.open(path, 'rb')", False),
])
def test_python_traceback_command_fallback(statement, write, workspace_boundary):
    source = "from pathlib import Path; from script import save; Path('/tmp/out').write_text('ok'); save()"
    command = shlex.join(["python3", "-c", source])
    diagnostic = denied_traceback('  File "script.py", line 2, in save', f"    {statement}")
    expected = english("tools.output.sandbox_tmp_hint") if write else None
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) == expected


@pytest.mark.parametrize("expression", [
    "open('/tmp/out', 'a')", "open('/tmp/out', mode='xb')", "Path('/tmp/out').write_bytes(b'data')",
    "Path('/tmp/out').mkdir()", "Path('/tmp/out').unlink()", "Path('old').rename('/tmp/out')",
    "io.open('/tmp/out', 'w')", "Path('/tmp/out').touch()",
])
def test_python_mutation_permission_errors(expression, workspace_boundary):
    command = shlex.join(["python", "-c", "import io; from pathlib import Path; " + expression])
    diagnostic = "PermissionError: [Errno 13] Permission denied: '/tmp/out'"
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) == english("tools.output.sandbox_tmp_hint")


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
    assert "Sandbox hint" not in result.as_text()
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
    assert sandbox_failure_hint("cat /other", "cat: /other: permission denied", workspace_boundary) is None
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


@pytest.mark.parametrize("job_args", [{"background": True}, {"yield_time": 0}])
def test_jobs_accept_the_schema_preview_default(project, job_args):
    from types import SimpleNamespace

    from virgo.agent import ToolResult

    starts = []
    job = SimpleNamespace(id="job", log="log", boundary={})
    jobs = SimpleNamespace(start_command=lambda *a, **kw: starts.append(1) or job,
                           await_receipt=lambda *_: ("completed", []),
                           process_receipt=lambda *a, **kw: ToolResult.text("completed"))
    tool = make_shell_tool(Shell("bash", "bash", "unknown"), jobs)
    default = tool.spec().parameters["properties"]["preview_kib"]["default"]
    assert default == 50
    for preview in ({}, {"preview_kib": default}):
        assert not tool.execute({"command": "echo ready", **job_args, **preview}, ctx(project)).is_error
    assert tool.execute({"command": "echo ready", **job_args, "preview_kib": 1}, ctx(project)).is_error
    assert starts == [1, 1]


@pytest.mark.parametrize(("command", "diagnostic"), [
    ("""python3 -c "open('/private-input/report').read()" """,
     "PermissionError: [Errno 13] Permission denied: '/private-input/report'"),
    ("node report.js", "Error: EACCES: permission denied, open '/private-input/report'\n"
                       "    at Object.readFileSync (node:fs:442:20)"),
])
def test_interpreter_read_hint_requires_matching_policy(workspace_boundary, command, diagnostic):
    native = workspace_boundary["effective"]["native_process"]
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) is None
    native["read_deny_paths"] = ["/private-input"]
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) == english("tools.output.sandbox_private_read_hint")
    assert sandbox_failure_hint(command, diagnostic.replace("/private-input/report", "/elsewhere"), workspace_boundary) is None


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


@pytest.mark.parametrize(("command", "diagnostic"), [
    ("node report.js", "Error: EACCES: permission denied, open '/private-input/report'\n"
                       "    at Object.writeFileSync (node:fs:442:20)"),
    ("python report.py", "PermissionError: [Errno 13] Permission denied: '/private-input/report'"),
    ("node report.js", "Error: EPERM: operation not permitted, open '/private-input/../public/report'\n"
                       "    at Object.readFileSync (node:fs:442:20)"),
])
def test_ambiguous_interpreter_permission_errors_omit_read_hint(workspace_boundary, command, diagnostic):
    workspace_boundary["effective"]["native_process"]["read_deny_paths"] = ["/private-input"]
    assert sandbox_failure_hint(command, diagnostic, workspace_boundary) is None


def test_python_traceback_names_the_protected_path_read_by_a_script(workspace_boundary):
    native = workspace_boundary["effective"]["native_process"]
    native["read_deny_paths"] = ["/private-input"]
    output = ('  File "report.py", line 3, in main\n    with open(filename) as stream:\n'
              "PermissionError: [Errno 13] Permission denied: '/private-input/report'")
    assert sandbox_failure_hint("python report.py", output, workspace_boundary) == english("tools.output.sandbox_private_read_hint")
    assert sandbox_failure_hint("python report.py", output.replace("open(filename)", "load(filename)"), workspace_boundary) is None
