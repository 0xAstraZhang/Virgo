"""Concurrent editor saves and recovery through the session's file tools."""

import os
import tempfile
import time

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
