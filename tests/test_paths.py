"""Tests for Layer-0 path layout, file locks, startup language, and packaging dependencies."""

from __future__ import annotations

import json
import os
import threading
import tomllib
from pathlib import Path

import pytest

from virgo import paths as paths_mod
from virgo.paths import Paths, startup_language


def test_sessions_slug_avoids_collisions_and_long_path_overflow(tmp_path):
    dashed = tmp_path / "foo-bar"
    nested = tmp_path / "foo" / "bar"
    dashed.mkdir(parents=True)
    nested.mkdir(parents=True)

    slug_dashed = Paths(dashed, home=tmp_path).sessions
    slug_nested = Paths(nested, home=tmp_path).sessions
    assert slug_dashed != slug_nested
    assert slug_dashed.parent == tmp_path / "sessions"
    assert slug_nested.parent == tmp_path / "sessions"

    # A deeply nested workspace exceeding 255 bytes must stay well below the filename limit.
    deep = tmp_path
    for idx in range(16):
        deep = deep / f"segment_{idx:02d}_aaaaaaaaaaaa"
    deep_sessions = Paths(deep, home=tmp_path).sessions
    assert len(str(deep)) > 255
    assert len(deep_sessions.name.encode("utf-8")) <= 80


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
        assert not t2.join(0.05) and order == ["real_in"]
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


@pytest.mark.parametrize("bad_value", [123, ["en"], {"code": "en"}, True])
def test_startup_language_rejects_non_string_value(tmp_path, bad_value):
    user_dir = tmp_path / "user-home"
    user_dir.mkdir()
    (user_dir / "settings.json").write_text(json.dumps({"language": bad_value}), encoding="utf-8")

    with pytest.raises(ValueError, match="language"):
        startup_language(Paths(tmp_path, home=user_dir))


def test_direct_production_dependencies_are_declared_in_pyproject():
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    names = {dep.split(";")[0].split("[")[0].split(">")[0].split("<")[0].split("=")[0].strip().lower() for dep in deps}
    for required in ("anyio", "httpx2", "pathspec"):
        assert required in names, f"{required} must be declared in [project].dependencies"
