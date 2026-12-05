"""Session discovery, stable workspace ordering, and empty-record cleanup."""

from __future__ import annotations

import builtins
import json
import multiprocessing
import os
from datetime import datetime
from pathlib import Path

import pytest

from virgo.ai.types import UserMessage
from virgo.harness import store as store_module
from virgo.harness.settings import Paths
from virgo.harness.store import SessionSaveError, SessionStore, _session_info

from tests.support.harness import TORN_MESSAGE, write_legacy_session, write_session_records


def test_global_catalog_sorts_updates_and_keeps_workspace_creation_order(tmp_path):
    root = tmp_path / "sessions"
    older, newer = root / "older", root / "newer"
    paths = [older / "20250101-000000_first" / "session.jsonl", newer / "20250101-000000_second" / "session.jsonl", older / "20250101-000000_third" / "session.jsonl"]
    write_legacy_session(paths[0], tmp_path / "older", "2025-01-01T12:00:00", "first\n  task")
    write_legacy_session(paths[1], tmp_path / "newer", "2025-02-01T12:00:00", "second task")
    write_legacy_session(paths[2], tmp_path / "older", "2025-03-01T12:00:00", "third task")
    for path, updated in zip(paths, [300, 200, 100], strict=True):
        os.utime(path, (updated, updated))

    items = SessionStore.list_all(root)
    assert [row["path"] for row in items] == paths
    assert items[0]["title"] == "first task"
    assert items[0]["cwd"] == tmp_path / "older"
    assert items[0]["messages"] == 1
    assert items[0]["workspace_created_at"] == items[2]["workspace_created_at"]
    assert items[0]["workspace_created_at"] < items[1]["workspace_created_at"]
    assert [row["path"] for row in SessionStore.list(older)] == [paths[0], paths[2]]
    assert not list(root.glob("*/.workspace.json")), "Catalog reads must not migrate files."

    # Updating a session reorders sessions without moving its workspace.
    os.utime(paths[2], (400, 400))
    updated_items = SessionStore.list_all(root)
    assert [row["path"] for row in updated_items] == [paths[2], paths[0], paths[1]]
    assert updated_items[0]["workspace_created_at"] == items[0]["workspace_created_at"]

    # Rewriting a file in place can preserve both its size and its modification time.
    paths[2].write_bytes(paths[2].read_bytes().replace(b"third task", b"newer task"))
    os.utime(paths[2], (400, 400))
    assert SessionStore.list_all(root)[0]["title"] == "newer task"


def test_new_store_registers_workspace_before_first_message_and_keeps_marker(tmp_path):
    directory = tmp_path / "sessions" / "project"
    store = SessionStore.new(directory, tmp_path / "project")
    metadata = json.loads((directory / ".workspace.json").read_text())
    assert metadata["cwd"] == str(tmp_path / "project")
    assert not store.path.exists()
    row = store.describe()
    assert row["id"] == store.id and row["path"] == store.path
    assert row["messages"] == 0 and row["title"] == "(empty)"
    assert row["workspace_created_at"] == metadata["created_at"]

    store.append("model_change", model="faux/new")
    assert store.discard_if_empty()
    os.utime(directory, (42, 42))
    next_store = SessionStore.new(directory, store.cwd)
    next_store.append_message(UserMessage("next task"))
    assert next_store.describe()["workspace_created_at"] == metadata["created_at"]
    assert json.loads((directory / ".workspace.json").read_text()) == metadata


def test_first_write_migrates_legacy_workspace_using_oldest_creation(tmp_path):
    directory = tmp_path / "sessions"
    old_path = directory / "20250101-000000_saved" / "session.jsonl"
    write_legacy_session(old_path, tmp_path, "2020-01-02T03:04:05")
    expected = datetime.fromisoformat("2020-01-02T03:04:05").timestamp()
    resumed = SessionStore.load(old_path)
    resumed.append_message(UserMessage("continued"))
    assert resumed.describe()["workspace_created_at"] == expected
    assert json.loads((directory / ".workspace.json").read_text())["created_at"] == expected
    original = old_path.read_text().splitlines()[0]
    assert json.loads(original)["timestamp"] == "2020-01-02T03:04:05"


@pytest.mark.parametrize("contents", ["{broken", "[]\n", '{}\n', '{"type":"session"}\nnull\n', '{"type":"session"}\n{"type":"message","message":null}\n'])
def test_corrupt_session_does_not_hide_other_workspaces(tmp_path, contents):
    root = tmp_path / "sessions"
    good_path = root / "good" / "20250101-000000_saved" / "session.jsonl"
    write_legacy_session(good_path, tmp_path, "2020-01-01T00:00:00")
    bad = root / "bad"
    (bad / "20250101-000000_corrupt").mkdir(parents=True)
    (bad / "20250101-000000_corrupt" / "session.jsonl").write_text(contents)
    assert [row["path"] for row in SessionStore.list_all(root)] == [good_path]


def test_empty_catalog_is_read_only(tmp_path):
    missing = tmp_path / "missing"
    assert SessionStore.list_all(missing) == []
    assert SessionStore.list(missing) == []
    assert not missing.exists()


def test_continue_with_non_directory_sessions_path(make_session, project):
    directory = Paths(project).sessions
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.touch()
    store = make_session(session="continue").store
    assert store.path.parent.parent == directory and not store.entries


def test_continue_skips_disappearing_candidate(make_session, project, monkeypatch):
    directory = Paths(project).sessions
    saved = directory / "20250101-000000_saved" / "session.jsonl"
    write_legacy_session(saved, project, "2025-01-01")
    removed = directory / "20250101-000000_removed" / "session.jsonl"
    removed.parent.mkdir()
    removed.touch()
    from virgo.harness import session as session_module

    discover = session_module.session_journals

    def discard_after_listing(path):
        entries = list(discover(path))
        removed.unlink()
        return entries

    monkeypatch.setattr(session_module, "session_journals", discard_after_listing)
    assert make_session(session="continue").store.path == saved


def test_registration_failure_keeps_in_memory_catalog_available(tmp_path, monkeypatch):
    original = Path.open

    def reject_marker(path, *args, **kwargs):
        if path.name == ".workspace.json":
            raise PermissionError("read-only workspace metadata")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", reject_marker)
    store = SessionStore.new(tmp_path / "sessions", tmp_path)
    store.append_message(UserMessage("saved without metadata"))
    assert SessionStore.list(store.path.parent.parent)[0]["title"] == "saved without metadata"


@pytest.mark.parametrize("kind,data", [
    ("message", {"message": {"role": "user", "content": "hello"}}),
    ("compaction", {"summary": "earlier conversation"}),
    ("custom", {"kind": "goal", "data": {"condition": "finish"}}),
    ("custom", {"kind": "extension", "data": {}}),
    ("future_type", {}),
])
def test_cleanup_preserves_conversations_and_extension_state(tmp_path, kind, data):
    store = SessionStore.new(tmp_path / "sessions", tmp_path)
    store.append(kind, **data)
    assert not store.discard_if_empty()
    assert store.path.exists()


def test_cleanup_removes_header_only_and_model_only_records(tmp_path):
    for suffix, entries in [
        ("header", []),
        ("model", [{"type": "model_change", "id": "change", "model": "faux/test", "parent_id": None}]),
        ("leaf", [{"type": "leaf", "id": "move", "parent_id": None, "target": None}]),
    ]:
        path = tmp_path / f"20250101-000000_{suffix}" / "session.jsonl"
        write_session_records(path, tmp_path, *entries)
        (path.parent / "scratch").mkdir()
        store = SessionStore.load(path)
        assert store.discard_if_empty()
        assert not path.parent.exists()
        assert not store.discard_if_empty()
    assert not SessionStore.new(None, tmp_path).discard_if_empty()

    # An unsaved session with only an empty scratch/ dir is removed; files or symlinks preserve it.
    unwritten = SessionStore.new(tmp_path / "sessions", tmp_path)
    (unwritten.path.parent / "scratch").mkdir(parents=True)
    assert unwritten.discard_if_empty()
    assert not unwritten.path.parent.exists()

    with_file = SessionStore.new(tmp_path / "sessions", tmp_path)
    saved_note = with_file.path.parent / "scratch" / "note.txt"
    saved_note.parent.mkdir(parents=True)
    saved_note.write_text("keep", encoding="utf-8")
    assert not with_file.discard_if_empty()
    assert saved_note.read_text(encoding="utf-8") == "keep"

    with_symlink = SessionStore.new(tmp_path / "sessions", tmp_path)
    external_dir = tmp_path / "external-empty"
    external_dir.mkdir()
    with_symlink.path.parent.mkdir(parents=True)
    (with_symlink.path.parent / "scratch").symlink_to(external_dir, target_is_directory=True)
    assert not with_symlink.discard_if_empty()
    assert external_dir.exists()


def test_cleanup_rechecks_file_for_another_instances_messages(tmp_path):
    original = SessionStore.new(tmp_path / "sessions", tmp_path)
    original.append("model_change", model="faux/test")
    other = SessionStore.load(original.path)
    other.append_message(UserMessage("keep this new message"))
    assert not original.discard_if_empty()
    assert SessionStore.load(original.path).build_context()[0][0].text() == "keep this new message"


def _receive(pipe):
    assert pipe.poll(15), "timed out waiting for journal worker"
    return pipe.recv()


def _append_while_cleaning(path, pipe, order):
    with pipe, pytest.MonkeyPatch.context() as patch:
        store = SessionStore.load(path)
        if order in {"already-open", "at-unlink"}:
            original_open = builtins.open

            def open_journal(target, mode="r", *args, **kwargs):
                if order == "at-unlink" and mode == "a+b" and target != path:
                    # The cleaner can now finish while the writer waits to enter
                    # its transaction. With no guard, the writer sends its receipt.
                    pipe.send(("guard", None))
                handle = original_open(target, mode, *args, **kwargs)
                if order == "already-open" and target == path and mode == "a+b":
                    pipe.send("journal open")
                    assert _receive(pipe) == "write"
                return handle

            patch.setattr(builtins, "open", open_journal)
        pipe.send("ready")
        assert _receive(pipe) == "append"
        try:
            entry = store.append_message(UserMessage("confirmed by writer"))
        except SessionSaveError as error:
            pipe.send(("failed", str(error)))
        else:
            pipe.send(("saved", entry))


@pytest.mark.parametrize("order", ["append-first", "already-open", "cleanup-first", "at-unlink"])
def test_cleanup_and_append_share_a_commit_boundary(tmp_path, monkeypatch, order):
    store = SessionStore.new(tmp_path / "sessions", tmp_path)
    store.append("model_change", model="faux/test")
    path = store.path
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_append_while_cleaning, args=(path, child, order))
    process.start()
    child.close()
    try:
        assert _receive(parent) == "ready"
        if order == "cleanup-first":
            assert store.discard_if_empty()
            parent.send("append")
            status, detail = _receive(parent)
            assert status == "failed" and str(path) in detail and not path.exists()
        elif order == "at-unlink":
            # Stop exactly after the clean read, at the deletion boundary.
            unlink = Path.unlink
            writer = []

            def unlink_while_appending(target, *args, **kwargs):
                assert target == path
                parent.send("append")
                writer.append(_receive(parent))
                return unlink(target, *args, **kwargs)

            monkeypatch.setattr(Path, "unlink", unlink_while_appending)
            assert store.discard_if_empty()
            (status, detail), = writer
            if status == "guard":
                status, detail = _receive(parent)
            if status == "saved":
                assert SessionStore.load(path).build_context()[1] == [detail]
            else:
                assert status == "failed" and str(path) in detail and not path.exists()
        else:
            if order == "already-open":
                parent.send("append")
                assert _receive(parent) == "journal open"
            register = store_module._register_workspace
            saved = []

            def register_during_cleanup(directory, cwd):
                # Workspace registration precedes removal. Have a second process
                # commit here and verify its receipt against an independent reader.
                parent.send("write" if order == "already-open" else "append")
                status, entry = _receive(parent)
                assert status == "saved"
                assert SessionStore.load(path).build_context()[1] == [entry]
                saved.append(entry)
                register(directory, cwd)

            monkeypatch.setattr(store_module, "_register_workspace", register_during_cleanup)
            assert not store.discard_if_empty()
            assert len(saved) == 1
            assert SessionStore.resume(path)[0].build_context()[1] == saved
        process.join(15)
        assert process.exitcode == 0
    finally:
        parent.close()
        if process.is_alive():
            process.terminate()
            process.join(5)


def test_cleanup_preserves_legacy_workspace_creation_when_oldest_record_is_empty(tmp_path):
    directory = tmp_path / "sessions"
    empty = directory / "20250101-000000_empty" / "session.jsonl"
    created = "2020-01-01T00:00:00"
    write_session_records(empty, tmp_path, timestamp=created)
    write_legacy_session(directory / "20250101-000000_later" / "session.jsonl", tmp_path, "2025-01-01T00:00:00")
    expected = datetime.fromisoformat(created).timestamp()
    assert SessionStore.list(directory)[0]["workspace_created_at"] == expected
    assert not (directory / ".workspace.json").exists()

    assert SessionStore.load(empty).discard_if_empty()

    assert SessionStore.list(directory)[0]["workspace_created_at"] == expected
    assert json.loads((directory / ".workspace.json").read_text())["created_at"] == expected


def test_describe_in_memory_session_tracks_title_and_messages(tmp_path):
    store = SessionStore.new(None, tmp_path)
    created = store.describe()["mtime"]
    store.append_message(UserMessage("two\nlines"))
    row = store.describe()
    assert row["path"] is None
    assert row["title"] == "two lines" and row["messages"] == 1
    assert row["mtime"] >= created


@pytest.mark.parametrize("fragment", [
    pytest.param(TORN_MESSAGE, id="83-bytes"),
    pytest.param(b'{"type":"mess', id="short"),
    pytest.param(b'{"text":"\xe4\xb8', id="split-utf8"),
])
def test_catalog_reads_torn_tail_without_mutation(tmp_path, fragment):
    path = tmp_path / "sessions" / "workspace" / "20250101-000000_saved" / "session.jsonl"
    write_legacy_session(path, tmp_path, "2025-01-01", "earlier task")
    original = path.read_bytes() + b"\r\n" + fragment
    path.write_bytes(original)
    mtime = path.stat().st_mtime_ns
    for _ in range(2):
        for row in (SessionStore.list(path.parent.parent)[0], SessionStore.list_all(path.parent.parent.parent)[0], _session_info(path)):
            assert (row["id"], row["title"], row["messages"]) == ("saved", "earlier task", 1)
        saved = SessionStore.load(path)
        assert saved.leaf == "user" and saved.build_context()[0][0].text() == "earlier task"
        assert path.read_bytes() == original and path.stat().st_mtime_ns == mtime

    # Empty-prefix cleanup also inspects from disk. The tail may contain user work.
    header = original.split(b"\n", 1)[0] + b"\n"
    path.write_bytes(header + fragment)
    mtime = path.stat().st_mtime_ns
    assert not SessionStore.load(path).discard_if_empty()
    assert path.read_bytes() == header + fragment and path.stat().st_mtime_ns == mtime


@pytest.mark.parametrize(("has_header", "suffix", "number", "reason"), [
    pytest.param(False, b"", 1, "header", id="empty"),
    pytest.param(False, b" \t\r\n\n", 1, "header", id="blank-only"),
    pytest.param(False, b'\n{"type":"sess', 2, "header", id="truncated-header"),
    pytest.param(False, b'{"type":"custom","id":"other"}\n', 1, "header", id="wrong-header"),
    pytest.param(False, b'{"type":"session","cwd":"."}', 1, "id", id="missing-header-id"),
    pytest.param(False, b'{"type":"session","id":"s"}', 1, "cwd", id="missing-cwd"),
    pytest.param(True, b'{"type":"message","id":"bad","message":{"role":"assistant","usage":null}}', 4, "usage", id="bad-usage"),
    pytest.param(True, b'{"type":"message","id":"bad","message":{"role":"assistant","usage":{"input":true}}}', 4, "usage", id="bool-usage"),
    pytest.param(True, b'{"type":"message","id":"bad","message":{"role":"assistant","content":[{"type":"unknown"}]}}', 4, "message", id="bad-block"),
    pytest.param(True, b'{broken\n{}\n', 4, "JSON", id="interior-json"),
    pytest.param(True, b'{"id":"\xff"}\n', 4, "UTF-8", id="interior-utf8"),
    pytest.param(True, b'{broken\n', 4, "JSON", id="terminated"),
    pytest.param(True, b'{broken\r\n\n \t', 4, "JSON", id="terminated-before-blanks"),
    pytest.param(True, b'42', 4, "object", id="scalar"),
    pytest.param(True, b'{"type":"leaf","id":"bad","parent_id":"bad","target":null}', 4, "parent", id="parent-cycle"),
    pytest.param(True, b'[]\n', 4, "object", id="array"),
    pytest.param(True, b'{"type":"custom"}', 4, "id", id="missing-entry-id"),
    pytest.param(True, b'{"type":"message","id":"m"}', 4, "message", id="missing-message"),
    pytest.param(True, b'{"type":"message","id":"m","message":{}}', 4, "role", id="missing-role"),
    pytest.param(True, b'{"type":"message","id":"m","message":{"role":"other"}}', 4, "role", id="unknown-role"),
    pytest.param(True, b'{"type":"message","id":"m","message":{"role":"assistant","content":42}}', 4, "content", id="bad-content"),
    pytest.param(True, b'{"type":"leaf","id":"move"}', 4, "target", id="missing-target"),
    pytest.param(True, b'{"type":"leaf","id":"move","target":"unknown"}', 4, "target", id="unknown-target"),
])
def test_unrecoverable_session_is_reported_on_selection(make_session, project, has_header, suffix, number, reason):
    directory = Paths(project).sessions
    good, bad = directory / "20250101-000000_older" / "session.jsonl", directory / "20250101-000000_broken" / "session.jsonl"
    write_legacy_session(good, project, "2025-01-01")
    # Equal mtimes also exercise the catalog's path tiebreaker (broken < older).
    original = (good.read_bytes() + b"\r\n" if has_header else b"") + suffix
    bad.parent.mkdir(exist_ok=True)
    bad.write_bytes(original)
    for path in (good, bad):
        os.utime(path, (100, 100))
    before = set(directory.iterdir())
    for items in (SessionStore.list(directory), SessionStore.list_all(directory.parent)):
        assert [item["path"] for item in items] == [good]
    for choice in (bad, "continue"):
        with pytest.raises(ValueError) as exc:
            make_session(session=choice)
        message = str(exc.value)
        assert str(bad) in message and f"line {number}" in message and reason.lower() in message.lower()
        assert "another saved session" in message.lower()
        assert bad.read_bytes() == original and set(directory.iterdir()) == before


def test_flat_journal_is_ignored_and_cannot_be_recycled(make_session, project):
    directory = Paths(project).sessions
    old = directory / "history.jsonl"
    write_legacy_session(old, project, "2020-01-01")
    original = old.read_bytes()
    session = make_session(session="continue")
    assert session.store.path != old and not session.list_sessions()
    for operation in (session.open_session, session.trash_session):
        with pytest.raises(ValueError, match="session directory"):
            operation(old)
    assert old.read_bytes() == original
