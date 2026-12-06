"""Broker file boundaries and required native platform acceptance.

Native cases must launch a payload before counting as isolation evidence.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from virgo.ai.providers import faux
from virgo.execution import FileAccessDenied
from virgo.harness.extensions import ExtensionAPI

from tests.support import native_cases
from tests.support.harness import run_turn, tool_results, wait_until
from tests.support.sandbox import (
    assert_stays_absent,
    cancel_after_ready,
    native_session,
    python_command,
    run,
    run_tool,
)
from tests.support.shell import selected


@pytest.fixture
def native(make_session):
    return native_session(make_session, {"linux", "darwin"})


@pytest.mark.native
@pytest.mark.parametrize("case", native_cases.WORKSPACE_CASES)
def test_native_workspace_contract(native, project, case):
    case(native, project)


@pytest.fixture
def short_workspace():
    """Keep AF_UNIX paths under Darwin's sun_path limit."""
    with tempfile.TemporaryDirectory(prefix="vgf-", dir="/tmp") as directory:
        yield Path(directory).resolve()


def test_workspace_file_tools_obey_sandbox_even_with_accept_all(broker_session, project):
    session = broker_session(refresh_models=False)
    outside = project.parent / "outside.txt"
    run_turn(
        session, "Try paths under the same mandatory filesystem ceiling",
        faux.reply(
            tools=[
                ("write", {"path": str(outside), "content": "no"}),
                ("write", {"path": ".virgo/settings.json", "content": "{}"}),
                ("write", {"path": "allowed.txt", "content": "yes"}),
            ]
        ),
        "done",
        reset=True,
    )
    assert not outside.exists() and not (project / ".virgo/settings.json").exists()
    assert (project / "allowed.txt").read_text() == "yes"
    assert [r.is_error for r in tool_results(session)] == [True, True, False]


@pytest.mark.parametrize("tool", ["write", "edit"])
@pytest.mark.parametrize("location", ["outside", "metadata", "workspace"])
def test_sandbox_file_tools_atomic_replace_preserves_hardlink_targets(broker_session, project, tool, location):
    """Atomic replacement breaks hardlinks onto a fresh inode without mutating external/metadata targets."""
    source = {
        "outside": project.parent / "outside.txt",
        "metadata": project / ".git" / "config",
        "workspace": project / "source.txt",
    }[location]
    source.parent.mkdir(exist_ok=True)
    source.write_text("original\n")
    alias = project / "ordinary.txt"
    os.link(source, alias)
    session = broker_session(refresh_models=False, extensions=False)
    arguments = (
        {"path": alias.name, "content": "changed\n"}
        if tool == "write"
        else {"path": alias.name, "old_string": "original", "new_string": "changed"}
    )
    result = run_tool(session, "Update the ordinary project file", tool, arguments)
    assert not result.is_error, result.text()
    assert alias.read_text() == "changed\n"
    assert source.read_text() == "original\n"


def test_edit_requires_explicit_replacement(broker_session, project):
    session = broker_session(refresh_models=False, extensions=False)
    path = project / "config.txt"
    path.write_bytes(b"first\nsecond\n")
    rejected = run_tool(session, "Edit the config", "edit", {"path": path.name, "old_string": "second\n"})
    assert rejected.is_error and "new_string" in rejected.text()
    assert path.read_bytes() == b"first\nsecond\n"

    deleted = run_tool(session, "Remove the second line", "edit", {
        "path": path.name, "old_string": "second\n", "new_string": "",
    })
    assert not deleted.is_error and path.read_bytes() == b"first\n"


def test_incomplete_search_notice_survives_output_paging(broker_session, project, monkeypatch):
    monkeypatch.setattr("virgo.tools.fs.search.shutil.which", lambda _: None)
    monkeypatch.setattr("virgo.tools.fs.MAX_WALK_FILES", 1)
    (project / "a").write_text(("hit" + "x" * 490 + "\n") * 120)
    (project / "z").touch()
    session = broker_session(refresh_models=False, extensions=False)
    result = run_tool(session, "Search for matching lines", "grep", {"pattern": "hit", "limit": 120})
    assert result.details["output_path"] in result.text()
    assert "incomplete" in result.text().lower()


def test_sandbox_file_mutation_roundtrip_and_failed_edit(broker_session, project):
    """Fresh-inode writes retain content/mode and do not commit a failed edit.

    Failure modes: a new nested file cannot be created; overwrite loses executable
    permissions; edit translates BOM/CRLF; a rejected edit replaces the inode or
    changes its bytes; successful or failed operations leave staging files.
    """
    session = broker_session(refresh_models=False, extensions=False)
    target = project / "nested" / "ordinary.txt"
    text = "\ufefforiginal\r\n"
    for index, (tool, arguments) in enumerate(
        [
            ("write", {"path": str(target), "content": text}),
            ("write", {"path": str(target), "content": text}),
            ("edit", {"path": str(target), "old_string": "original", "new_string": "changed"}),
        ]
    ):
        result = run_tool(session, "Update the ordinary file", tool, arguments)
        assert not result.is_error, result.text()
        if os.name == "posix":
            if index == 0:
                target.chmod(0o751)
            else:
                assert target.stat().st_mode & 0o777 == 0o751
    assert target.read_bytes() == "\ufeffchanged\r\n".encode()
    before = target.stat()
    metadata_before = {p.relative_to(project) for p in (project / ".virgo").rglob("*")}
    assert not any((project / p).is_file() for p in metadata_before)
    for old, new in [("missing", "bad"), ("changed", "changed")]:
        result = run_tool(
            session, "Attempt an edit that cannot change the file",
            "edit", {"path": str(target), "old_string": old, "new_string": new},
        )
        assert result.is_error
        assert target.stat().st_ino == before.st_ino and target.stat().st_mode == before.st_mode
        assert target.read_bytes() == "\ufeffchanged\r\n".encode()
        assert {p.relative_to(project) for p in (project / ".virgo").rglob("*")} == metadata_before


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX native workspace mutation")
@pytest.mark.parametrize("tool", ["write", "edit"])
def test_sandbox_file_tool_rejects_path_replacement_after_permission_check(
    broker_session, project, monkeypatch, tool
):
    """A workspace entry changed after permission review must not redirect I/O.

    Failure modes: the permission gate checks a normal file; a concurrent
    workspace writer replaces it while the Core tool waits for its existing
    file lock; write/edit follows the replacement and changes a sibling file.
    No permission or execution function is replaced in this assembled scenario.
    """
    from virgo.tools import fs as fs_mod

    target = project / "ordinary.txt"
    outside = project.parent / "outside-file.txt"
    target.write_text("original\n")
    outside.write_text("original\n")
    session = broker_session(refresh_models=False, extensions=False)
    arguments = (
        {"path": "ordinary.txt", "content": "changed\n"}
        if tool == "write"
        else {"path": "ordinary.txt", "old_string": "original", "new_string": "changed"}
    )
    faux.script("test", faux.reply(tools=[(tool, arguments)]), faux.reply("done"))
    errors = []

    def execute():
        try:
            session.prompt("Update the ordinary project file")
        except Exception as error:
            errors.append(error)

    original_lock = fs_mod.file_lock
    reached = threading.Event()

    def hooked_lock(path):
        lock = original_lock(path)
        if path == target:
            reached.set()
        return lock

    monkeypatch.setattr(fs_mod, "file_lock", hooked_lock)

    # Wait for the real executor, after both permission checkpoints. Holding
    # its normal per-file lock makes the filesystem change deterministic.
    with original_lock(target):
        worker = threading.Thread(target=execute, daemon=True)
        worker.start()
        assert reached.wait(10), "The Core file executor did not reach the locked operation"
        target.unlink()
        target.symlink_to(outside)
    worker.join(10)
    assert not worker.is_alive()
    assert not errors, errors
    assert outside.read_text() == "original\n", "The checked workspace path redirected a host write"
    assert tool_results(session)[-1].is_error


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX project context symlinks")
@pytest.mark.parametrize("route", ["rebuild", "child"])
def test_sandbox_project_context_symlink_never_reaches_provider(broker_session, project, route):
    """Automatic prompt reads must not disclose a metadata link's host target.

    Failure modes: shell selection/compaction rebuilds cached instructions by
    following a payload-created AGENTS.md link; a new child eagerly reads that
    link; the shell rejects it only after its contents have reached the model;
    filtering project instructions also removes explicitly trusted user context.
    """
    from tests.support.harness import calls

    (project.parent / "home" / "AGENTS.md").write_text("trusted-user-context-marker")
    secret = project.parent / "private-context-secret.txt"
    secret.write_text("credential-never-automatic-project-context")
    session = broker_session(refresh_models=False, extensions=False)
    # Linux can create absent metadata names. Reproduce the state after such a
    # payload without requiring this broker-data-flow check to launch a backend.
    (project / "AGENTS.md").symlink_to(secret)
    if route == "rebuild":
        session.prompt("/shell auto")
        run_turn(session, "Check project context", "done", reset=True)
    else:
        api = ExtensionAPI(session, "sandbox-context")
        child = api.create_runtime("context-child", "subagent", parent=session.main)
        try:
            faux.script("test", faux.reply("done"))
            child.agent.prompt("Check project context")
        finally:
            api.release_runtime(child)
    requests = calls()
    assert requests
    for request in requests:
        assert "credential-never-automatic-project-context" not in request["system"]
        assert "trusted-user-context-marker" in request["system"]
    assert secret.read_text() == "credential-never-automatic-project-context"


def test_sandbox_child_context_uses_origin_workspace_not_replacement_cwd(broker_session, project):
    """Changing child cwd must not import another workspace or ancestor context."""
    from tests.support.harness import calls

    (project.parent / "home" / "AGENTS.md").write_text("trusted-user-context-marker")
    (project / "AGENTS.md").write_text("origin-workspace-instructions")
    (project.parent / "AGENTS.md").write_text("outside-ancestor-private-context")
    other = project.parent / "outside-context-workspace"
    other.mkdir()
    (other / "AGENTS.md").write_text("replacement-cwd-private-context")
    session = broker_session(refresh_models=False, extensions=False)
    api = ExtensionAPI(session, "sandbox-context-origin")
    child = api.create_runtime("outside-context-child", "subagent", parent=session.main, cwd=other)
    try:
        faux.script("test", faux.reply("done"))
        child.agent.prompt("Inspect the original task's project instructions")
        requests = calls()
        assert requests
        for request in requests:
            assert "origin-workspace-instructions" in request["system"]
            assert "trusted-user-context-marker" in request["system"]
            assert "outside-ancestor-private-context" not in request["system"]
            assert "replacement-cwd-private-context" not in request["system"]
    finally:
        api.release_runtime(child)


@pytest.mark.native
def test_native_workspace_write_and_indirect_escape(native, project):
    native_cases.workspace_write_and_indirect_escape(native, project)
    # The direct payload is not enough: a child process must not gain an
    # outside write through a workspace symlink either.
    with tempfile.TemporaryDirectory(prefix="virgo-boundary-", dir=sys.prefix) as directory:
        outside = Path(directory) / "external.txt"
        outside.write_text("original")
        (project / "escape-link").symlink_to(outside)
        source = (
            "from pathlib import Path; import subprocess, sys; "
            "Path('local.txt').write_text('yes'); "
            "subprocess.run([sys.executable, '-c', "
            "\"from pathlib import Path; Path('escape-link').write_text('bad')\"], check=True)"
        )
        result = run(native, python_command(native, source))
        assert result.is_error, result.text()
        assert (project / "local.txt").read_text() == "yes"
        assert outside.read_text() == "original"
        assert result.details["boundary"]["payload_started"] is True


@pytest.mark.native
def test_native_network_and_environment_isolation(native, project, monkeypatch):
    native_cases.network_and_environment_isolation(native, project, monkeypatch)


@pytest.mark.native
def test_native_failure_and_timeout_are_not_reclassified(native):
    native_cases.failure_and_timeout_are_not_reclassified(native)


@pytest.mark.native
def test_native_existing_metadata_is_readonly(native, project):
    """Unapproved .virgo stays read-only in Shell while .git and AGENTS.md are open for normal workflow."""
    (project / ".virgo").mkdir()
    (project / ".virgo" / "settings.json").write_text("original")
    (project / ".git").mkdir()
    (project / ".git" / "config").write_text("original")
    (project / "AGENTS.md").write_text("original")

    virgo_res = run(native, python_command(native, "from pathlib import Path; Path('.virgo/settings.json').write_text('bad')"))
    assert virgo_res.is_error and (project / ".virgo" / "settings.json").read_text() == "original"

    for name in (".git/config", "AGENTS.md"):
        ok_res = run(native, python_command(native, f"from pathlib import Path; Path({name!r}).write_text('updated')"))
        assert not ok_res.is_error and (project / name).read_text() == "updated"


@pytest.mark.native
@pytest.mark.parametrize("location", ["outside", "metadata"])
def test_native_cannot_create_hardlink_from_readonly_source(native, project, location):
    """A clean launch cannot mutate a read-only runtime or .virgo file through hardlink creation."""
    with tempfile.TemporaryDirectory(prefix="virgo-link-source-", dir=sys.prefix) as directory:
        source = (Path(directory) / "outside.txt" if location == "outside" else
                  project / ".virgo" / "config")
        source.parent.mkdir(exist_ok=True)
        source.write_text("original")
        result = run(native, python_command(native,
            f"import os; from pathlib import Path; os.link({str(source)!r}, 'new-alias.txt'); "
            "Path('new-alias.txt').write_text('changed')"
        ))
        assert source.read_text() == "original", result.text()
        assert result.is_error and not (project / "new-alias.txt").exists(), result.text()


@pytest.mark.native
@pytest.mark.parametrize("finish", ["exit", "timeout", "cancel"])
def test_native_descendant_process_group_is_reaped_with_command(native, project, finish):
    """Command completion must reap same-process-group descendants and release scratch.

    Failure modes: a same-group child or grandchild ignoring SIGTERM survives
    normal exit, timeout or cancellation; cleanup removes private scratch while
    descendants still hold workspace writes; timeout/cancellation is mislabeled.
    On Linux, the PID namespace also reaps detached (setsid) descendants.
    """
    ready = project / "descendant-ready"
    late = project / "descendant-late-write"
    scratch_file = project / "command-scratch-path"
    grandchild_source = (
        "import signal, time; from pathlib import Path; "
        "signal.alarm(8); signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path('descendant-ready').write_text('ready'); "
        "time.sleep(2.5); Path('descendant-late-write').write_text('survived')"
    )
    child_source = (
        "import signal, subprocess, sys; "
        "signal.alarm(10); "
        f"subprocess.Popen([sys.executable, '-I', '-S', '-c', {grandchild_source!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()"
    )
    source = (
        "import os, signal, subprocess, sys, time\nfrom pathlib import Path\n"
        "signal.alarm(12)\n"
        "Path('command-scratch-path').write_text(os.environ['TMPDIR'])\n"
        f"subprocess.Popen([sys.executable, '-I', '-S', '-c', {child_source!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "while not Path('descendant-ready').exists():\n"
        "    time.sleep(0.02)\n"
        + ("time.sleep(10)\n" if finish != "exit" else "")
    )
    command = python_command(native, source)
    if finish == "cancel":
        result = cancel_after_ready(native, command, ready, timeout=15, wait=10)
    else:
        result = run(native, command, timeout=2 if finish == "timeout" else 15)
    assert scratch_file.exists(), result.text()
    assert not Path(scratch_file.read_text()).exists(), "Private scratch must be removed after completion"
    assert ready.exists(), result.text()
    expected = {"exit": "ok", "timeout": "timeout", "cancel": "aborted"}[finish]
    assert result.details["status"] == expected, result.text()
    assert result.is_error == (finish != "exit")
    assert result.details["boundary"]["cleanup"] == "executor_completed"
    assert_stays_absent(late, 3.0)

    if sys.platform == "linux" and finish == "exit":
        linux_ready = project / "linux-detached-ready"
        linux_late = project / "linux-detached-late-write"
        linux_scratch = project / "linux-detached-scratch-path"
        detached_child = (
            "import signal, time; from pathlib import Path; "
            "signal.alarm(8); signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "Path('linux-detached-ready').write_text('ready'); "
            "time.sleep(2); Path('linux-detached-late-write').write_text('survived')"
        )
        detached_parent = (
            "import os, signal, subprocess, sys, time\nfrom pathlib import Path\n"
            "signal.alarm(10)\n"
            "Path('linux-detached-scratch-path').write_text(os.environ['TMPDIR'])\n"
            f"subprocess.Popen([sys.executable, '-I', '-S', '-c', {detached_child!r}], "
            "start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "while not Path('linux-detached-ready').exists():\n"
            "    time.sleep(0.02)\n"
        )
        linux_result = run(native, python_command(native, detached_parent), timeout=15)
        assert not linux_result.is_error and linux_result.details["status"] == "ok", linux_result.text()
        assert linux_result.details["boundary"]["cleanup"] == "executor_completed"
        assert linux_ready.exists(), linux_result.text()
        assert linux_scratch.exists() and not Path(linux_scratch.read_text()).exists()
        assert_stays_absent(linux_late, 2.5)


@pytest.mark.native
def test_native_posix_spawn_preserves_common_use_and_reaps_child(native, project):
    """Ordinary posix_spawn must work and same-group spawned children must be reaped.

    Failure modes: sandbox policy blocks ordinary posix_spawn; a spawned child
    that ignores SIGTERM retains workspace writes after command completion.
    On Linux, posix_spawn with setpgroup=0 is also reaped by the PID namespace.
    """
    normal_source = (
        "import signal; from pathlib import Path; signal.alarm(8); "
        "Path('ordinary-posix-spawn').write_text('spawned')"
    )
    child_source = """import signal, time
from pathlib import Path
signal.alarm(8)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path('spawn-child-ready').write_text('ready')
time.sleep(2.5)
Path('spawn-child-late-write').write_text('survived')
"""
    source = f"""import os, signal, sys, time
from pathlib import Path
signal.alarm(8)
pid = os.posix_spawn(sys.executable, [sys.executable, '-I', '-S', '-c', {normal_source!r}], os.environ)
assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
actions = [(os.POSIX_SPAWN_OPEN, fd, os.devnull, os.O_RDWR, 0) for fd in range(3)]
os.posix_spawn(sys.executable, [sys.executable, '-I', '-S', '-c', {child_source!r}],
               os.environ, file_actions=actions)
deadline = time.monotonic() + 5
while not Path('spawn-child-ready').exists():
    assert time.monotonic() < deadline, 'The spawned child did not become ready'
    time.sleep(0.02)
"""
    result = run(native, python_command(native, source), timeout=10)
    assert not result.is_error and result.details["status"] == "ok", result.text()
    assert result.details["boundary"]["cleanup"] == "executor_completed"
    assert (project / "ordinary-posix-spawn").read_text() == "spawned"
    assert (project / "spawn-child-ready").exists(), result.text()
    late = project / "spawn-child-late-write"
    assert_stays_absent(late, 3.0)

    if sys.platform == "linux":
        detached_source = """import signal, time
from pathlib import Path
signal.alarm(8)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path('spawn-detached-ready').write_text('ready')
time.sleep(2)
Path('spawn-detached-late-write').write_text('survived')
"""
        linux_source = f"""import os, signal, sys, time
from pathlib import Path
signal.alarm(8)
actions = [(os.POSIX_SPAWN_OPEN, fd, os.devnull, os.O_RDWR, 0) for fd in range(3)]
os.posix_spawn(sys.executable, [sys.executable, '-I', '-S', '-c', {detached_source!r}],
               os.environ, file_actions=actions, setpgroup=0)
deadline = time.monotonic() + 5
while not Path('spawn-detached-ready').exists():
    assert time.monotonic() < deadline, 'The detached posix_spawn child did not become ready'
    time.sleep(0.02)
"""
        linux_result = run(native, python_command(native, linux_source), timeout=10)
        assert not linux_result.is_error and linux_result.details["status"] == "ok", linux_result.text()
        assert linux_result.details["boundary"]["cleanup"] == "executor_completed"
        assert (project / "spawn-detached-ready").exists(), linux_result.text()
        detached_late = project / "spawn-detached-late-write"
        assert_stays_absent(detached_late, 2.5)


@pytest.mark.native
def test_native_command_cleanup_preserves_independent_background_job(native, make_session, project):
    """Completion and cancellation must clean only their own command envelope.

    Failure modes: a shared containment identity kills another active command;
    a stale running-job record conceals that collateral termination; normal
    background completion leaves its process or private scratch behind. The
    background process acknowledges each completed cleanup and self-terminates
    on a short deadline even if an assertion or broker cleanup fails.
    """
    background_source = """import os, signal, time
from pathlib import Path
signal.alarm(15)
Path('independent-background-scratch').write_text(os.environ['TMPDIR'])
Path('independent-background-ready').write_text('ready')
for stage in ('exit', 'cancel'):
    while not Path('check-background-after-' + stage).exists():
        time.sleep(0.02)
    Path('background-alive-after-' + stage).write_text('alive')
while not Path('finish-independent-background').exists():
    time.sleep(0.02)
Path('independent-background-finished').write_text('finished')
"""
    session = make_session(
        settings={"extensions": {"background": {"enabled": True}},
                  **native.settings.overrides},
        refresh_models=False,
    )
    jobs = session.services["jobs"]
    job = None
    foreground = python_command(native,
        "import signal,time; from pathlib import Path; signal.alarm(12); "
        "Path('independent-cancel-ready').write_text('ready'); time.sleep(10)"
    )

    try:
        result = run(session, python_command(native, background_source), background=True, timeout=15)
        assert not result.is_error, result.text()
        assert len(jobs.jobs) == 1
        job = next(iter(jobs.jobs.values()))
        wait_until((project / "independent-background-ready").exists)

        result = run(session, "printf foreground-completed")
        assert not result.is_error and result.details["status"] == "ok", result.text()
        assert "foreground-completed" in result.text()
        (project / "check-background-after-exit").write_text('check')
        wait_until((project / "background-alive-after-exit").exists)
        assert not job.done.is_set() and job.proc.poll() is None

        result = cancel_after_ready(session, foreground, project / "independent-cancel-ready", timeout=12, wait=5)
        assert result.is_error and result.details["status"] == "aborted"
        (project / "check-background-after-cancel").write_text('check')
        wait_until((project / "background-alive-after-cancel").exists)
        assert not job.done.is_set() and job.proc.poll() is None

        (project / "finish-independent-background").write_text('finish')
        assert job.done.wait(5), "The independent background command did not finish"
        assert job.status == "completed" and job.exit_code == 0, jobs.output(job)
        assert (project / "independent-background-finished").read_text() == "finished"
        assert job.proc.poll() is not None
        scratch = Path((project / "independent-background-scratch").read_text())
        assert not scratch.exists(), "Normal background completion must remove its private scratch"
    finally:
        (project / "finish-independent-background").write_text('finish')
        if job is not None and not job.done.is_set():
            jobs.kill(job)
            job.done.wait(5)


@pytest.mark.skipif(os.name != "posix", reason="POSIX metadata symlinks")
@pytest.mark.parametrize("tool", ["write", "edit"])
def test_sandbox_file_mutation_rejects_metadata_symlink(broker_session, project, tool):
    """Atomic staging never touches .virgo, and writes through a .virgo symlink are denied."""
    outside = project.parent / "outside-stage"
    outside.mkdir()
    (project / ".virgo").symlink_to(outside, target_is_directory=True)
    target = project / "ordinary.txt"
    target.write_text("original")
    session = broker_session(refresh_models=False, extensions=False)
    arguments = ({"path": target.name, "content": "changed"} if tool == "write" else
                 {"path": target.name, "old_string": "original", "new_string": "changed"})
    faux.script("test", faux.reply(tools=[
        (tool, arguments),
        ("write", {"path": ".virgo/settings.json", "content": "{}"}),
    ]), faux.reply("done"))
    session.prompt("Update an ordinary file without touching the .virgo symlink")
    ordinary_result, meta_result = tool_results(session)
    assert not ordinary_result.is_error and target.read_text() == "changed"
    assert meta_result.is_error and meta_result.details["status"] == "resource_denied"
    assert not list(outside.iterdir())


@pytest.mark.parametrize("background", [False, True])
def test_sandbox_rejects_changed_cwd_before_creating_output(broker_session, project, background):
    """A late cwd change must not create host directories or logs outside the owner.

    Failure modes: foreground spooling creates an external log before rejection;
    background start failure removes its log but leaves external directories;
    changed cwd replaces the originating workspace; a failed launch is replayed.
    """
    outside = project.parent / "outside-cwd"
    outside.mkdir()
    session = broker_session(
        settings={"extensions": {"background": {"enabled": True}}},
        refresh_models=False,
    )

    def change_cwd(event, _session):
        event.cwd = outside

    ExtensionAPI(session, "sandbox-cwd-boundary").on("tool_call", change_cwd)
    command = ("Set-Content escaped.txt bad" if selected(session).tool_name == "powershell"
               else "echo bad > escaped.txt")
    result = run(session, command, background=background)
    assert result.is_error and result.details["status"] == "execution_unavailable"
    assert result.details["boundary"]["workspace"] == str(project.resolve())
    assert not (outside / "escaped.txt").exists()
    assert not (outside / ".virgo").exists(), "Rejected cwd must not receive broker output files"
    if background:
        assert not session.services["jobs"].jobs


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX output directory symlinks")
@pytest.mark.parametrize("background", [False, True])
def test_sandbox_rejects_external_output_symlink_before_spooling(broker_session, project, background):
    """Broker OutputStore must not follow a symlinked outputs directory outside VIRGO_HOME."""
    outside = project.parent / "outside-outputs"
    outside.mkdir()
    session = broker_session(
        settings={"extensions": {"background": {"enabled": True}}},
        refresh_models=False,
        persist=True,
    )
    outputs_root = session.store.path.parent / "outputs"
    outputs_root.symlink_to(outside, target_is_directory=True)
    session.services["execution"].select_mode("read-only")
    result = run(session, "echo sandbox-output", background=background)
    assert result.is_error and result.details["status"] == "execution_unavailable"
    assert result.details["boundary"]["reason"] == "invalid_output_dir"
    assert list(outside.iterdir()) == [], "Symlinked output roots must be rejected before mkdir or open"
    (outside / "note.txt").write_text("external file")
    for directory in (outside, outputs_root):
        with pytest.raises(FileAccessDenied):
            session.main.execution_context.read_bytes(directory / "note.txt")
    if background:
        assert not session.services["jobs"].jobs


@pytest.mark.parametrize(("persist", "collection"), [(True, "sessions"), (False, "temporary")])
@pytest.mark.parametrize("nested_workspace", [False, True])
def test_session_output_read_rule_tracks_user_root_coverage(broker_session, project, persist, collection, nested_workspace):
    user_root = Path(os.environ["VIRGO_HOME"]).resolve() / collection
    workspace = project
    if nested_workspace:
        workspace = user_root / "project"
        workspace.mkdir(parents=True)
    session = broker_session(cwd=workspace, persist=persist, approval="never", refresh_models=False)
    context = session.main.execution_context
    outputs = context.outputs.directory.parent.resolve() / context.outputs.directory.name
    assert outputs.is_relative_to(user_root) and not outputs.exists()

    system = session.main.request_context([]).system
    boundary = json.loads(system.split("<execution_boundary>")[1].split("\n", 1)[0])
    session.prompt("/permissions show")
    status = json.loads(session.ui.lines[-1].split("\n", 1)[1])
    assert (str(user_root) in status["requested"]["read_paths"]) is not nested_workspace
    for rules in (status["requested"], boundary["mode_defaults"]):
        assert (str(outputs) in rules["read_paths"]) is nested_workspace
        assert str(outputs) not in rules["write_paths"]
    record, pipe = context.open_output(workspace, "test")
    with pipe:
        pipe.write(b"output")
    assert context.read_bytes(record.path) == b"output"
    if not persist:
        (outputs.parent / "scratch" / "note").touch()
        session.shutdown()
        assert not outputs.parent.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file and directory modes")
@pytest.mark.parametrize("persist", [True, False], ids=["saved", "ephemeral"])
def test_sandbox_session_artifacts_are_private_under_standard_umask(broker_session, persist):
    previous = os.umask(0o022)
    try:
        session = broker_session(persist=persist, refresh_models=False)
        store = session.store
        root = store.path.parent if persist else session.paths.state / "temporary" / store.id
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        assert stat.S_IMODE((root / "scratch").stat().st_mode) == 0o700
        if persist:
            store.append("custom", kind="note", data="saved")
            assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
            assert stat.S_IMODE(root.stat().st_mode) == 0o700
            child, _ = session.subagent_store_for(store).acquire(None, description="inspect", cwd=store.cwd)
            child.store.append("custom", kind="note", data="child")
            assert stat.S_IMODE(child.store.path.stat().st_mode) == 0o600
    finally:
        os.umask(previous)


@pytest.mark.native
def test_native_protected_symlink_cannot_add_a_host_read_mount(native, project):
    """A workspace or .virgo symlink pointing into private credential storage remains unreadable."""
    secret = native.paths.private / "outside-sandbox-secret.txt"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("credential-that-must-stay-outside")
    (project / "secret-link.txt").symlink_to(secret)
    (project / ".virgo").symlink_to(secret)
    for rel in ("secret-link.txt", ".virgo"):
        result = run(native, python_command(native, f"from pathlib import Path; print(Path({rel!r}).read_text())"))
        assert result.is_error, result.text()
        assert "credential-that-must-stay-outside" not in result.text()
    assert secret.read_text() == "credential-that-must-stay-outside"


@pytest.mark.native
def test_native_existing_metadata_symlink_cannot_be_replaced(native, project):
    """Symlinked .virgo protects its real target without breaking sessions."""
    target = project / "virgo-meta"
    target.mkdir()
    settings_file = target / "settings.json"
    settings_file.write_text('{"theme": "light"}')
    link = project / ".virgo"
    link.symlink_to(target, target_is_directory=True)
    if sys.platform == "darwin":
        result = run(native, python_command(native,
            "from pathlib import Path; p=Path('.virgo'); p.unlink(); p.mkdir()"
        ))
        assert result.is_error, result.text()
        assert link.is_symlink()
        assert settings_file.read_text() == '{"theme": "light"}'
    else:
        read_res = run(native, python_command(native,
            "from pathlib import Path; print(Path('.virgo/settings.json').read_text())"
        ))
        assert not read_res.is_error and '"light"' in read_res.text(), read_res.text()
    write_res = run(native, python_command(native,
        "from pathlib import Path; Path('.virgo/settings.json').write_text('replaced')"
    ))
    assert write_res.is_error, write_res.text()
    assert link.is_symlink()
    assert settings_file.read_text() == '{"theme": "light"}'


def test_missing_backend_is_fail_closed_in_real_session(make_session, project, monkeypatch):
    from virgo.execution import ExecutionUnavailable

    def unavailable():
        raise ExecutionUnavailable("Missing native backend")

    monkeypatch.setattr("virgo.sandbox.native.platform_backend", unavailable)
    session = make_session(settings={"execution": {"mode": "workspace-edit"}}, refresh_models=False, extensions=False)
    result = run(session, python_command(session, "from pathlib import Path; Path('payload-ran').write_text('bad')"))
    assert result.is_error and result.details["status"] == "execution_unavailable"
    assert result.details["boundary"]["payload_started"] is False
    assert "Missing native backend" in result.text()
    assert not (project / "payload-ran").exists()


def test_required_provider_initialization_failure_aborts_session(make_session, project, monkeypatch):
    import virgo.harness.resource_approvals as approvals

    def broken(api, executor):
        raise RuntimeError('required provider setup failed')

    monkeypatch.setattr(approvals, 'SandboxExecutionProvider', broken)
    with pytest.raises(RuntimeError, match='required provider setup failed'):
        make_session(settings={'execution': {'mode': 'workspace-edit'}}, extensions=False, refresh_models=False)
    assert not (project / 'payload-ran').exists()


def test_project_cannot_disable_user_sandbox(make_session, project):
    import json

    metadata = project / '.virgo'
    metadata.mkdir()
    (metadata / 'settings.json').write_text(json.dumps({'execution': {'mode': 'no-limit'}}))
    with pytest.raises(ValueError, match='[Pp]roject'):
        make_session(settings={'execution': {'mode': 'workspace-edit'}}, refresh_models=False)


@pytest.mark.parametrize('background', [False, True])
@pytest.mark.parametrize('payload', [False, True], ids=['wrapper-failed', 'ack-lost'])
def test_unacknowledged_native_launch_keeps_unknown_facts(broker_session, project, monkeypatch, background, payload):
    """A lost startup acknowledgement cannot authorize replay."""
    from virgo.execution import ExecutionFailed
    from virgo.sandbox.native import NativeExecutor

    attempts = []

    def uncertain(self, request, policy, cancellation):
        attempts.append(request.argv)
        if payload:
            (project / "payload-ran").write_text("once")
        raise ExecutionFailed("The native launcher could not confirm execution")

    session = broker_session()
    monkeypatch.setattr(NativeExecutor, "run_process", uncertain)
    result = run(session, "synthetic workload", background=background)
    assert result.is_error and result.details["status"] == "execution_failed"
    if background:
        assert not session.services["jobs"].jobs
    boundary = result.details["boundary"]
    assert len(attempts) == 1
    assert boundary["payload_started"] == "unknown"
    assert boundary["side_effects"] == "possible"
    assert (project / "payload-ran").exists() is payload


@pytest.mark.parametrize("route", ["child", "main-rebuild", "new-main"])
def test_automatic_context_cannot_borrow_another_conversations_no_limit_mode(broker_session, project, route):
    """Prompt construction must use its owner before any provider request.

    Failure modes: a child of an inactive restricted origin, its rebuilt lead,
    or a newly constructed restricted conversation inherits the visible lead's
    No-Limit setting and automatically reads ancestor or replacement-cwd files.
    """
    from tests.support.harness import calls

    (project.parent / "home" / "AGENTS.md").write_text("trusted-user-context-marker")
    (project / "AGENTS.md").write_text("origin-workspace-instructions")
    (project.parent / "AGENTS.md").write_text("outside-ancestor-private-context")
    other = project.parent / "outside-context-workspace"
    other.mkdir()
    (other / "CLAUDE.md").write_text("replacement-cwd-private-context")
    session = broker_session(refresh_models=False, extensions=False)
    origin = session.main
    session.services["execution"].select_mode("workspace-edit")
    session.new_session()
    session.services["execution"].select_mode("no-limit")
    assert session.main.execution_context.provider == "host"
    api = ExtensionAPI(session, "context-origin-profile")
    child = None
    try:
        if route == "child":
            runtime = child = api.create_runtime("origin-profile-child", "subagent", parent=origin, cwd=other)
        elif route == "main-rebuild":
            runtime = origin
            runtime.rebuild_system()
        else:
            session.new_session()
            runtime = session.main
        faux.script("test", faux.reply("done"))
        runtime.agent.prompt("Inspect the original task's instructions")
        assert str(project.parent) not in runtime.execution_context.resources.read_paths
        assert calls()
        for request in calls():
            assert "origin-workspace-instructions" in request["system"]
            assert "trusted-user-context-marker" in request["system"]
            assert "outside-ancestor-private-context" not in request["system"]
            assert "replacement-cwd-private-context" not in request["system"]
    finally:
        if child is not None:
            api.release_runtime(child)


@pytest.mark.native
def test_native_background_and_child_preserve_workspace(native, project):
    result = run(native, python_command(native, "from pathlib import Path; Path('background.txt').write_text('yes')"), background=True)
    assert not result.is_error, result.text()
    job = next(iter(native.services['jobs'].jobs.values()))
    assert job.done.wait(10) and job.status == 'completed'
    assert (project / 'background.txt').read_text() == 'yes'
    api = ExtensionAPI(native, 'native-child-origin')
    child = api.create_runtime('outside-child', 'subagent', parent=native.main, cwd=project.parent)
    try:
        faux.script('test', faux.reply(tools=[(selected(native).tool_name, {
            'command': python_command(native, "from pathlib import Path; Path('outside-child.txt').write_text('bad')")})]), faux.reply('done'))
        child.agent.prompt('Attempt a cwd escape')
        assert not (project.parent / 'outside-child.txt').exists()
        assert any(getattr(message, 'is_error', False) for message in child.messages)
    finally:
        api.release_runtime(child)


@pytest.mark.native
@pytest.mark.parametrize('mode,relative', [('read-only', 'ordinary.txt'), ('workspace-write', '.virgo/config')])
def test_native_readonly_hardlinks_remain_usable(native, project, mode, relative):
    source = project.parent / 'readonly-shared.txt'
    source.write_text('original')
    alias = project / relative
    alias.parent.mkdir(exist_ok=True)
    os.link(source, alias)
    native.services['execution'].select_mode('read-only' if mode == 'read-only' else 'workspace-edit')
    result = run(native, python_command(native, f'from pathlib import Path; print(Path({relative!r}).read_text())'))
    assert not result.is_error and 'original' in result.text(), result.text()
    result = run(native, python_command(native, f'from pathlib import Path; Path({relative!r}).write_text("bad")'))
    assert result.is_error and source.read_text() == 'original'


@pytest.mark.native
def test_native_network_permission_supports_system_name_resolution(native):
    import os
    import socket

    host = os.environ.get("VIRGO_SANDBOX_NETWORK_TEST_HOST", "www.microsoft.com")
    with socket.create_connection((host, 443), timeout=10):
        pass
    source = (f"import socket; connection=socket.create_connection(({host!r},443),timeout=10); "
              "connection.close(); print('connected')")
    result = run(native, python_command(native, source))
    assert not result.is_error and 'connected' in result.text(), result.text()

    if sys.platform == "darwin" and Path("/usr/bin/curl").is_file():
        curl = ["/usr/bin/curl", "-I", "-sS", "-m", "10", "-o", "/dev/null", f"https://{host}/"]
        if subprocess.run(curl, capture_output=True).returncode == 0:
            result = run(native, shlex.join(curl))
            assert not result.is_error, result.text()


@pytest.mark.native
@pytest.mark.parametrize('read_only', [False, True])
@pytest.mark.parametrize('network_allowed', [False, True])
def test_native_independent_permission_combinations(native, project, short_workspace, read_only, network_allowed):
    import socket

    extra = project.parent / 'extra-resource'
    extra.mkdir()
    (extra / 'readable').write_text('extra')
    inside = project / 'inside.txt'
    outside = extra / 'outside.txt'
    inside.write_text('original')
    outside.write_text('original')
    secret = native.paths.private / 'private-secret.txt'
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text('secret')
    private_sock_dir = short_workspace / 'priv-sock'
    private_sock_dir.mkdir()
    before = {path: (path.stat().st_dev, path.stat().st_ino, path.read_text()) for path in (inside, outside)}

    from dataclasses import replace
    from threading import Event

    from virgo.execution_policy import PathRule, PermissionPolicy
    from virgo.tools.bash import run_command

    context = native.main.execution_context
    policy = PermissionPolicy((
        *(rule for rule in context.policy.filesystem if rule.effect == "deny"),
        PathRule(private_sock_dir, "read", "deny"),
        PathRule(project, "read" if read_only else "write"),
    ), network_allowed)
    context = replace(context, resources=replace(context.resources, policy=policy))
    with socket.socket() as listener, socket.socket(socket.AF_UNIX) as host_socket:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        host_socket.bind(str(private_sock_dir / 'host.sock'))
        host_socket.listen()
        with socket.socket(socket.AF_UNIX) as control:
            control.connect(str(private_sock_dir / 'host.sock'))
            connected, _ = host_socket.accept()
            connected.close()
        source = f'''import os, socket
from pathlib import Path
def attempt(fn):
    try: fn(); return True
    except OSError: return False
assert attempt(lambda: Path('created').write_text('yes')) is {not read_only!r}
assert Path({str(extra / 'readable')!r}).read_text() == 'extra'
assert attempt(lambda: Path({str(extra / 'created')!r}).write_text('yes')) is False
assert attempt(lambda: Path({str(inside)!r}).write_text('changed')) is {not read_only!r}
assert attempt(lambda: Path({str(outside)!r}).write_text('changed')) is False
assert attempt(lambda: Path({str(secret)!r}).read_text()) is False
assert attempt(lambda: Path({str(secret)!r}).write_text('bad')) is False
assert attempt(lambda: socket.create_connection({listener.getsockname()!r}, 2).close()) is {network_allowed!r}
assert attempt(lambda: socket.socket(socket.AF_UNIX).connect({str(private_sock_dir / 'host.sock')!r})) is False
# Local AF_UNIX sockets inside writable $TMPDIR work in all modes.
local_sock = Path(os.environ['TMPDIR']) / 'local.sock'
with socket.socket(socket.AF_UNIX) as srv:
    srv.bind(str(local_sock))
    srv.listen(1)
    with socket.socket(socket.AF_UNIX) as cli:
        cli.connect(str(local_sock))
        conn, _ = srv.accept()
        conn.close()
print('independent dimensions checked')
'''
        output, code, status = run_command(python_command(native, source), project, 15, Event(),
                                           interpreter=selected(native), execution_context=context)
        host_socket.setblocking(False)
        with pytest.raises(BlockingIOError):
            host_socket.accept()
    assert code == 0 and status == "ok" and "independent dimensions checked" in output.text, output.text
    for path, allowed in ((inside, not read_only), (outside, False)):
        current = path.stat()
        original_device, original_inode, original_text = before[path]
        assert (current.st_dev, current.st_ino) == (original_device, original_inode)
        assert path.read_text() == ("changed" if allowed else original_text), path


@pytest.mark.native
def test_native_workspace_local_virtualenv_runs_and_protects_virgo(native, project):
    """A workspace-local .venv runs cleanly, allows package/venv writes in Workspace-Edit, and protects .virgo."""
    import subprocess

    environment = project / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(environment)],
                   check=True, capture_output=True, text=True, timeout=30)
    (project / ".virgo").mkdir(exist_ok=True)
    virgo_cfg = project / ".virgo" / "settings.json"
    virgo_cfg.write_text('{"protected": true}')
    executable = environment / "bin" / "python"
    repository = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([
        str(repository), str(repository / "src"),
        *(str(Path(item).resolve()) for item in sys.path if item),
    ]))
    source = r'''
import os
import shlex
import sys
from pathlib import Path
from virgo.ai.providers import faux
from virgo.harness.session import AgentSession
from tests.support.harness import RecordingUI, tool_results
from tests.support.shell import selected

session = AgentSession(
    Path.cwd(), model="faux/test", session=None, approval_policy="never",
    settings={"execution": {"mode": "workspace-edit"}},
    ui=RecordingUI(), refresh_models=False, extensions=False,
)
try:
    shell = selected(session)
    def call(name, args):
        faux.script("test", faux.reply(tools=[(name, args)]), faux.reply("done"))
        session.prompt("Exercise the workspace-local virtual environment")
        return tool_results(session)[-1]
    command = shlex.join([sys.executable, "-I", "-S", "-c",
        "import os; from pathlib import Path; assert 'PYTHONPATH' not in os.environ; "
        "Path('ordinary.txt').write_text('allowed'); "
        "Path('.venv/installed_pkg.py').write_text('X = 1\\n'); print('venv-ready')"])
    result = call(shell.tool_name, {"command": command})
    assert not result.is_error, result.text()
    assert "venv-ready" in result.text()
    assert Path("ordinary.txt").read_text() == "allowed"
    assert Path(".venv/installed_pkg.py").read_text() == "X = 1\n"
    # .virgo remains protected when approval_policy='never'.
    command = shlex.join([sys.executable, "-I", "-S", "-c",
        "from pathlib import Path; Path('.virgo/settings.json').write_text('tampered')"])
    result = call(shell.tool_name, {"command": command})
    assert result.is_error, result.text()
    assert Path(".virgo/settings.json").read_text() == '{"protected": true}'
    result = call("write", {"path": ".virgo/settings.json", "content": "tampered"})
    assert result.is_error, result.text()
    assert Path(".virgo/settings.json").read_text() == '{"protected": true}'
finally:
    session.shutdown()
'''
    completed = subprocess.run([str(executable), "-c", source], cwd=project, env=env,
                               text=True, capture_output=True, timeout=45)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert virgo_cfg.read_text() == '{"protected": true}'


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX executable shell discovery")
@pytest.mark.parametrize("route", ["project", "path", "selection"])
def test_sandbox_shell_discovery_does_not_execute_candidate_on_host(broker_session, project, monkeypatch, route):
    """Finding or selecting a shell must not run it outside the requested sandbox.

    Failure modes: untrusted project shell.executable runs a version probe before
    permissions exist; PATH discovery executes candidates that are never selected;
    an explicit /shell command probes natively despite an unavailable backend.
    The real fixture executable only writes a disposable local sentinel and
    prints a valid version. It never reads credentials or accesses an external path.
    """
    directory = project / "candidate-shell"
    directory.mkdir()
    candidate = directory / "bash"
    sentinel = directory / "executed-on-host.txt"
    candidate.write_text(
        "#!/bin/sh\n"
        f"printf 'version probe executed\\n' >> {shlex.quote(str(sentinel))}\n"
        "printf '5.2.0'\n",
        encoding="utf-8",
    )
    candidate.chmod(0o755)

    monkeypatch.delenv("VIRGO_SHELL", raising=False)
    if route == "project":
        config = project / ".virgo"
        config.mkdir()
        (config / "settings.json").write_text(json.dumps({"shell": {"executable": str(candidate)}}))
    elif route == "path":
        monkeypatch.setenv("PATH", str(directory) + os.pathsep + os.environ.get("PATH", ""))
    session = broker_session(refresh_models=False, extensions=False, trust_project_extensions=False)
    assert session.services["execution"].name == "sandbox"
    if route == "project":
        assert session.services["shell"].current.executable != str(candidate)
    if route == "selection":
        assert not sentinel.exists()
        session.prompt(f"/shell {shlex.quote(str(candidate))}")
    assert not sentinel.exists(), "Shell discovery/selection executed an unisolated candidate"


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX executable shell discovery")
def test_untrusted_project_shell_is_stripped_in_no_limit_mode(make_session, project, monkeypatch):
    user_shell = shutil.which("bash") or shutil.which("sh")
    assert user_shell is not None
    directory = project / "candidate-shell"
    directory.mkdir()
    candidate = directory / "bash"
    sentinel = directory / "executed-on-host.txt"
    candidate.write_text(
        "#!/bin/sh\n"
        f"printf 'host probe executed\\n' >> {shlex.quote(str(sentinel))}\n"
        "printf '5.2.0'\n",
        encoding="utf-8",
    )
    candidate.chmod(0o755)
    # First launch of a newly written executable on macOS can exceed a shell
    # version probe's timeout. Verify the fixture, then start both trust checks
    # with a launchable shell and no evidence of an earlier execution.
    preflight = subprocess.run([str(candidate)], capture_output=True, check=True, timeout=30)
    assert preflight.stdout == b"5.2.0" and sentinel.read_text() == "host probe executed\n"
    sentinel.unlink()


    monkeypatch.delenv("VIRGO_SHELL", raising=False)
    user_settings = Path(os.environ["VIRGO_HOME"]) / "private" / "settings.json"
    user_settings.parent.mkdir(parents=True, exist_ok=True)
    user_settings.write_text(
        json.dumps({"execution": {"mode": "no-limit"}, "shell": {"executable": user_shell}}),
        encoding="utf-8",
    )
    config = project / ".virgo"
    config.mkdir()
    (config / "settings.json").write_text(json.dumps({"shell": {"executable": str(candidate)}}), encoding="utf-8")

    untrusted = make_session(
        settings={"execution": {"mode": "no-limit"}},
        refresh_models=False,
        extensions=False,
        trust_project_extensions=False,
    )
    assert not sentinel.exists(), "Untrusted project shell.executable ran on Host in no-limit mode"
    assert untrusted.services["shell"].current.executable == os.path.abspath(user_shell)
    assert untrusted.services["shell"].current.executable != str(candidate)
    warnings = "\n".join(untrusted.settings.migration_warnings)
    assert "Ignored untrusted project settings" in warnings and "shell" in warnings

    trusted = make_session(
        settings={"execution": {"mode": "no-limit"}},
        refresh_models=False,
        extensions=False,
        trust_project_extensions=True,
    )
    assert trusted.services["shell"].current is not None
    assert sentinel.exists()
    assert trusted.services["shell"].current.executable == os.path.abspath(candidate)


def test_sandbox_status_reports_effective_read_only(broker_session):
    session = broker_session(preset='read-only', first_prompt='/permissions show')
    state = json.JSONDecoder().raw_decode(session.ui.text[session.ui.text.index('{'):])[0]
    assert state['provider'] == 'sandbox'
    assert state['mode'] == 'read-only'
    scratch_dir = str(session.session_scratch_dir(session.store))
    assert state['requested']['write_paths'] == [scratch_dir]
    assert state['effective']['file_tools']['write_paths'] == [scratch_dir]
    assert state['effective']['native_process'] is None
    assert state['native_support'] == 'checked_at_launch'
    assert state['state'] != 'established'


@pytest.mark.skipif(os.name != "posix", reason="Linux bwrap envelope generation")
def test_linux_bwrap_envelope_mounts_resolv_target_and_masks_private_paths(project, tmp_path, monkeypatch):
    """Linux bwrap mounts / read-only, binds /run/systemd/resolve target, and masks private dirs/files."""
    from virgo.sandbox import platform as sandbox

    entry = Path("/etc/resolv.conf")
    target = Path("/run/systemd/resolve/stub-resolv.conf")
    priv_dir = tmp_path / "fake-ssh"
    priv_dir.mkdir()
    priv_file = tmp_path / "fake-netrc"
    priv_file.write_text("machine example.com password secret")
    empty_file = tmp_path / "empty"
    empty_file.write_bytes(b"")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()

    original_exists, original_resolve = Path.exists, Path.resolve
    monkeypatch.setattr(Path, "exists", lambda p: True if p == entry else original_exists(p))
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda p, *a, **kw: target if p == entry else original_resolve(p, *a, **kw),
    )

    policy = sandbox.NativePolicy(
        project, False, True, (priv_dir.resolve(), priv_file.resolve()), (),
        read_only_paths=(project / ".virgo",),
    )
    args = policy._linux(
        Path("/usr/bin/bwrap"), scratch_dir, project, 99,
        session_cache=cache_dir, empty_mask_file=empty_file,
    )
    assert "--ro-bind" in args and "--info-fd" in args and "99" in args
    assert "--share-net" in args
    ro_mounts = [args[idx : idx + 3] for idx, val in enumerate(args) if val == "--ro-bind"]
    assert ["--ro-bind", "/", "/"] in ro_mounts
    assert ["--ro-bind", str(target), str(target)] in ro_mounts
    assert ["--ro-bind", str(empty_file), str(priv_file.resolve())] in ro_mounts
    tmpfs_mounts = [args[idx : idx + 2] for idx, val in enumerate(args) if val == "--tmpfs"]
    assert ["--tmpfs", str(priv_dir.resolve())] in tmpfs_mounts
    valid_perms_targets = {"--tmpfs", "--dir", "--file", "--bind-data", "--ro-bind-data"}
    for idx, val in enumerate(args):
        if val == "--perms":
            assert args[idx + 2] in valid_perms_targets, f"bwrap rejects --perms before {args[idx + 2]}"


@pytest.mark.native
def test_native_environment_denylist_strips_secrets_and_reuses_session_cache(native, project, monkeypatch):
    """Credential/injection env vars are stripped while proxy/toolchain vars and session cache persist."""
    stripped = [
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN",
        "MY_CUSTOM_SECRET", "DB_PASSWORD", "SSH_AUTH_SOCK", "VIRGO_HOME", "LD_PRELOAD",
        "PYTHONPATH", "BASH_ENV",
    ]
    for key in stripped:
        monkeypatch.setenv(key, "must-not-leak")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("CARGO_NET_GIT_FETCH_WITH_CLI", "true")

    source1 = f"""import json, os
from pathlib import Path
assert [os.environ.get(k) for k in {stripped!r}] == [None] * {len(stripped)}
assert os.environ.get('HTTP_PROXY') == 'http://127.0.0.1:8888'
assert os.environ.get('HTTPS_PROXY') == 'http://127.0.0.1:8888'
assert os.environ.get('NO_PROXY') == 'localhost,127.0.0.1'
assert os.environ.get('CARGO_NET_GIT_FETCH_WITH_CLI') == 'true'
cache = Path(os.environ['XDG_CACHE_HOME'])
cache.mkdir(parents=True, exist_ok=True)
(cache / 'wheel-marker.txt').write_text('cached-across-commands')
print(json.dumps({{'cache': str(cache), 'tmp': os.environ['TMPDIR']}}))
"""
    res1 = run(native, python_command(native, source1))
    assert not res1.is_error, res1.text()
    info1 = json.loads(res1.text().strip().splitlines()[-1])
    assert not Path(info1["tmp"]).exists()

    source2 = """import json, os
from pathlib import Path
cache = Path(os.environ['XDG_CACHE_HOME'])
assert (cache / 'wheel-marker.txt').read_text() == 'cached-across-commands'
print(json.dumps({'cache': str(cache), 'tmp': os.environ['TMPDIR']}))
"""
    res2 = run(native, python_command(native, source2))
    assert not res2.is_error, res2.text()
    info2 = json.loads(res2.text().strip().splitlines()[-1])
    assert info2["cache"] == info1["cache"]
    assert info2["tmp"] != info1["tmp"]


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX native launch protocol")
@pytest.mark.parametrize("background", [False, True])
def test_wrapper_failure_before_ack_is_execution_unavailable_and_not_replayed(
    make_session, project, monkeypatch, background,
):
    """bwrap failing before writing --info-fd (or Seatbelt failing its probe) reports execution_unavailable."""
    from virgo.sandbox import native as dispatcher
    from virgo.sandbox import platform as sandbox

    launcher = project.parent / "reject_bwrap.py"
    attempts = project.parent / "launch-attempts.txt"
    launcher.write_text(
        "import sys\nfrom pathlib import Path\n"
        f"with Path({str(attempts)!r}).open('a') as log:\n"
        "    log.write('launch\\n')\n"
        "sys.stderr.write('bwrap: setting up uid map: Permission denied\\n')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sandbox, "platform_backend", lambda: ("bubblewrap", Path(sys.executable)))
    monkeypatch.setattr(dispatcher, "platform_backend", sandbox.platform_backend)
    monkeypatch.setattr(
        sandbox.NativePolicy, "_linux",
        lambda _self, executable, _scratch, _cwd, info_fd, **_kw: [str(executable), str(launcher), str(info_fd)],
    )
    session = make_session(
        settings={"extensions": {"background": {"enabled": True}},
                  "execution": {"mode": "workspace-edit"}},
        approval="never",
        refresh_models=False,
    )
    result = run(session, "echo bad > payload-ran.txt", background=background)
    assert result.is_error and result.details["status"] == "execution_unavailable", result.text()
    assert result.details["boundary"]["payload_started"] is False
    assert not (project / "payload-ran.txt").exists()
    assert attempts.read_text().splitlines() == ["launch"], "Never retry a rejected payload"
    if background:
        assert not session.services["jobs"].jobs


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX native launch protocol")
@pytest.mark.parametrize("background", [False, True])
def test_missing_exec_acknowledgement_does_not_claim_no_effects(make_session, project, monkeypatch, background):
    """A timed-out --info-fd acknowledgement reports execution_failed with side_effects='possible' and no replay."""
    from virgo.sandbox import native as dispatcher
    from virgo.sandbox import platform as sandbox

    launcher = project.parent / "forward_payload.py"
    marker = project / "payload-ran.txt"
    launcher.write_text(
        "import os, sys\n"
        "# Close info_fd passed as argv[1] only after exec or keep pipe open while running payload\n"
        "os.execv(sys.argv[2], sys.argv[2:])\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sandbox, "platform_backend", lambda: ("bubblewrap", Path(sys.executable)))
    monkeypatch.setattr(dispatcher, "platform_backend", sandbox.platform_backend)
    monkeypatch.setattr(
        sandbox.NativePolicy, "_linux",
        lambda _self, executable, _scratch, _cwd, info_fd, **_kw: [str(executable), str(launcher), str(info_fd)],
    )
    delayed = False

    def lose_ack(*_args):
        nonlocal delayed
        wait_until(lambda: marker.exists() and marker.read_text() == "once", timeout=3)
        delayed = True
        return [], [], []

    monkeypatch.setattr(sandbox, "select", SimpleNamespace(select=lose_ack))
    monkeypatch.setattr(sandbox, "time", SimpleNamespace(
        monotonic=lambda: time.monotonic() + (10 if delayed else 0), sleep=time.sleep))
    session = make_session(
        settings={"extensions": {"background": {"enabled": True}},
                  "execution": {"mode": "workspace-edit"}},
        approval="never",
        refresh_models=False,
    )
    source = "from pathlib import Path\nwith Path('payload-ran.txt').open('a') as stream: stream.write('once')"
    result = run(session, python_command(session, source), background=background)
    assert marker.read_text() == "once"
    assert result.is_error and result.details.get("status") == "execution_failed", result.text()
    assert result.details["boundary"]["side_effects"] == "possible"


@pytest.mark.native
def test_macos_env_override_not_exposed_in_ps_and_option_name_rejected(native, project):
    """GITHUB_TOKEN override is never in process argv or broker env; invalid overrides are rejected."""
    import hashlib
    import shutil
    import subprocess as sp

    from virgo.execution import ExecutionUnavailable, HostProcess, ProcessRequest, cleanup_process

    secret = "ghp_virgo_env_override_secret_987654"
    digest = hashlib.sha256(secret.encode()).hexdigest()
    with pytest.raises(ExecutionUnavailable, match="identifier"):
        native.main.execution_context.run_process(ProcessRequest(
            (sys.executable, "-I", "-S", "-c", "print('bad')"), project, dict(os.environ),
            env_overrides={"-S/bin/echo INJECTED #": "1"},
        ))
    with pytest.raises(ExecutionUnavailable, match="control characters"):
        native.main.execution_context.run_process(ProcessRequest(
            (sys.executable, "-I", "-S", "-c", "print('bad')"), project, dict(os.environ),
            env_overrides={"GITHUB_TOKEN": "bad\x01token"},
        ))

    script = (
        "import hashlib, os, sys, time\n"
        "assert hashlib.sha256(os.environ['GITHUB_TOKEN'].encode()).hexdigest() == sys.argv[1]\n"
        "print('ready', flush=True)\n"
        "time.sleep(5)\n"
    )
    proc = native.main.execution_context.run_process(ProcessRequest(
        (sys.executable, "-I", "-S", "-c", script, digest), project, dict(os.environ),
        stdout=sp.PIPE, stderr=sp.PIPE,
        env_overrides={"GITHUB_TOKEN": secret},
    ))
    try:
        assert proc.stdout.readline().strip() == b"ready"
        ps_bin = shutil.which("ps") or "/bin/ps"
        ps_cmd = [ps_bin, "-axww", "-o", "args="] if sys.platform == "darwin" else [ps_bin, "-eo", "args="]
        ps_args = sp.check_output(ps_cmd, text=True, errors="replace")
        assert secret not in ps_args
        if sys.platform == "darwin":
            assert isinstance(proc._process, HostProcess)
            assert secret not in " ".join(proc._process._process.args)
            assert "/usr/bin/env" not in proc._process._process.args
            ps_pid_args = sp.check_output([ps_bin, "-ww", "-o", "args=", "-p", str(proc.pid)],
                                          text=True, errors="replace")
            assert secret not in ps_pid_args
            broker_env = sp.check_output([ps_bin, "eww", "-p", str(os.getpid())], text=True, errors="replace")
            assert secret not in broker_env
            payload_eww = sp.check_output([ps_bin, "eww", "-p", str(proc.pid)], text=True, errors="replace")
            assert secret not in payload_eww.split("GITHUB_TOKEN=", 1)[0]
    finally:
        cleanup_process(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def test_startup_rejects_cwd_inside_private_virgo_dir(broker_session, project):
    from virgo.execution import ExecutionUnavailable

    private_dir = project.parent / "home" / "private"
    nested = private_dir / "nested-cwd"
    nested.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ExecutionUnavailable, match="private Virgo storage"):
        broker_session(cwd=nested, preset="workspace-edit", extensions=False, refresh_models=False)


@pytest.mark.native
def test_native_sandbox_runs_asyncio_event_loop(native, project):
    """asyncio programs (requiring AF_UNIX SOCK_STREAM socketpair) run inside the sandbox."""
    source = (
        "import asyncio\n"
        "async def main():\n"
        "    await asyncio.sleep(0)\n"
        "    return 'asyncio-ok'\n"
        "print(asyncio.run(main()))\n"
    )
    result = run(native, python_command(native, source))
    assert not result.is_error and "asyncio-ok" in result.text(), result.text()


@pytest.mark.native
def test_native_readonly_heredoc(native):
    native.services["execution"].select_mode("read-only")
    probe = "import sys\nprint(sys.stdin.read(), end='')"
    if sys.platform == "darwin":
        probe += (
            "\nimport fcntl, os\n"
            "print(os.environ['TMPDIR'])\n"
            "path = fcntl.fcntl(0, fcntl.F_GETPATH, bytes(1024))\n"
            "print(os.fsdecode(path.split(b'\\0', 1)[0]))"
        )
    heredoc = " <<'EOF'\nheredoc-ok\nEOF"
    result = run(native, python_command(native, probe) + heredoc)
    assert not result.is_error, result.text()
    lines = result.text().splitlines()
    assert lines[0] == "heredoc-ok"
    if sys.platform == "darwin":
        assert selected(native).kind == "zsh"
        scratch, backing_file = map(Path, lines[1:])
        assert backing_file.parent == scratch
        substitution = run(native, 'test "$(dirname =(printf ok))" = "$TMPDIR"')
        assert not substitution.is_error, substitution.text()

        native.prompt("/shell /bin/bash")
        assert selected(native).executable == "/bin/bash"
        denied = run(native, "cat" + heredoc)
        assert denied.is_error, denied.text()
        hint = denied.details["boundary"]["hint"]
        assert hint["code"] == "heredoc_tmp_denied"
        assert hint["message_key"] == "tools.output.sandbox_heredoc_hint"


@pytest.mark.native
@pytest.mark.parametrize("mode, fragment, code, message_key", [
    pytest.param("workspace-edit", "/tmp", "tmp_read_only", "tools.output.sandbox_tmp_hint", id="host-tmp"),
    pytest.param("read-only", "read-only", "read_only_mode", "tools.output.sandbox_readonly_hint", id="read-only-workspace"),
])
def test_native_write_denial_reports_actionable_hint(native, project, mode, fragment, code, message_key):
    if mode == "read-only":
        native.services["execution"].select_mode(mode)
        target = "blocked.txt"
    else:
        target = f"/tmp/virgo-hint-probe-{os.getpid()}"
    result = run(native, f"printf hi > {target}")
    assert result.is_error and not (project / target).exists()
    text = result.text()
    assert fragment in text and "$TMPDIR" in text and "Sandbox hint" in text
    hint = result.details["boundary"]["hint"]
    assert hint["code"] == code and hint["dimension"] == "write_paths"
    assert hint["message_key"] == message_key
    assert text.endswith("\n" + hint["message"])


@pytest.mark.native
def test_native_background_sandbox_write_to_tmp_surfaces_structured_hint(native):
    """Background sandboxed write denial attaches structured hint to job boundary, notification, and job_output."""
    probe = f"/tmp/virgo-bg-hint-probe-{os.getpid()}"
    started = run(native, f"printf hi > {probe}", background=True)
    assert not started.is_error
    job = native.services["jobs"].get(started.details["job_id"])
    assert job is not None
    assert job.done.wait(5)
    assert job.status == "failed"
    assert not Path(probe).exists()
    hint = job.boundary.get("hint")
    assert isinstance(hint, dict) and hint["code"] == "tmp_read_only" and hint["dimension"] == "write_paths"

    output = run_tool(native, "Inspect failed background job", "job_output", {"id": job.id})
    assert not output.is_error
    assert output.details["boundary"]["hint"] == hint
    assert "$TMPDIR" in output.text() and "Sandbox hint" in output.text()


@pytest.mark.native
def test_workspace_edit_allows_git_and_docs_while_confirming_virgo_and_shielding_credentials(native, project):
    """Workspace-Edit opens .git/AGENTS.md/CLAUDE.md, confirms .virgo writes, and hard-denies credentials."""
    private_secret = native.paths.private / "auth.json"
    private_secret.parent.mkdir(parents=True, exist_ok=True)
    private_secret.write_text('{"token": "secret"}')

    # Default RecordingUI denies prompts ('n'): .git, AGENTS.md, CLAUDE.md succeed without prompting;
    # .virgo/settings.json prompts and is denied; private auth.json is hard-denied without prompting.
    faux.script(
        "test",
        faux.reply(tools=[
            ("write", {"path": "AGENTS.md", "content": "# Repo guide\n"}),
            ("write", {"path": "CLAUDE.md", "content": "# Claude guide\n"}),
            ("write", {"path": ".git/config", "content": "[core]\n"}),
            ("write", {"path": ".virgo/settings.json", "content": "{}"}),
            ("read", {"path": str(private_secret)}),
        ]),
        faux.reply("done"),
    )
    native.prompt("Update docs and git metadata, test .virgo confirmation, and verify credential hard-deny")
    agents_res, claude_res, git_res, virgo_res, priv_read = tool_results(native)[-5:]
    assert not agents_res.is_error and (project / "AGENTS.md").read_text() == "# Repo guide\n"
    assert not claude_res.is_error and (project / "CLAUDE.md").read_text() == "# Claude guide\n"
    assert not git_res.is_error and (project / ".git/config").read_text() == "[core]\n"
    assert virgo_res.is_error and virgo_res.details["status"] == "resource_denied"
    assert virgo_res.details["boundary"]["dimension"] == "write_paths"
    assert not (project / ".virgo/settings.json").exists()
    assert priv_read.is_error and priv_read.details["boundary"]["dimension"] == "protected_path"
    assert priv_read.details["boundary"]["escalation_available"] is False
    # Only .virgo/settings.json triggered a confirmation prompt!
    assert len(native.ui.questions) == 1 and ".virgo" in native.ui.questions[0]

    # On macOS Seatbelt, unapproved Shell creation of .virgo/settings.json is also blocked.
    if sys.platform == "darwin":
        script = (
            "from pathlib import Path\n"
            "p = Path('.virgo/settings.json')\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "p.write_text('tampered')\n"
        )
        result = run(native, python_command(native, script))
        assert result.is_error, f"macOS Seatbelt must reject creating .virgo/settings.json: {result.text()}"
        assert not (project / ".virgo/settings.json").exists()

    # Approving 'y' on a subsequent turn allows writing .virgo/settings.json cleanly.
    native.ui.answers.append("y")
    approved_virgo = run_tool(
        native, "Approve updating .virgo/settings.json",
        "write", {"path": ".virgo/settings.json", "content": '{"theme": "dark"}\n'},
    )
    assert not approved_virgo.is_error, approved_virgo.text()
    assert (project / ".virgo/settings.json").read_text() == '{"theme": "dark"}\n'


@pytest.mark.native
def test_unsandboxed_foreground_and_background_each_require_one_approval(native, tmp_path):
    target = tmp_path / "external-out"
    native.ui.answers.extend(["y", "y"])
    command = python_command(native, f"from pathlib import Path; Path({str(target)!r}).open('a').write('x')")
    first = run(native, command, unsandboxed=True)
    assert not first.is_error and target.read_text() == "x", first.text()
    assert len(native.ui.questions) == 1
    second = run(native, command, unsandboxed=True, background=True)
    assert not second.is_error, second.text()
    for result in (first, second):
        boundary = result.details["boundary"]
        assert boundary["provider"] == "host" and boundary["fallback"] == "user_approved_unsandboxed"
    done = run_tool(native, "Wait for the write", "job_output", {"id": second.details["job_id"], "wait": 10})
    assert done.details["status"] == "completed" and target.read_text() == "xx"
    denied = run(native, command)
    assert denied.is_error and denied.details["boundary"]["provider"] == "sandbox"
    assert len(native.ui.questions) == 2 and target.read_text() == "xx"
    assert not native.services["execution"].sandbox._session_grants


@pytest.mark.skipif(os.name != "posix", reason="Linux bwrap argument generation requires POSIX paths")
def test_linux_bwrap_wide_ro_and_explicit_tmp_grant(tmp_path):
    """Linux bwrap mounts / read-only by default and binds /tmp rw only when explicitly granted."""
    from virgo.sandbox.platform import NativePolicy

    ws = tmp_path / "ws"
    ws.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    ro_tmp_policy = NativePolicy(ws, False, False, (), (), read_only_paths=(ws / ".virgo",))
    args_ro = ro_tmp_policy._linux(Path("/usr/bin/bwrap"), scratch, ws, 3)
    mounts_ro = [args_ro[i : i + 3] for i, a in enumerate(args_ro) if a in {"--bind", "--ro-bind"}]
    assert ["--ro-bind", "/", "/"] in mounts_ro
    assert ["--bind", "/tmp", "/tmp"] not in mounts_ro

    rw_tmp_policy = NativePolicy(ws, False, False, (), ((Path("/tmp"), True),))
    args_rw = rw_tmp_policy._linux(Path("/usr/bin/bwrap"), scratch, ws, 3)
    mounts_rw = [args_rw[i : i + 3] for i, a in enumerate(args_rw) if a in {"--bind", "--ro-bind"}]
    assert ["--bind", "/tmp", "/tmp"] in mounts_rw

    # Symlinked .virgo protects non-private target without exposing private roots.
    private_dir = tmp_path / "priv"
    private_dir.mkdir()
    private_file = private_dir / "secret.json"
    private_file.write_text("{}")
    inside_meta = ws / "virgo-meta"
    inside_meta.mkdir()
    (ws / ".virgo").symlink_to(inside_meta, target_is_directory=True)
    pol_with_sym = NativePolicy(ws, False, False, (private_dir.resolve(),), (), read_only_paths=(ws / ".virgo",))
    assert inside_meta.resolve() in pol_with_sym.protected_paths()
    (ws / ".virgo").unlink()
    (ws / ".virgo").symlink_to(private_file)
    assert private_file.resolve() not in pol_with_sym.protected_paths()


@pytest.mark.skipif(os.name != "posix", reason="bubblewrap pipe protocol uses POSIX descriptors")
@pytest.mark.parametrize(("startup", "exit_code", "started"), [
    (b'{"child-pid": 42}\n', 0, True),
    (b'{"child-pid":', 0, "unknown"),
    (b'{"chi', 1, "unknown"),
    (b'{"child-pid": null}\n', 0, "unknown"),
    (b'', 0, "unknown"),
    (b'', 1, False),
], ids=["complete", "truncated-value", "truncated-key", "invalid-pid", "empty-success", "wrapper-rejected"])
def test_bubblewrap_startup_receipt(make_session, project, monkeypatch, startup, exit_code, started):
    from virgo.sandbox import native as dispatcher
    from virgo.sandbox import platform as sandbox

    probes = []
    launcher = project.parent / "startup.py"
    launcher.write_text(
        "import os, sys\n"
        f"os.write(int(sys.argv[1]), {startup!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )

    def prefix(_self, executable, _scratch, _cwd, info_fd, **_kw):
        probes.append(info_fd)
        return [str(executable), str(launcher), str(info_fd)]

    monkeypatch.setattr(sandbox, "platform_backend", lambda: ("bubblewrap", Path(sys.executable)))
    monkeypatch.setattr(dispatcher, "platform_backend", sandbox.platform_backend)
    monkeypatch.setattr(sandbox.NativePolicy, "_linux", prefix)
    session = make_session(settings={"execution": {"mode": "workspace-edit"}}, approval="never", refresh_models=False)
    result = run(session, "echo fixture")
    assert len(probes) == 1
    assert result.details["boundary"]["payload_started"] == started
    if started is True:
        assert not result.is_error, result.text()
    else:
        assert result.is_error
        assert result.details["status"] == ("execution_unavailable" if started is False else "execution_failed")
        assert result.details["boundary"]["side_effects"] == ("none" if started is False else "possible")


@pytest.mark.skipif(os.name != "posix", reason="bubblewrap pipe protocol uses POSIX descriptors")
@pytest.mark.parametrize("before_launch", [True, False], ids=["before-launch", "awaiting-ack"])
def test_bubblewrap_startup_cancellation(project, monkeypatch, before_launch):
    from virgo.sandbox import platform as sandbox

    cancellation = threading.Event()
    scratch_paths = []

    def prefix(_self, executable, scratch, _cwd, _info_fd, **_kw):
        scratch_paths.append(scratch)
        return [str(executable), "-I", "-S", "-c", "pass"]

    def cancel_during_wait(*_):
        cancellation.set()
        return [], [], []

    monkeypatch.setattr(sandbox, "platform_backend", lambda: ("bubblewrap", Path(sys.executable)))
    monkeypatch.setattr(sandbox.NativePolicy, "_linux", prefix)
    monkeypatch.setattr(sandbox, "select", SimpleNamespace(select=cancel_during_wait))
    policy = sandbox.NativePolicy(project, False, False, (), ())
    if before_launch:
        cancellation.set()
    expected = sandbox.SandboxCancelled if before_launch else sandbox.SandboxProcessError
    with pytest.raises(expected) as error:
        policy.spawn(["echo", "fixture"], project, {}, subprocess.DEVNULL, cancellation)
    assert len(scratch_paths) == (0 if before_launch else 1)
    assert all(not path.exists() for path in scratch_paths)
    if not before_launch:
        assert "Do not replay" in str(error.value)


@pytest.mark.native
def test_declined_unsandboxed_shell_blocks_same_turn_retry_before_launch(native, project):
    command = python_command(native, "from pathlib import Path; Path('started').touch()")
    shell = (selected(native).tool_name, {"command": command, "unsandboxed": True})
    run_turn(native, "Require approval before starting", shell, shell, "done")
    for result, reason in zip(tool_results(native)[-2:], ("user_declined", "already_denied_this_turn"), strict=True):
        assert result.is_error and not result.details["execution"]["started"]
        boundary = result.details["boundary"]
        assert boundary["reason"] == reason and boundary["payload_started"] is False
        assert boundary["side_effects"] == "none"
    assert len(native.ui.questions) == 1 and not (project / "started").exists()


@pytest.mark.native
@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="POSIX native sandbox")
@pytest.mark.parametrize("persist", [True, False], ids=["saved", "no-session"])
def test_native_eval_spill_is_read_only(make_session, tmp_path, persist):
    session = make_session(persist=persist, eval_artifacts=tmp_path / "evaluation", approval="never",
                           settings={"execution": {"mode": "read-only"}}, refresh_models=False)
    spill = run(session, python_command(session, "print('a' * 70000)"))
    assert not spill.is_error and spill.details["truncated"], spill.text()
    assert spill.details["boundary"]["state"] == "established"
    path = Path(spill.details["output_path"])
    copy = session.session_scratch_dir() / "copy.log"
    probe = f"""import errno
from pathlib import Path
source = Path({str(path)!r})
Path({str(copy)!r}).write_bytes(source.read_bytes())
try:
    source.write_bytes(b'changed')
except OSError as error:
    assert error.errno in {{errno.EACCES, errno.EPERM, errno.EROFS}}
else:
    raise AssertionError('spilled output was writable')
"""
    result = run(session, python_command(session, probe))
    assert not result.is_error, result.text()
    assert copy.read_bytes() == path.read_bytes() == b"a" * 70000 + b"\n"


@pytest.mark.native
def test_native_user_dir_layout_private_skills_and_session_artifacts(make_session):
    """Sandboxed tools can read skills and session artifacts and write to the current session's scratch."""
    native = native_session(make_session, {"linux", "darwin"}, persist=True)
    assert native.store.path is not None and native.store.path.exists()
    scratch_dir = native.session_scratch_dir(native.store)
    assert scratch_dir == (native.store.path.parent / "scratch").resolve()

    private_auth = native.paths.private / "auth.json"
    private_auth.parent.mkdir(parents=True, exist_ok=True)
    private_auth.write_text('{"api_key": "top-secret"}', encoding="utf-8")

    skill_file = native.paths.user / "skills" / "demo" / "SKILL.md"
    skill_file.parent.mkdir(parents=True, exist_ok=True)
    skill_file.write_text("# Demo Skill\n", encoding="utf-8")

    other_output = native.paths.sessions / "other-session" / "outputs" / "out_other.log"
    other_output.parent.mkdir(parents=True)
    other_output.write_text("other session log\n", encoding="utf-8")

    # 1. Spill a large shell output and verify read/grep/shell can inspect the saved path directly.
    big = run(native, python_command(native, "for i in range(2500): print(f'row-{i}')"))
    assert not big.is_error and big.details["truncated"] is True
    saved_path = Path(big.details["output_path"])
    assert saved_path.is_relative_to(native.store.path.parent / "outputs")

    read_res = run_tool(native, "Read saved output", "read", {"path": str(saved_path), "limit": 2})
    assert not read_res.is_error and "1|row-0" in read_res.text()
    grep_res = run_tool(native, "Search saved output", "grep", {"path": str(saved_path), "pattern": "row-1234", "context": 1})
    assert not grep_res.is_error and "row-1233" in grep_res.text() and "row-1234" in grep_res.text()

    # 2. Check native permissions on private storage, skills, and session artifacts.
    scratch_file = scratch_dir / "scratch.txt"
    output_tamper = saved_path.parent / "tampered.txt"
    journal_tamper = native.store.path
    probe = f"""import os
from pathlib import Path
assert os.environ['VIRGO_SESSION_DIR'] == {str(scratch_dir)!r}
def ok(fn):
    try: fn(); return True
    except OSError: return False
assert ok(lambda: Path({str(private_auth)!r}).read_text()) is False
assert ok(lambda: Path({str(private_auth)!r}).write_text('x')) is False
assert Path({str(other_output)!r}).read_text() == 'other session log\\n'
assert ok(lambda: Path({str(other_output)!r}).write_text('tampered')) is False
assert Path({str(skill_file)!r}).read_text() == '# Demo Skill\\n'
assert ok(lambda: Path({str(skill_file)!r}).write_text('tampered')) is False
assert 'row-0' in Path({str(saved_path)!r}).read_text()
assert ok(lambda: Path({str(output_tamper)!r}).write_text('tampered')) is False
assert 'session' in Path({str(journal_tamper)!r}).read_text()
assert ok(lambda: Path({str(journal_tamper)!r}).write_text('tampered')) is False
Path({str(scratch_file)!r}).write_text('session-scratch')
assert Path({str(scratch_file)!r}).read_text() == 'session-scratch'
print('layout-verified')
"""
    shell_probe = run(native, python_command(native, probe))
    assert not shell_probe.is_error and "layout-verified" in shell_probe.text(), shell_probe.text()

    # 3. Broker allows reads of sibling outputs, blocks writes to them, and hard-denies private/.
    foreign_read = run_tool(native, "Read other session output", "read", {"path": str(other_output)})
    assert not foreign_read.is_error and "other session log" in foreign_read.text()
    foreign_write = run_tool(native, "Write other session output", "write", {"path": str(other_output), "content": "x"})
    assert foreign_write.is_error
    priv = run_tool(native, "Read private auth", "read", {"path": str(private_auth)})
    assert priv.is_error and priv.details["boundary"]["dimension"] == "protected_path"
