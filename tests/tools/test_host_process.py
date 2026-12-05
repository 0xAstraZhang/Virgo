"""Host command ownership through the public execution context."""
import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from virgo.execution import ExecutionFailed, HostContext, HostProcess, ProcessRequest, cleanup_process
from virgo.sandbox.native import NativeProcess


def test_host_cleanup_after_group_leader_exit_preserves_other_job(tmp_path):
    host = HostContext(tmp_path)
    waiting = ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
               "print('ready', flush=True); time.sleep(30)")
    other = host.run_process(ProcessRequest((sys.executable, "-c", waiting), tmp_path, dict(os.environ)))
    code = ("import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4)'], stdout=sys.stdout); "
            "sys.exit(17)")
    try:
        assert other.stdout.readline().strip() == b"ready"
        command = host.run_process(ProcessRequest((sys.executable, "-c", code), tmp_path, dict(os.environ)))
        try:
            assert command.wait(timeout=5) == 17
            cleanup_process(command)
            cleanup_process(command)
            with ThreadPoolExecutor(max_workers=1) as reader:
                # EOF acknowledges that the same-group child has released stdout.
                assert reader.submit(command.stdout.read).result(timeout=1) == b""
            assert command.poll() == 17
            assert other.poll() is None
            # A cancellation request can race the owner that finalizes the same job.
            with ThreadPoolExecutor(max_workers=2) as pool:
                cancel = pool.submit(other.kill_tree)
                finalize = pool.submit(other.cleanup_tree)
                cancel.result(timeout=5)
                finalize.result(timeout=5)
            assert other.poll() is not None
        finally:
            cleanup_process(command)
            command.stdout.close()
    finally:
        cleanup_process(other)
        other.stdout.close()


def test_host_command_observes_committed_file_without_native_backend(tmp_path, monkeypatch):
    from virgo.execution import ExecutionUnavailable
    from virgo.sandbox import native as sandbox_native
    from virgo.sandbox import platform as sandbox_platform

    def unavailable():
        raise ExecutionUnavailable("no native sandbox backend")

    monkeypatch.setattr(sandbox_platform, "platform_backend", unavailable)
    monkeypatch.setattr(sandbox_native, "platform_backend", unavailable)

    host = HostContext(tmp_path)
    source = tmp_path / "message.txt"
    with host.open_mutation(source, create=True) as (stream, _, commit):
        stream.write(b"from the editor")
        commit()
    command = "from pathlib import Path; print(Path('message.txt').read_text())"
    process = host.run_process(ProcessRequest((sys.executable, "-c", command), tmp_path, dict(os.environ)))
    try:
        assert process.wait(timeout=5) == 0
        assert process.stdout.read().strip() == b"from the editor"
    finally:
        cleanup_process(process)
        process.stdout.close()


def test_native_policy_rejects_empty_argv_and_host_overrides_case_colliding_env(tmp_path):
    from virgo.execution import ExecutionUnavailable, environment_overrides
    from virgo.execution_types import _merge_environment
    from virgo.sandbox.platform import NativePolicy

    policy = NativePolicy(tmp_path, True, False, (), ())
    with pytest.raises(ExecutionUnavailable, match="nonempty command argv"):
        policy.spawn([], tmp_path, {}, subprocess.DEVNULL)

    host = HostContext(tmp_path)
    with pytest.raises(ExecutionUnavailable, match="nonempty command argv"):
        host.run_process(ProcessRequest((), tmp_path, {}))

    with pytest.raises(ExecutionUnavailable, match="identifier"):
        environment_overrides({"-S/bin/echo hi #": "1"})
    with pytest.raises(ExecutionUnavailable, match="control characters"):
        environment_overrides({"GOOD_KEY": "bad\x01value"})

    merged = _merge_environment(
        {"foo": "old_lower", "FOO": "old_upper", "KEEP": "1"},
        {"foo": "override"},
        case_insensitive=True,
    )
    assert merged == {"KEEP": "1", "foo": "override"}

    code = "import os; print(os.environ.get('CUSTOM_OVERRIDE', os.environ.get('custom_override', '')))"
    env = {**os.environ, "CUSTOM_OVERRIDE": "base"}
    process = host.run_process(ProcessRequest(
        (sys.executable, "-c", code), tmp_path, env, env_overrides={"custom_override": "override"},
    ))
    try:
        assert process.wait(timeout=10) == 0
        expected = b"override" if os.name == "nt" else b"base"
        assert process.stdout.read().strip() == expected
    finally:
        cleanup_process(process)
        process.stdout.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cleanup")
def test_host_process_drains_after_transient_killpg_permission_error(tmp_path, monkeypatch):
    host = HostContext(tmp_path)
    handle = host.run_process(ProcessRequest((sys.executable, "-c", "import sys; sys.exit(17)"), tmp_path, dict(os.environ)))
    try:
        orig_killpg = os.killpg
        sigkill_denied = False
        probe_denied = False

        def flaky_killpg(pid, sig):
            nonlocal sigkill_denied, probe_denied
            if pid == handle.pid:
                if sig == signal.SIGKILL and not sigkill_denied:
                    sigkill_denied = True
                    raise PermissionError("transient Darwin exit EPERM")
                if sig == 0 and not probe_denied:
                    probe_denied = True
                    raise PermissionError("transient Darwin probe EPERM")
            return orig_killpg(pid, sig)

        monkeypatch.setattr(os, "killpg", flaky_killpg, raising=False)
        assert handle.wait(timeout=5) == 17
        assert handle.poll() == 17
        assert handle.tree_drained is True
        assert sigkill_denied and probe_denied
    finally:
        monkeypatch.undo()
        cleanup_process(handle)
        if handle.stdout is not None:
            handle.stdout.close()


def test_native_process_releases_real_scratch_when_cleanup_fails_after_drain(tmp_path):
    from pathlib import Path

    from virgo.sandbox.platform import _CommandScratch

    from tests.support.execution import file_policy

    scratch = _CommandScratch(base_dir=tmp_path)
    scratch_dir = Path(scratch.name)
    assert scratch_dir.is_dir()

    popen = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    host_proc = HostProcess(popen)
    assert host_proc.wait(timeout=5) == 0
    assert host_proc.tree_drained is True

    class DrainedErrorHandle:
        pid = host_proc.pid
        stdin = stdout = stderr = None
        _virgo_sandbox_tmp = scratch
        _virgo_sandbox = {}

        @property
        def tree_drained(self):
            return host_proc.tree_drained

        @property
        def returncode(self):
            return host_proc.returncode

        def cleanup_tree(self):
            raise RuntimeError("diagnostic error after drain")

    handle = NativeProcess(DrainedErrorHandle(), file_policy(tmp_path))
    try:
        with pytest.raises(ExecutionFailed, match="diagnostic error after drain"):
            handle.cleanup_tree()
        assert not scratch_dir.exists()
        handle.cleanup_tree()
    finally:
        scratch.cleanup()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cleanup")
def test_native_process_wraps_real_popen_and_preserves_scratch_until_group_drained(tmp_path, monkeypatch):
    from pathlib import Path

    from virgo import process as process_mod
    from virgo.sandbox.platform import _CommandScratch

    from tests.support.execution import file_policy

    context = file_policy(tmp_path)

    # 1. Wrapping a raw Popen with HostProcess tracks drain state and cleans real scratch on exit.
    scratch_ok = _CommandScratch(base_dir=tmp_path)
    scratch_ok_dir = Path(scratch_ok.name)
    popen_ok = subprocess.Popen(
        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    popen_ok._virgo_sandbox_tmp = scratch_ok
    popen_ok._virgo_sandbox = {}
    native_ok = NativeProcess(popen_ok, context)
    try:
        assert native_ok.stdout.readline().strip() == b"ready"
        assert native_ok.poll() is None
        assert scratch_ok_dir.is_dir()
        native_ok.stdin.close()
        assert native_ok.wait(timeout=5) == 0
        native_ok.cleanup_tree()
        assert not scratch_ok_dir.exists()
    finally:
        if popen_ok.poll() is None:
            popen_ok.kill()
            popen_ok.wait(timeout=5)
        for stream in (native_ok.stdin, native_ok.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        scratch_ok.cleanup()

    # 2. If group drain cannot be confirmed (persistent killpg EPERM), scratch is preserved on disk.
    scratch_stuck = _CommandScratch(base_dir=tmp_path)
    scratch_stuck_dir = Path(scratch_stuck.name)
    popen_stuck = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.exit(1)"],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    popen_stuck._virgo_sandbox_tmp = scratch_stuck
    popen_stuck._virgo_sandbox = {}
    native_stuck = NativeProcess(popen_stuck, context)
    try:
        assert popen_stuck.stdout.read() == b""
        orig_killpg = os.killpg
        clock = [0.0]

        def stuck_killpg(pid, sig):
            if pid == popen_stuck.pid:
                raise PermissionError("busy")
            return orig_killpg(pid, sig)

        def advance(_seconds):
            clock[0] += 0.25

        monkeypatch.setattr(os, "killpg", stuck_killpg, raising=False)
        monkeypatch.setattr(process_mod, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=advance))
        with pytest.raises(ExecutionFailed, match="busy"):
            native_stuck.cleanup_tree()
        assert scratch_stuck_dir.is_dir()
    finally:
        monkeypatch.undo()
        if popen_stuck.poll() is None:
            popen_stuck.kill()
        popen_stuck.wait(timeout=5)
        popen_stuck.stdout.close()
        scratch_stuck.cleanup()
