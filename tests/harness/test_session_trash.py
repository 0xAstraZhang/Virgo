"""Recoverable session deletion and protection against later writes."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from virgo.ai.types import UserMessage
from virgo.harness.store import SessionStore

from tests.support.harness import write_legacy_session


def test_trash_preserves_complete_file_and_stops_later_writes(tmp_path, trash):
    store = SessionStore.new(tmp_path / "sessions", tmp_path)
    store.append_message(UserMessage("保留完整对话"))
    store.append("custom", kind="extension", data={"saved": True})
    path = store.path
    original = path.read_bytes()
    marker = (path.parent.parent / ".workspace.json").read_bytes()

    store.trash()

    assert not path.exists()
    assert store.path is None
    assert len(trash) == 1 and trash[0][0] == path.parent
    assert (trash[0][1] / path.name).read_bytes() == original
    assert (path.parent.parent / ".workspace.json").read_bytes() == marker
    assert SessionStore.list(path.parent.parent) == []
    store.append_message(UserMessage("late extension write"))
    assert not path.exists()
    assert (trash[0][1] / path.name).read_bytes() == original
    store.trash()
    assert len(trash) == 1


def saved_conversation(make_session, text):
    session = make_session(persist=True)
    store = session.store
    store.append_message(UserMessage(text))
    return session, store, store.path


def assert_late_writes_stay_detached(session, path, stores, *, shutdown=False):
    assert session.store.path is not None and session.store.path != path
    assert all(store.path is None for store in stores)
    for store in stores:
        store.append("custom", kind="late", data={})
    session.store.append_message(UserMessage("new conversation"))
    if shutdown:
        session.shutdown()
    assert not path.exists()
    assert SessionStore.load(session.store.path).build_context()[0][0].text() == "new conversation"


def test_trash_failure_keeps_active_session_and_all_cached_stores(make_session, monkeypatch):
    session, first, path = saved_conversation(make_session, "keep this conversation")
    session.open_session(path)
    second, runtime = session.store, session.main
    original = path.read_bytes()

    def fail(_path):
        raise PermissionError("Trash is unavailable")

    monkeypatch.setattr("send2trash.send2trash", fail)
    with pytest.raises(PermissionError, match="Trash is unavailable"):
        session.trash_session(path)

    assert session.store is second and session.main is runtime
    assert first.path == second.path == path
    assert path.read_bytes() == original
    second.append_message(UserMessage("still writable"))
    assert SessionStore.load(path).build_context()[0][-1].text() == "still writable"


def test_replacement_runtime_failure_keeps_current_session_out_of_trash(make_session, monkeypatch, trash):
    session, store, path = saved_conversation(make_session, "keep this conversation")
    runtime = session.main
    original = path.read_bytes()

    def fail_prepare(_replacement):
        raise RuntimeError("replacement runtime initialization failed")

    monkeypatch.setattr(session, "_new_main", fail_prepare)

    with pytest.raises(RuntimeError, match="replacement runtime initialization failed"):
        session.trash_session(path)

    assert not trash
    assert session.store is store and session.main is runtime
    assert store.path == path and path.read_bytes() == original


def test_absolute_delete_matches_session_reopened_with_relative_path(make_session, monkeypatch, trash):
    session, first, path = saved_conversation(make_session, "relative-path conversation")
    monkeypatch.chdir(path.parent.parent)
    session.open_session(Path(path.parent.name) / path.name)
    second, runtime = session.store, session.main
    assert second.path == path

    session.trash_session(path)

    assert len(trash) == 1 and trash[0][0] == path.parent
    assert session.store is not second and session.main is not runtime
    assert not session.main.messages
    assert_late_writes_stay_detached(session, path, (first, second))


@pytest.mark.parametrize("current", [True, False])
def test_trashing_reopened_session_detaches_all_visited_stores(make_session, trash, current):
    session, first, path = saved_conversation(make_session, "old conversation")
    session.open_session(path)
    second = session.store
    if not current:
        session.new_session()
    previous, runtime = session.store, session.main

    session.trash_session(path)

    assert len(trash) == 1 and trash[0][0] == path.parent
    assert session.cwd == first.cwd
    if current:
        assert session.store is not previous and session.main is not runtime
        assert not session.main.messages
    else:
        assert session.store is previous and session.main is runtime
    assert_late_writes_stay_detached(session, path, (first, second), shutdown=True)


def test_trashing_unsaved_current_session_keeps_new_session_persistent(make_session, trash):
    session = make_session(persist=True)
    old = session.store
    path = old.path
    assert not path.exists()

    session.trash_session(path)

    assert not trash and old.path is None
    assert session.store is not old
    assert session.store.path is not None and session.store.path != path
    assert session.main.store is session.store and not session.main.messages
    session.new_session()
    session.store.append_message(UserMessage("saved after deleting empty session"))
    assert session.store.path.exists()
    assert not path.exists()


def test_trashing_oldest_legacy_session_preserves_workspace_order(tmp_path, trash):
    directory = tmp_path / "sessions"
    oldest = directory / "20250101-000000_oldest" / "session.jsonl"
    latest = directory / "20250101-000000_latest" / "session.jsonl"
    write_legacy_session(oldest, tmp_path, "2020-01-02T03:04:05")
    write_legacy_session(latest, tmp_path, "2025-01-02T03:04:05")
    expected = datetime.fromisoformat("2020-01-02T03:04:05").timestamp()
    assert not (directory / ".workspace.json").exists()

    SessionStore.load(oldest).trash()

    assert len(trash) == 1 and trash[0][0] == oldest.parent
    assert json.loads((directory / ".workspace.json").read_text())["created_at"] == expected
    remaining = SessionStore.list(directory)
    assert [item["path"] for item in remaining] == [latest]
    assert remaining[0]["workspace_created_at"] == expected


def test_trashing_other_workspace_does_not_switch_current_session(make_session, tmp_path, trash):
    session = make_session(persist=True)
    current, runtime = session.store, session.main
    other_cwd = tmp_path / "other-workspace"
    other_cwd.mkdir()
    other = SessionStore.new(session.paths.user / "sessions" / "other", other_cwd)
    other.append_message(UserMessage("other workspace conversation"))
    path = other.path
    original = path.read_bytes()

    session.trash_session(path)

    assert len(trash) == 1 and trash[0][0] == path.parent
    assert (trash[0][1] / path.name).read_bytes() == original
    assert not path.exists()
    assert session.store is current and session.main is runtime
    assert session.cwd == current.cwd


def test_session_directory_recycles_all_artifacts(make_session, trash):
    session, store, path = saved_conversation(make_session, "first conversation")
    assert path.name == "session.jsonl"
    outputs = session.output_store_for(store)
    record, pipe = outputs.create()
    pipe.close()
    agents = session.subagent_store_for(store)
    child, _ = agents.acquire(None, description="inspect", cwd=store.cwd)
    child.store.append_message(UserMessage("child history"))
    scratch_note = session.session_scratch_dir(store) / "note.txt"
    scratch_note.parent.mkdir(parents=True, exist_ok=True)
    scratch_note.write_text("session scratch note", encoding="utf-8")
    session.new_session()
    session.store.append_message(UserMessage("other conversation"))
    session.trash_session(path)
    source, destination = trash[0]
    assert source == path.parent and not source.exists()
    assert (destination / "subagents" / (child.id + ".jsonl")).exists()
    assert (destination / "scratch" / "note.txt").read_text(encoding="utf-8") == "session scratch note"
    cache_source, cache_dest = trash[1]
    assert cache_source == session.paths.session_cache(store.id) and not cache_source.exists()
    assert (cache_dest / "outputs" / (record.id + ".log")).exists()
    assert session.store.path.exists()
