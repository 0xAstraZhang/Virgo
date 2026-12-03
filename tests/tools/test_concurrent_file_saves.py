"""Concurrent editor saves and recovery through the session's file tools."""

import errno
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

import pytest

from tests.support.harness import run_tool


def test_edit_after_an_earlier_save(broker_session):
    session = broker_session(approval="never")
    source = session.cwd / "source"
    source.touch()
    # Separate creation from the last write even on a coarse Windows clock.
    time.sleep(0.1)
    source.write_bytes(b"old")
    result = run_tool(session, "edit the saved file", "edit",
                      {"path": "source", "old_text": "old", "new_text": "edited"})
    assert not result.is_error, result.text()
    assert source.read_bytes() == b"edited"


def test_edit_preserves_atomic_save_while_staging(broker_session, monkeypatch):
    session = broker_session(approval="never")
    source = session.cwd / "source"
    source.write_bytes(b"old")
    saved = session.cwd / "editor-save"
    saved.write_bytes(b"new")
    # The replacement has the same length and mtime as the file edit read.
    original = source.stat()
    os.utime(saved, ns=(original.st_atime_ns, original.st_mtime_ns))
    mkstemp = tempfile.mkstemp

    def save_then_stage(*args, **kwargs):
        if kwargs.get("dir") == source.parent and kwargs.get("prefix") == ".virgo-tmp-":
            saved.replace(source)
        return mkstemp(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(tempfile, "mkstemp", save_then_stage)
        result = run_tool(session, "edit", "edit", {"path": "source", "old_text": "old", "new_text": "stale"})

    assert source.read_bytes() == b"new"
    assert result.is_error and "changed" in result.text().lower() and "read" in result.text().lower()
    assert not list(source.parent.glob(".virgo-tmp-*"))

    current = run_tool(session, "read the saved file", "read", {"path": "source"})
    assert not current.is_error and "1|new" in current.text()
    retry = run_tool(session, "edit the newly saved text", "edit",
                     {"path": "source", "old_text": "new", "new_text": "merged"})
    assert not retry.is_error, retry.text()
    assert source.read_bytes() == b"merged"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
def test_windows_move_can_retry_after_reader_closes(broker_session):
    session = broker_session(approval="never")
    source, destination = session.cwd / "source", session.cwd / "destination"
    source.write_bytes(b"data")
    changes = [{"op": "move", "path": source.name, "destination": destination.name}]

    with source.open("rb"):
        result = run_tool(session, "move", "file_changes", {"changes": changes})
        assert result.is_error and source.read_bytes() == b"data"
        assert not destination.exists()
        assert "partial_move" not in result.details and result.details["retry_from_index"] == 0

    retry = run_tool(session, "retry move", "file_changes", {"changes": changes})
    assert not retry.is_error and not source.exists() and destination.read_bytes() == b"data"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows read-only attribute")
def test_windows_move_preserves_readonly_attribute(broker_session):
    session = broker_session(approval="never")
    source, destination = session.cwd / "source", session.cwd / "destination"
    source.write_bytes(b"data")
    source.chmod(stat.S_IREAD)
    changes = [{"op": "move", "path": source.name, "destination": destination.name}]
    try:
        result = run_tool(session, "move", "file_changes", {"changes": changes})
        assert not result.is_error, result.text()
        assert not source.exists() and destination.read_bytes() == b"data"
        assert destination.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    finally:
        for path in (source, destination):
            if path.exists():
                path.chmod(stat.S_IWRITE)


@pytest.mark.parametrize("interruption", [
    pytest.param("save_after_link", marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX hard-link move")),
    "save_after_copy_publication", "unlink_denied",
])
def test_published_move_preserves_both_files_and_reports_recovery(
    broker_session, monkeypatch, force_cross_device_move, interruption,
):
    session = broker_session(approval="never")
    source, destination = session.cwd / "source", session.cwd / "destination"
    source.write_bytes(b"old")
    saved = session.cwd / "editor-save"
    saved.write_bytes(b"new")
    link, unlink = os.link, Path.unlink

    def publish(src, dst, **kwargs):
        link(src, dst, **kwargs)
        if dst == destination and interruption != "unlink_denied":
            saved.replace(source)

    def remove(path, *args, **kwargs):
        if path == source and interruption == "unlink_denied":
            raise PermissionError("source in use")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "link", publish)
    if interruption == "save_after_copy_publication" or sys.platform == "win32":
        force_cross_device_move(source)
    monkeypatch.setattr(Path, "unlink", remove)
    changes = [{"op": "create", "path": "first", "content": "done"},
               {"op": "move", "path": "source", "destination": "destination"},
               {"op": "create", "path": "last", "content": "next"}]
    result = run_tool(session, "move", "file_changes", {"changes": changes})

    assert source.is_file() and source.read_bytes() == (b"old" if interruption == "unlink_denied" else b"new")
    assert destination.read_bytes() == b"old"
    assert (session.cwd / "first").read_text() == "done" and not (session.cwd / "last").exists()
    assert result.is_error and result.details["failed_index"] == 1
    assert [step["path"] for step in result.details["applied"]] == ["first"]
    assert result.details["unexecuted"] == 1
    assert "retry_from_index" not in result.details
    assert result.details["partial_move"] == {
        "path": "source", "destination": "destination", "destination_published": True, "source_removed": False,
    }
    assert "inspect both paths" in result.text().lower() and "index 2" in result.text().lower()
    # After inspecting both files, keep both and submit only the untouched suffix.
    resumed = run_tool(session, "keep both files and continue", "file_changes",
                       {"changes": changes[result.details["failed_index"] + 1:]})
    assert not resumed.is_error and (session.cwd / "last").read_bytes() == b"next"


@pytest.mark.parametrize("late_creation", [False, True], ids=["already-exists", "created-after-check"])
def test_move_to_existing_destination_can_resume_with_unused_name(broker_session, monkeypatch, late_creation):
    session = broker_session(approval="never")
    source = session.cwd / "source"
    source.write_bytes(b"old")
    destination = session.cwd / "taken"
    if late_creation:
        operation = "rename" if sys.platform == "win32" else "link"
        publish = getattr(os, operation)

        def create_then_publish(src, dst, *args, **kwargs):
            if dst == destination:
                destination.write_bytes(b"keep")
            return publish(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, operation, create_then_publish)
    else:
        destination.write_bytes(b"keep")
    changes = [{"op": "create", "path": "first", "content": "done"},
               {"op": "move", "path": "source", "destination": "taken"}]
    result = run_tool(session, "move", "file_changes", {"changes": changes})

    assert result.is_error
    if not late_creation:
        assert "already exists" in result.text().lower()
    assert source.read_bytes() == b"old" and destination.read_bytes() == b"keep"
    assert result.details["unexecuted"] == 1 and result.details["retry_from_index"] == 1
    assert "partial_move" not in result.details
    remaining = changes[result.details["retry_from_index"]:]
    remaining[0]["destination"] = "unused"
    resumed = run_tool(session, "use a free name", "file_changes", {"changes": remaining})
    assert not resumed.is_error and not source.exists()
    assert (session.cwd / "unused").read_bytes() == b"old" and destination.read_bytes() == b"keep"


@pytest.mark.parametrize("operation", [
    "create", "cross-volume-move",
    pytest.param("move", marks=pytest.mark.skipif(sys.platform == "win32", reason="native rename")),
])
def test_unsupported_exclusive_publication_reports_recovery(
    broker_session, monkeypatch, force_cross_device_move, operation,
):
    session = broker_session(approval="never")
    source = session.cwd / "source"
    source.write_text("keep")
    target = session.cwd / "target"
    original = os.link
    supported = False

    def no_links(src, dst, *args, **kwargs):
        if dst == target and not supported:
            raise OSError(errno.ENOTSUP, "Operation not supported")
        return original(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "link", no_links)
    if operation == "cross-volume-move":
        force_cross_device_move(source)
    change = ({"op": "create", "path": "target", "content": "new"} if operation == "create"
              else {"op": "move", "path": "source", "destination": "target"})
    changes = [{"op": "create", "path": "first", "content": "done"}, change]
    before = set(session.cwd.iterdir())
    result = run_tool(session, "apply", "file_changes", {"changes": changes})

    assert result.is_error and result.details["retry_from_index"] == 1
    assert "hard link" in result.text().lower() and "destination" in result.text().lower()
    assert source.read_text() == "keep" and not target.exists()
    assert (session.cwd / "first").read_text() == "done"
    assert set(session.cwd.iterdir()) == before | {session.cwd / "first"}

    supported = True
    remaining = changes[result.details["retry_from_index"]:]
    retry = run_tool(session, "retry the remaining changes", "file_changes", {"changes": remaining})
    assert not retry.is_error
    assert target.read_text() == ("new" if operation == "create" else "keep")
    assert source.exists() == (operation == "create")
