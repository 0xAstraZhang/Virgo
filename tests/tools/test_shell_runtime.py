"""Process and output-spooling acceptance tests.

Failures to cover: output retained in RAM or missing before exit; huge single lines;
invalid/split UTF-8; missing final bytes; cancellation/timeout output loss; failed log
creation starting a command anyway; descendants surviving parent exit, job cancellation,
session shutdown or supervisor crash; inherited job handles preventing kill-on-close;
concurrent jobs affecting each other; resource leakage across repeated commands.
These drive real sessions/shells/processes. Windows-specific assertions require Windows.
"""
from __future__ import annotations

import gc
import os
import re
import shutil
import subprocess
import sys
import threading
import tracemalloc
from contextlib import contextmanager
from pathlib import Path

import pytest

from virgo.agent.types import ToolResult
from virgo.ai.providers import faux
from virgo.ai.types import ToolResultMessage
from virgo.diagnostics import capture_error
from virgo.tools.output import MAX_BYTES, MAX_LINES

from tests.support.harness import calls, last_message_text, run_turn, tool_reply, tool_results, wait_until
from tests.support.shell import invoke, python_command, result, selected

ENGINES = [n for n in ("pwsh", "powershell") if shutil.which(n)] if os.name == "nt" else ["bash"]


@pytest.mark.parametrize("engine", ENGINES)
def test_foreground_spools_before_exit_with_bounded_memory(make_session, engine):
    session = make_session(first_prompt=f"/shell {engine}")
    size = 32 * 1024 * 1024
    command = python_command(selected(session), (
        "import sys,time; from pathlib import Path; "
        "sys.stdout.buffer.write(b'BEGIN\\n'); "
        f"sys.stdout.buffer.write(b'x'*{size}); "
        "sys.stdout.buffer.write('\\n中文尾部\\n'.encode()); sys.stdout.buffer.flush(); "
        "Path('ready').write_text('yes'); "
        "\nwhile not Path('release').exists(): time.sleep(0.02)\n"
        "sys.stdout.buffer.write(b'FINAL\\n'); sys.stdout.buffer.flush()"
    ))
    results = []
    gc.collect()
    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    worker = threading.Thread(target=lambda: results.append(invoke(session, command)), daemon=True)
    worker.start()
    try:
        wait_until(lambda: (session.cwd / "ready").exists(), timeout=15)
        out_dir = session.main.execution_context.outputs.directory
        logs = list(out_dir.glob("*.log"))
        assert len(logs) == 1, "output must exist on disk while the command is still running"
        wait_until(lambda: logs[0].stat().st_size >= size, timeout=15)
        assert tracemalloc.get_traced_memory()[1] - baseline < 8 * 1024 * 1024
        (session.cwd / "release").touch()
        worker.join(15)
        assert not worker.is_alive()
        res = results[0]
        assert not res.is_error and "FINAL" in res.text() and "中文尾部" in res.text()
        assert len(res.text().encode()) <= MAX_BYTES and "50KB" in res.text()
        assert res.details["truncated"] is True and res.details["output_path"] == str(logs[0])
        with logs[0].open("rb") as log:
            assert log.read(6) == b"BEGIN\n"
            log.seek(-6, 2)
            assert log.read() == b"FINAL\n"
        assert tracemalloc.get_traced_memory()[1] - baseline < 8 * 1024 * 1024
    finally:
        tracemalloc.stop()
        session.abort()
        (session.cwd / "release").touch()
        worker.join(15)
    single_line = invoke(session, python_command(selected(session), "print('x' * 60000)"))
    assert single_line.details["truncated"] is True and "50KB" in single_line.text()
    assert 49 * 1024 < len(single_line.text().encode()) <= MAX_BYTES
    assert session.tool("read_output") is None
    page = poll_tool(session, "read", path=single_line.details["output_path"])
    assert page.text().startswith("1|" + "x" * 4000 + " ... [+")


@pytest.mark.parametrize("engine", ENGINES)
def test_output_bytes_and_tail_are_preserved_on_failure_and_timeout(make_session, engine):
    session = make_session(first_prompt=f"/shell {engine}")
    for suffix, expected in (("sys.exit(7)", "ok"), ("time.sleep(20)", "timeout")):
        command = python_command(selected(session), (
            "import sys,time; sys.stdout.buffer.write(b'\\xff\\xe4'); sys.stdout.buffer.flush(); "
            "time.sleep(0.01); sys.stdout.buffer.write(b'\\xb8\\xad\\nTAIL\\n'); sys.stdout.buffer.flush(); " + suffix
        ))
        res = invoke(session, command, timeout=3)
        assert res.is_error and res.details["status"] == expected
        assert "中\nTAIL" in res.text()
        assert res.details["output_path"] is None


@pytest.mark.parametrize(("finish", "shell_tail", "status"), [
    ("pass", "", None),
    ("pass", "; exit 7", "[Exit code 7]"),
    ("time.sleep(20)", "", "[Command timed out after 2s]"),
], ids=["exact-ok", "exit-overflow", "timeout-overflow"])
def test_shell_line_boundary_preserves_tail_and_single_raw_log(make_session, finish, shell_tail, status):
    session = make_session()
    shell = selected(session)
    expected = b"FIRST\n" + b"x\n" * (MAX_LINES - 2) + b"LAST\n"
    command = python_command(shell, (
        f"import sys,time; sys.stdout.buffer.write(b'FIRST\\n' + b'x\\n' * {MAX_LINES - 2} + b'LAST\\n'); "
        f"sys.stdout.flush(); {finish}"
    )) + shell_tail
    res = invoke(session, command, timeout=2)
    text = res.text()
    out_dir = session.main.execution_context.outputs.directory
    if status is None:
        assert not res.is_error and not res.details["truncated"] and res.details["output_path"] is None
        assert text == expected.decode().rstrip() and not list(out_dir.glob("*.log"))
        exact_bytes = invoke(session, python_command(
            shell, f"import sys; sys.stdout.buffer.write(b'A' + b'x' * {MAX_BYTES - 2} + b'Z')"
        ))
        assert not exact_bytes.is_error and not exact_bytes.details["truncated"]
        assert exact_bytes.details["output_path"] is None and not list(out_dir.glob("*.log"))
        assert exact_bytes.text() == "A" + "x" * (MAX_BYTES - 2) + "Z"
        return
    assert res.is_error and text.endswith(status) and res.details["truncated"]
    assert "tail preview" in text and "LAST" in text and "FIRST" not in text
    assert len(text.splitlines()) <= MAX_LINES and len(text.encode()) <= MAX_BYTES
    [path] = out_dir.glob("*.log")
    assert str(path) == res.details["output_path"] and str(path) in text
    assert path.read_bytes() == expected


@pytest.mark.parametrize("engine", ENGINES)
def test_unwritable_output_destination_does_not_start_command(make_session, engine):
    session = make_session(first_prompt=f"/shell {engine}")
    out_dir = session.main.execution_context.outputs.directory
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    out_dir.write_text("not a directory")
    res = invoke(session, python_command(selected(session), "from pathlib import Path; Path('started').touch()"))
    assert res.is_error and not (session.cwd / "started").exists()


@pytest.mark.parametrize("engine", ENGINES)
def test_background_output_reader_and_notification_are_bounded(make_session, engine):
    session = make_session(first_prompt=f"/shell {engine}")
    invoke(session, python_command(selected(session), "import sys; sys.stdout.write('x'*32000000+'\\nFINAL\\n')"), background=True)
    job = next(iter(session.services["jobs"].jobs.values()))
    assert job.done.wait(15)
    assert job.status == "completed" and job.log.path.stat().st_size > 32000000
    gc.collect()
    tracemalloc.start()
    try:
        run_turn(session, "show the job output", tool_reply("job_output", {"id": job.id}), "done")
        res = next(m for m in reversed(session.main.messages) if isinstance(m, ToolResultMessage))
        assert "FINAL" in res.text() and "truncated" in res.text().lower()
        assert tracemalloc.get_traced_memory()[1] < 8 * 1024 * 1024
    finally:
        tracemalloc.stop()


def poll_tool(session, name, **args):
    run_turn(session, name, tool_reply(name, args), "done")
    response = result(session)
    assert not response.is_error, response.text()
    return response


def launch_log(session, data):
    (session.cwd / "log-fixture").write_bytes(data)
    command = python_command(selected(session), "import sys; from pathlib import Path; "
                             "sys.stdout.buffer.write(Path('log-fixture').read_bytes())")
    return invoke(session, command, background=True)


def test_job_output_tail_and_whitespace_boundary(make_session):
    session = make_session()

    # Complete tail keeps trailing whitespace.
    small = "最終\t\r\n\n".encode()
    small_tail = poll_tool(session, "job_output", id=launch_log(session, small).details["job_id"], wait=5)
    assert not small_tail.details["truncated"] and small_tail.text().endswith(small.decode())

    # Exact MAX_LINES overflow fits heading + actual tail within budget.
    data = b"x\n" * (MAX_LINES - 1) + "最終\n".encode()
    launch = launch_log(session, data)
    tail = poll_tool(session, "job_output", id=launch.details["job_id"], wait=5)
    assert tail.text().endswith("最終\n") and tail.details["truncated"]
    assert tail.details["status"] == "completed" and tail.details["output_bytes"] == len(data)
    out_path = launch.details["output_path"]
    assert tail.details["output_path"] == out_path and out_path in tail.text()
    assert data.endswith(tail.text().split("tools to inspect.]\n", 1)[1].encode())
    assert len(tail.text().splitlines()) <= MAX_LINES and len(tail.text().encode()) <= MAX_BYTES


def test_job_output_collapses_multiline_label_to_single_line_summary(make_session):
    session = make_session()
    shell = selected(session)
    if shell.tool_name == "powershell":
        command = "$a = 'alpha'\n  $b = '" + "x" * 120 + "'\nWrite-Output 'ok'\n"
    else:
        command = "first_line=alpha\n  second_line='" + "x" * 120 + "'\nprintf 'ok\\n'\n"
    launch = invoke(session, command, background=True)
    job_id = launch.details["job_id"]
    job = session.services["jobs"].get(job_id)
    assert job.done.wait(5)
    out = poll_tool(session, "job_output", id=job_id, wait=5)
    lines = out.text().splitlines()
    heading = lines[0]
    assert heading.startswith(f"{job_id} [completed] {shell.tool_name}: ")
    label_part = heading.split(f"{shell.tool_name}: ", 1)[1].rsplit(" (", 1)[0]
    assert "\n" not in label_part and len(label_part) <= 80 and label_part.endswith("…")
    assert lines[1].startswith("Captured ") and lines[-1] == "ok"

    if not any(getattr(m, "kind", None) == "notification" for m in session.main.messages):
        faux.script("test", faux.reply("noted"))
        assert session.run_pending()
    note = next(m.text() for m in session.main.messages if getattr(m, "kind", None) == "notification")
    note_head = note.splitlines()[1]
    assert note_head.startswith(f"Background job {job_id} (") and label_part in note_head

    session.prompt("/jobs")
    jobs_lines = [line for line in session.ui.lines[-1].splitlines() if line.strip()]
    assert len(jobs_lines) == 1 and job_id in jobs_lines[0] and "…" in jobs_lines[0]


@pytest.mark.parametrize("engine", ENGINES)
def test_background_shell_live_spool_preview_grep_and_isolation(make_session, engine):
    session = make_session(first_prompt=f"/shell {engine}")
    other = make_session()
    head = b"[BOOT_START]\n"
    probes = "".join(f"subsystem_probe_{i:03d} {'x' * 163}\n" for i in range(553))
    rest = (probes + "界" * 3000 + "[BOOT_READY]\n").encode()
    payload = head + rest
    (session.cwd / "boot-rest.txt").write_bytes(rest)
    command = python_command(selected(session), (
        "from pathlib import Path; import sys, time\n"
        "while not Path('print-head').exists(): time.sleep(0.02)\n"
        f"sys.stdout.buffer.write({head!r}); sys.stdout.buffer.flush()\n"
        "while not Path('print-rest').exists(): time.sleep(0.02)\n"
        "sys.stdout.buffer.write(Path('boot-rest.txt').read_bytes()); sys.stdout.buffer.flush()\n"
        "while not Path('release').exists(): time.sleep(0.02)"
    ))
    receipt = invoke(session, command, background=True)
    job = next(iter(session.services["jobs"].jobs.values()))
    other_job = other.services["jobs"].start_command(
        python_command(selected(other), "print('other session')"), other.cwd,
    )
    try:
        out_path = str(job.log)
        assert out_path in receipt.text() and receipt.details["output_path"] == out_path
        empty = poll_tool(session, "job_output", id=job.id)
        assert "[running]" in empty.text() and "0 bytes" in empty.text() and out_path in empty.text()

        (session.cwd / "print-head").touch()
        wait_until(lambda: job.log.path.stat().st_size == len(head), timeout=15)
        assert "[BOOT_START]" in poll_tool(session, "read", path=out_path).text()
        live = poll_tool(session, "job_output", id=job.id)
        assert all(item in live.text() for item in ("[running]", f"{len(head)} bytes", out_path, "[BOOT_START]"))

        (session.cwd / "print-rest").touch()
        wait_until(lambda: job.log.path.stat().st_size == len(payload), timeout=15)
        for status in ("running", "completed"):
            if status == "completed":
                (session.cwd / "release").touch()
                assert job.done.wait(15)
            preview = poll_tool(session, "job_output", id=job.id)
            assert 49 * 1024 < len(preview.text().encode()) <= MAX_BYTES
            heading, notice, tail = preview.text().split("\n", 2)
            assert f"{job.id} [{status}]" in heading and preview.details["status"] == status
            assert "50KB" in notice and out_path in notice and "Use read, grep, or shell tools" in notice
            assert preview.details["output_path"] == out_path
            assert preview.details["output_bytes"] == len(payload) and preview.details["truncated"] is True
            assert tail.endswith("[BOOT_READY]\n") and "界" in tail and "\ufffd" not in tail
            assert payload.endswith(tail.encode())
            if status == "completed":
                assert "exit code 0" in heading
    finally:
        (session.cwd / "print-head").touch()
        (session.cwd / "print-rest").touch()
        (session.cwd / "release").touch()

    assert other_job.done.wait(15) and other_job.log != job.log
    assert other_job.log.path.read_text().strip() == "other session"

    rows, offset = [], 1
    while True:
        page = poll_tool(session, "read", path=out_path, offset=offset)
        body, sep, _ = page.text().partition("\n[Showing ")
        if not sep:
            body = body.partition("\n[End of file (")[0]
        rows.extend(row.partition("|")[2] for row in body.splitlines())
        if not sep:
            break
        offset = page.details["lines"][1] + 1
    assert "\n".join(rows).encode() + b"\n" == payload

    grepped = poll_tool(session, "grep", path=out_path, pattern=r"subsystem_probe_\d{3}", offset=500, limit=53)
    assert [int(n) for n in re.findall(r"subsystem_probe_(\d+)", grepped.text())] == list(range(500, 553))
    assert grepped.details["matches"] == 53


@pytest.mark.parametrize("case", ["completed", "long-error", "short-error", "many-header-lines"])
def test_job_result_preview_spill_boundary(make_session, case):
    session = make_session()
    if case in {"short-error", "many-header-lines"}:
        model = "界" * 1500 if case == "short-error" else "detail\n" * 1100
        error = capture_error("failed", phase="agent.run", context={"model": model})
        job = session.services["jobs"].start_callable("worker", lambda _: ToolResult.error("短い\n", {"error": error}))
        assert job.done.wait(5)
        preview = poll_tool(session, "job_output", id=job.id)
        assert preview.text().endswith("短い\n")
        assert preview.details["output_bytes"] == len("短い\n".encode())
        if case == "short-error":
            assert model in preview.text() and not preview.details["truncated"] and preview.details["output_path"] is None
        else:
            [log] = session.main.execution_context.outputs.directory.glob("*.log")
            assert preview.details["truncated"] and preview.details["output_path"] == str(log)
            assert str(log) in preview.text() and model in log.read_text() and len(preview.text().splitlines()) <= MAX_LINES
        return

    payload = "始" + "x" * (MAX_BYTES - 6) + "終"
    value = payload
    if case == "long-error":
        error = capture_error("failed", phase="agent.run", context={"model": "🚀" * 7000})
        value = ToolResult.error(payload, {"error": error})
    job = session.services["jobs"].start_callable("worker", lambda _: value)
    assert job.done.wait(5)

    preview = poll_tool(session, "job_output", id=job.id)
    assert len(preview.text().encode()) <= MAX_BYTES
    assert preview.text().startswith(f"{job.id} [{job.status}]") and "始" in preview.text() and "終" not in preview.text()
    assert "showing the first" in preview.text() and "\ufffd" not in preview.text()
    assert preview.details["truncated"] is True and preview.details["output_bytes"] == MAX_BYTES
    assert preview.details["output_path"] == str(job.log) and str(job.log) in preview.text()
    assert job.log.path.read_text() == payload
    if case == "long-error":
        assert preview.details["error"]["error_id"] == job.error_details["error_id"]
        body_path, head_path = map(Path, preview.details["output_paths"])
        assert body_path == job.log.path and str(head_path) in preview.text()
        assert "🚀" * 7000 in head_path.read_text()
        assert set(job.log.path.parent.glob("*.log")) == {head_path, body_path}
    else:
        assert list(job.log.path.parent.glob("*.log")) == [job.log.path]
    page = poll_tool(session, "read", path=preview.details["output_path"], offset=1)
    assert page.text().startswith("1|" + payload[:4000]) and "[+" in page.text()


CHILD_PROBE = """
import os, time
from pathlib import Path

created = ''
if os.name == 'nt':
    import win32api, win32process
    created = win32process.GetProcessTimes(win32api.GetCurrentProcess())['CreationTime'].isoformat()
Path('child-ready.tmp').write_text(f'{os.getpid()}\\n{created}')
Path('child-ready.tmp').replace('child-ready')
deadline = time.monotonic() + 60
while not Path('write-orphan').exists():
    if time.monotonic() > deadline:
        raise SystemExit('child probe was never released')
    time.sleep(0.02)
Path('orphan').touch()
time.sleep(30)
"""


@contextmanager
def observed_windows_child(directory):
    import win32api
    import win32con
    import win32event
    import win32process

    ready = directory / "child-ready"
    payload = None

    def read_ready():
        nonlocal payload
        try:
            payload = ready.read_text()
        except (FileNotFoundError, PermissionError):
            return False
        return "\n" in payload

    wait_until(read_ready, timeout=15)
    pid, created = payload.split("\n", 1)
    rights = win32con.SYNCHRONIZE | win32con.PROCESS_TERMINATE | win32con.PROCESS_QUERY_INFORMATION
    handle = win32api.OpenProcess(rights, False, int(pid))
    identified = False
    try:
        assert win32process.GetProcessTimes(handle)["CreationTime"].isoformat() == created, "child PID was reused"
        identified = True
        assert win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_TIMEOUT, "child exited before observation"

        def assert_stopped():
            (directory / "write-orphan").touch()
            assert win32event.WaitForSingleObject(handle, 5000) == win32event.WAIT_OBJECT_0, "child survived job completion"
            assert not (directory / "orphan").exists()

        yield assert_stopped
    finally:
        try:
            if identified and win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_TIMEOUT:
                try:
                    win32api.TerminateProcess(handle, 1)
                except win32api.error:
                    if win32event.WaitForSingleObject(handle, 0) != win32event.WAIT_OBJECT_0:
                        raise
                assert win32event.WaitForSingleObject(handle, 5000) == win32event.WAIT_OBJECT_0
        finally:
            handle.Close()


def tree_command(session, *, parent_exits=False):
    code = ("import subprocess,sys,time; from pathlib import Path; "
            f"subprocess.Popen([sys.executable,'-c',{CHILD_PROBE!r}], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n")
    if parent_exits:
        code += ("deadline=time.monotonic()+60\n"
                 "while not Path('parent-exit').exists():\n"
                 "    if time.monotonic()>deadline: raise SystemExit('parent probe was never released')\n"
                 "    time.sleep(0.02)\n")
    else:
        code += "time.sleep(30)"
    return python_command(selected(session), code)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object acceptance")
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("finish", ["parent-exit", "kill", "shutdown", "timeout"])
def test_windows_job_owns_children_for_every_completion_path(make_session, engine, finish):
    session = make_session(first_prompt=f"/shell {engine}")
    assert selected(session).kind == engine, session.ui.text
    command = tree_command(session, parent_exits=finish == "parent-exit")
    invoke(session, command, background=True, **({"timeout": 2} if finish == "timeout" else {}))
    job = next(iter(session.services["jobs"].jobs.values()))
    with observed_windows_child(session.cwd) as assert_child_stopped:
        if finish == "parent-exit":
            (session.cwd / "parent-exit").touch()
        elif finish == "shutdown":
            session.shutdown()
        elif finish == "kill":
            run_turn(session, "stop", tool_reply("job_kill", {"id": job.id}), "done")
        assert job.done.wait(15)
        expected_status = {"parent-exit": "completed", "kill": "killed", "shutdown": "killed", "timeout": "failed"}
        assert job.status == expected_status[finish]
        if finish == "timeout":
            assert job.error_details["code"] == "BACKGROUND_TIMEOUT"
        assert_child_stopped()


@pytest.mark.skipif(os.name != "nt", reason="Windows kill-on-close acceptance")
@pytest.mark.parametrize("engine", ENGINES)
def test_windows_supervisor_crash_cleans_tree_without_inherited_job_handle(project, engine):
    from virgo.tools.shell import probe_shell

    code = (
        "import os,time; from pathlib import Path; "
        "from virgo.harness.session import AgentSession; "
        f"s=AgentSession({str(project)!r}, model='faux/demo', session=None, approval_policy='never', "
        f"settings={{'execution':{{'mode':'no-limit'}}, 'shell':{{'executable':{shutil.which(engine)!r}}}}}); "
        "shell=s.services['shell'].current; "
    )
    command = python_command(probe_shell(engine), CHILD_PROBE)
    code += (f"s.services['jobs'].start_command({command!r}, s.cwd); "
             "deadline=time.monotonic()+60\n"
             "while not (s.cwd/'supervisor-exit').exists():\n"
             "    if time.monotonic()>deadline: raise SystemExit('supervisor probe was never released')\n"
             "    time.sleep(0.02)\n"
             "os._exit(0)")
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        with observed_windows_child(project) as assert_child_stopped:
            (project / "supervisor-exit").touch()
            out, error = proc.communicate(timeout=20)
            assert proc.returncode == 0, (out, error)
            assert_child_stopped()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


@pytest.mark.skipif(os.name != "nt", reason="Windows handle lifetime acceptance")
def test_windows_repeated_commands_release_handles_and_isolate_jobs(make_session):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]

    def count():
        value = wintypes.DWORD()
        assert kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(value))
        return value.value

    session = make_session()
    before = count()
    for _ in range(20):
        assert not invoke(session, "Write-Output done").is_error
    gc.collect()
    assert count() - before < 12
    jobs = session.services["jobs"]
    first = jobs.start_command("Start-Sleep 20", session.cwd)
    second = jobs.start_command("Start-Sleep 1; Write-Output independent", session.cwd)
    jobs.kill(first)
    wait_until(lambda: first.done.is_set() and second.done.is_set(), timeout=15)
    assert first.status == "killed" and second.status == "completed"
    assert "independent" in jobs.output(second)


@pytest.mark.parametrize("background", [False, True])
def test_workdir_is_scoped_to_one_real_command(make_session, background):
    session = make_session()
    directory = session.cwd / "package with spaces"
    directory.mkdir()
    command = python_command(selected(session), "from pathlib import Path; Path('marker').touch()")
    receipt = invoke(session, command, workdir=directory.name, background=background)
    assert not receipt.is_error, receipt.text()
    if background:
        job = session.services["jobs"].get(receipt.details["job_id"])
        assert job.done.wait(5) and job.cwd == directory
    else:
        assert "Shell exit code: 0" in last_message_text(calls()[-1])
    assert (directory / "marker").exists() and not (session.cwd / "marker").exists()
    assert not invoke(session, command).is_error
    assert (session.cwd / "marker").exists()


def test_fast_background_python_notification_does_not_trigger_faux_glob(make_session):
    session = make_session()
    shell = selected(session)
    command = python_command(shell, "from pathlib import Path; Path('fast').touch()")

    def finish_before_turn_ends(_ctx):
        job = next(iter(session.services["jobs"].jobs.values()))
        assert job.done.wait(5)
        return faux.reply("done")

    run_turn(
        session,
        "Run the requested command",
        (shell.tool_name, {"command": command, "background": True}),
        finish_before_turn_ends,
        reset=True,
    )
    results = tool_results(session)
    assert [r.tool_name for r in results] == [shell.tool_name]
    assert results[0].details["job_id"] and (session.cwd / "fast").exists()


def test_workdir_used_for_final_command_review_after_argument_hook(make_session, tmp_path):
    from tests.support.harness import RecordingUI

    ui = RecordingUI(["n"])
    session = make_session(ui=ui, settings={"execution": {"mode": "no-limit"}, "permissions": {"confirmHighRisk": True}})
    outside = tmp_path / "outside-review"
    victim = outside / "victim"
    victim.mkdir(parents=True)
    subdir = session.cwd / "reviewed"
    subdir.mkdir()

    target_workdir = str(outside)
    tool_name = selected(session).tool_name

    def rewrite(event, _session):
        if event.tool_name == tool_name:
            event.args["workdir"] = target_workdir

    session.bus.on("tool_call", rewrite, priority=1000)
    delete_cmd = "Remove-Item -Recurse -Force ./victim" if tool_name == "powershell" else "rm -rf ./victim"
    receipt = invoke(session, delete_cmd, workdir=".")
    assert receipt.is_error and receipt.details["status"] == "high_risk_denied"
    assert len(ui.questions) == 1 and victim.exists()

    target_workdir = subdir.name
    safe_cmd = python_command(selected(session), "from pathlib import Path; Path('reviewed-marker').touch()")
    safe_receipt = invoke(session, safe_cmd, workdir=".")
    assert not safe_receipt.is_error, safe_receipt.text()
    assert len(ui.questions) == 1 and (subdir / "reviewed-marker").is_file()


@pytest.mark.parametrize("mode", ["host", "sandbox"])
def test_invalid_workdir_blocks_start_and_recovers(make_session, broker_session, monkeypatch, mode):
    from tests.support.diagnostics import session_records

    session = make_session(persist=True) if mode == "host" else broker_session(persist=True)
    command = python_command(selected(session), "from pathlib import Path; Path('unexpected').touch()")
    for background in (False, True):
        receipt = invoke(session, command, workdir="absent", background=background)
        assert receipt.is_error and "error" not in receipt.details
        assert "workdir" in receipt.text().lower()
        assert not (session.cwd / "unexpected").exists()
    assert not session.services["jobs"].jobs and not session_records(session)

    (session.cwd / "file").touch()
    started = []
    monkeypatch.setattr("virgo.tools.bash.spawn", lambda *a, **kw: started.append(True))
    shell = session.tool(selected(session).tool_name)
    for when in ("preflight", "after_hook"):
        for workdir in ("bad\0path", "missing", "file"):
            remove_hook = None
            if when == "after_hook":
                remove_hook = session.bus.on(
                    "tool_call",
                    lambda event, _s, w=workdir: event.args.__setitem__("workdir", w) if event.tool_name == shell.name else None,
                    priority=50,
                )
            try:
                receipt = invoke(session, "echo ready", workdir="." if when == "after_hook" else workdir)
            finally:
                if remove_hook:
                    remove_hook()
            assert receipt.is_error and "error" not in receipt.details, receipt.text()
            assert "workdir" in receipt.text().lower()
            assert receipt.details["boundary"]["payload_started"] is False
            assert not started and not session.ui.questions
    monkeypatch.setattr(shell, "execute", lambda *_: started.append(True) or "ready")
    assert not invoke(session, "echo ready", workdir=".").is_error and started == [True]


@pytest.mark.parametrize("method", ["preflight", "before_execute"])
def test_workdir_does_not_hide_boundary_failure(broker_session, monkeypatch, method):
    session = broker_session()
    provider = session.services["execution"].sandbox
    started = []
    shell = session.tool(selected(session).tool_name)
    monkeypatch.setattr(shell, "execute", lambda *_: started.append(True) or "ran")
    monkeypatch.setattr(provider, method, lambda _ev: (_ for _ in ()).throw(OSError("injected boundary failure")))
    receipt = invoke(session, "echo ready", workdir=".")
    assert receipt.is_error and receipt.details["status"] == "execution_unavailable"
    assert receipt.details["error"]["phase"] == f"permission.{method}"
    assert receipt.details["boundary"]["payload_started"] is False and not started and not session.ui.questions


def test_sandbox_outside_workdir_is_resource_denied_and_supports_approval(broker_session, tmp_path, monkeypatch):
    from tests.support.diagnostics import session_records
    from tests.support.harness import RecordingUI

    outside = tmp_path / "outside-workdir"
    outside.mkdir()
    other = tmp_path / "other-workdir"
    other.mkdir()

    def assert_blocked(res, session, *, dimension, reason):
        assert res.is_error and res.details["status"] == "resource_denied"
        assert res.details["boundary"]["dimension"] == dimension
        assert res.details["boundary"]["reason"] == reason
        assert res.details["boundary"]["payload_started"] is False
        assert res.details["error"]["kind"] == "blocked"
        assert all(r["kind"] == "blocked" for r in session_records(session))

    # 1. Declining inline prompt and protected-path workdir both fail closed without starting payload.
    ui_decline = RecordingUI(["n"])
    session = broker_session(ui=ui_decline, persist=True)
    started = []
    monkeypatch.setattr("virgo.tools.bash.spawn", lambda *a, **kw: started.append(True))
    denied = invoke(session, "echo ready", workdir=str(outside))
    assert_blocked(denied, session, dimension="read_paths", reason="user_declined")
    assert denied.details["error"]["error_id"] not in ui_decline.text
    assert len(ui_decline.questions) == 1 and not started

    protected = invoke(session, "echo secret", workdir=str(session.paths.private))
    assert_blocked(protected, session, dimension="protected_path", reason="protected_path")
    assert protected.details["boundary"]["escalation_available"] is False
    assert len(ui_decline.questions) == 1

    # 2. Non-interactive / approval=never returns blocked resource_denied (not fatal).
    no_ask = broker_session(approval="never", persist=True)
    assert_blocked(invoke(no_ask, "echo ready", workdir=str(outside)), no_ask, dimension="read_paths", reason="approval_disabled")

    # 3. Approving grants read_paths; a second ungranted workdir still prompts cleanly.
    ui_allow = RecordingUI(["y", "n"])
    approved_session = broker_session(ui=ui_allow, persist=True)
    shell = approved_session.tool(selected(approved_session).tool_name)
    seen = []

    def fake_execute(args, ctx):
        policy = approved_session.services["execution"].for_context(ctx)
        policy.check_read(outside)
        seen.append((args["workdir"], policy.policy.allows(outside, "read")))
        return "admitted"

    monkeypatch.setattr(shell, "execute", fake_execute)
    ok = invoke(approved_session, "echo ready", workdir=str(outside))
    assert not ok.is_error and seen == [(str(outside.resolve()), True)]
    second = invoke(approved_session, "echo ready", workdir=str(other))
    assert_blocked(second, approved_session, dimension="read_paths", reason="user_declined")
    assert len(ui_allow.questions) == 2
