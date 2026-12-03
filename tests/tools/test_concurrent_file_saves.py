"""Concurrent editor saves and recovery through the session's file tools."""

import errno
import os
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


@pytest.mark.parametrize("interruption", ["save_after_link", "save_after_copy_publication", "unlink_denied"])
def test_published_move_preserves_both_files_and_reports_recovery(broker_session, monkeypatch, interruption):
    session = broker_session(approval="never")
    source, destination = session.cwd / "source", session.cwd / "destination"
    source.write_bytes(b"old")
    saved = session.cwd / "editor-save"
    saved.write_bytes(b"new")
    link, unlink = os.link, Path.unlink

    def publish(src, dst, **kwargs):
        if dst == destination and src == source and interruption == "save_after_copy_publication":
            raise OSError(errno.EXDEV, "cross-device link")
        link(src, dst, **kwargs)
        if dst == destination and interruption != "unlink_denied":
            saved.replace(source)

    def remove(path, *args, **kwargs):
        if path == source and interruption == "unlink_denied":
            raise PermissionError("source in use")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "link", publish)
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


def test_move_to_existing_destination_can_resume_with_unused_name(broker_session):
    session = broker_session(approval="never")
    source = session.cwd / "source"
    source.write_bytes(b"old")
    destination = session.cwd / "taken"
    destination.write_bytes(b"keep")
    changes = [{"op": "create", "path": "first", "content": "done"},
               {"op": "move", "path": "source", "destination": "taken"}]
    result = run_tool(session, "move", "file_changes", {"changes": changes})

    assert result.is_error and "already exists" in result.text().lower()
    assert source.read_bytes() == b"old" and destination.read_bytes() == b"keep"
    assert result.details["unexecuted"] == 1 and result.details["retry_from_index"] == 1
    assert "partial_move" not in result.details
    remaining = changes[result.details["retry_from_index"]:]
    remaining[0]["destination"] = "unused"
    resumed = run_tool(session, "use a free name", "file_changes", {"changes": remaining})
    assert not resumed.is_error and not source.exists()
    assert (session.cwd / "unused").read_bytes() == b"old" and destination.read_bytes() == b"keep"
