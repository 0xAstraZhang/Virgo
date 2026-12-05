"""Tests for Layer-0 path layout, file locks, startup language, and packaging dependencies."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest

from virgo import paths as paths_mod
from virgo.ai.types import UserMessage
from virgo.harness.store import SessionStore
from virgo.paths import Paths, startup_language


def test_sessions_slug_avoids_collisions_and_long_path_overflow(tmp_path, make_session):
    dashed = tmp_path / "foo-bar"
    nested = tmp_path / "foo" / "bar"
    dashed.mkdir(parents=True)
    nested.mkdir(parents=True)

    slug_dashed = Paths(dashed, home=tmp_path).sessions
    slug_nested = Paths(nested, home=tmp_path).sessions
    assert slug_dashed != slug_nested
    assert slug_dashed.parent == tmp_path / "sessions"
    assert slug_nested.parent == tmp_path / "sessions"

    store = make_session(cwd=dashed, persist=True).store
    store.append_message(UserMessage("first workspace"))
    assert make_session(cwd=nested, session="continue").store.id != store.id

    # A deeply nested workspace exceeding 255 bytes must stay well below the filename limit.
    deep = tmp_path
    for idx in range(16):
        deep = deep / f"segment_{idx:02d}_aaaaaaaaaaaa"
    deep.mkdir(parents=True)
    deep_sessions = Paths(deep, home=tmp_path).sessions
    assert len(str(deep)) > 255
    assert len(deep_sessions.name.encode("utf-8")) <= 80
    saved = SessionStore.new(deep_sessions, deep)
    saved.append_message(UserMessage("deep workspace"))
    assert SessionStore.load(saved.path).id == saved.id


def test_workspace_case_spelling_preserves_session_identity(tmp_path, make_session):
    workspace = tmp_path / "MixedCase"
    workspace.mkdir()
    alias = tmp_path / "mixedcase"
    if not alias.exists():
        alias.mkdir()
    original = make_session(cwd=workspace, persist=True).store
    original.append_message(UserMessage("case alias"))
    resumed = make_session(cwd=alias, session="continue").store
    assert (resumed.id == original.id) == alias.samefile(workspace)


def test_locked_file_refuses_truncating_open(tmp_path):
    path = tmp_path / "journal"
    path.write_bytes(b"original")
    with pytest.raises(ValueError):
        with paths_mod.locked_file(path, "wb"):
            pass
    assert path.read_bytes() == b"original"


def test_sidecar_reentry_through_another_spelling(tmp_path):
    lock = tmp_path / "State.lock"
    lock.touch()
    alias = tmp_path / "state.lock"
    if not alias.exists():
        os.link(lock, alias)
    code = (
        "from pathlib import Path\n"
        "import sys\n"
        "from virgo.paths import sidecar_lock\n"
        "with sidecar_lock(Path(sys.argv[1])), sidecar_lock(Path(sys.argv[2])):\n"
        "    pass\n"
    )
    subprocess.run([sys.executable, "-c", code, str(lock), str(alias)], check=True, timeout=5)


def test_file_lock_canonicalizes_relative_and_symlink_paths(tmp_path):
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    target = real_dir / "state.json"
    target.write_text("{}")

    link_dir = tmp_path / "alias"
    try:
        os.symlink(real_dir, link_dir)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this host")
    alias_target = link_dir / "state.json"

    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def holder():
        with paths_mod.file_lock(target):
            order.append("real_in")
            entered.set()
            assert release.wait(5)
            order.append("real_out")

    t1 = threading.Thread(target=holder)
    t1.start()
    try:
        assert entered.wait(5)

        def waiter():
            with paths_mod.file_lock(alias_target):
                order.append("alias_in")

        t2 = threading.Thread(target=waiter)
        t2.start()
        t2.join(0.05)
        assert t2.is_alive() and order == ["real_in"]
    finally:
        release.set()
    t1.join(5)
    t2.join(5)
    assert order == ["real_in", "real_out", "alias_in"]
    assert not paths_mod._locks


def test_locked_file_serializes_shared_reads_and_exclusive_writes(tmp_path):
    target = tmp_path / "journal.jsonl"
    target.write_bytes(b"line1\n")

    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def writer():
        with paths_mod.locked_file(target, "a+b") as handle:
            order.append("write_in")
            entered.set()
            assert release.wait(5)
            handle.write(b"line2\n")
            order.append("write_out")

    t1 = threading.Thread(target=writer)
    t1.start()
    t2 = None
    try:
        assert entered.wait(5)

        read_bytes: list[bytes] = []

        def reader():
            with paths_mod.locked_file(target, "rb") as handle:
                order.append("read_in")
                read_bytes.append(handle.read())

        t2 = threading.Thread(target=reader)
        t2.start()
    finally:
        release.set()
    t1.join(5)
    if t2 is not None:
        t2.join(5)
    assert order == ["write_in", "write_out", "read_in"]
    assert read_bytes == [b"line1\nline2\n"]


def test_sidecar_lock_allows_same_thread_reentry_and_blocks_other_threads(tmp_path):
    lock_file = tmp_path / "state.lock"
    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def holder():
        with paths_mod.sidecar_lock(lock_file):
            order.append("outer_in")
            with paths_mod.sidecar_lock(lock_file):
                order.append("inner_in")
                entered.set()
                assert release.wait(5)
                order.append("inner_out")
            order.append("outer_out")

    t1 = threading.Thread(target=holder)
    t1.start()
    try:
        assert entered.wait(5)

        def waiter():
            with paths_mod.sidecar_lock(lock_file):
                order.append("waiter_in")

        t2 = threading.Thread(target=waiter)
        t2.start()
        t2.join(0.05)
        assert t2.is_alive() and order == ["outer_in", "inner_in"]
    finally:
        release.set()
    t1.join(5)
    t2.join(5)
    assert order == ["outer_in", "inner_in", "inner_out", "outer_out", "waiter_in"]


def test_sidecar_lock_serializes_cross_process_atomic_replace(tmp_path):
    target = tmp_path / "counter.json"
    lock_file = target.with_suffix(".lock")
    target.write_text(json.dumps({"count": 0}), encoding="utf-8")

    worker_code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from virgo.paths import atomic_text_writer, sidecar_lock\n"
        "target, lock_file, rounds = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])\n"
        "for _ in range(rounds):\n"
        "    with sidecar_lock(lock_file):\n"
        "        data = json.loads(target.read_text(encoding='utf-8'))\n"
        "        data['count'] += 1\n"
        "        with atomic_text_writer(target, prefix='.counter-') as handle:\n"
        "            json.dump(data, handle)\n"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", worker_code, str(target), str(lock_file), "20"])
        for _ in range(2)
    ]
    for proc in procs:
        assert proc.wait(timeout=15) == 0
    assert json.loads(target.read_text(encoding="utf-8")) == {"count": 40}


def test_locked_file_serializes_cross_process_append_and_read(tmp_path):
    target = tmp_path / "journal.jsonl"
    target.write_bytes(b"first\n")

    writer_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from virgo.paths import locked_file\n"
        "target = Path(sys.argv[1])\n"
        "with locked_file(target, 'a+b') as handle:\n"
        "    sys.stdout.write('locked\\n')\n"
        "    sys.stdout.flush()\n"
        "    sys.stdin.readline()\n"
        "    handle.write(b'second\\n')\n"
    )
    reader_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from virgo.paths import locked_file\n"
        "target = Path(sys.argv[1])\n"
        "with locked_file(target, 'rb') as handle:\n"
        "    sys.stdout.buffer.write(handle.read())\n"
    )
    writer = subprocess.Popen(
        [sys.executable, "-c", writer_code, str(target)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert writer.stdout is not None and writer.stdin is not None
        assert writer.stdout.readline().strip() == "locked"
        reader = subprocess.Popen(
            [sys.executable, "-c", reader_code, str(target)],
            stdout=subprocess.PIPE,
        )
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                reader.wait(timeout=0.1)
            writer.stdin.write("go\n")
            writer.stdin.flush()
            out, _ = reader.communicate(timeout=10)
            assert reader.returncode == 0
            assert out == b"first\nsecond\n"
        finally:
            if reader.poll() is None:
                reader.kill()
                reader.wait(timeout=5)
        assert writer.wait(timeout=10) == 0
    finally:
        if writer.poll() is None:
            writer.kill()
            writer.wait(timeout=5)


@pytest.mark.parametrize("bad_value", [123, ["en"], {"code": "en"}, True])
def test_startup_language_rejects_non_string_value(tmp_path, bad_value):
    user_dir = tmp_path / "user-home"
    (user_dir / "private").mkdir(parents=True)
    (user_dir / "private" / "settings.json").write_text(json.dumps({"language": bad_value}), encoding="utf-8")

    with pytest.raises(ValueError, match="language"):
        startup_language(Paths(tmp_path, home=user_dir))


def test_atomic_writer_releases_fd_if_stream_setup_fails(tmp_path, monkeypatch):
    opened = []

    def fail(fd, *args, **kwargs):
        opened.append(fd)
        raise OSError("stream setup failed")

    monkeypatch.setattr(os, "fdopen", fail)
    with pytest.raises(OSError, match="stream setup failed"):
        with paths_mod.atomic_text_writer(tmp_path / "settings.json", prefix=".tmp-"):
            pytest.fail("writer should not have opened")
    assert not list(tmp_path.glob(".tmp-*"))
    assert not (tmp_path / "settings.json").exists()
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_direct_production_dependencies_are_declared_in_pyproject():
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    names = {dep.split(";")[0].split("[")[0].split(">")[0].split("<")[0].split("=")[0].strip().lower() for dep in deps}
    for required in ("anyio", "httpx2"):
        assert required in names, f"{required} must be declared in [project].dependencies"
