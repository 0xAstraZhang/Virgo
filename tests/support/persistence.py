"""Inject a one-file persistence fault while keeping the real session stack."""

from __future__ import annotations

import builtins
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


@contextmanager
def fail_session_write(monkeypatch, path, *, failure="write", containing=""):
    """Fail one append stage; 'serialize' targets the run-start record before opening a file."""
    original_open = builtins.open
    original_dumps = json.dumps

    class FailedAppend:
        def __enter__(self):
            self.file = original_open(path, "a+b")
            return self

        def __getattr__(self, name):
            return getattr(self.file, name)

        def write(self, data):
            if failure == "close" or (containing and containing.encode() not in data):
                return self.file.write(data)
            if failure == "partial":
                self.file.write(data[:10])
            raise OSError("session disk unavailable")

        def __exit__(self, *args):
            self.file.close()
            if failure == "close":
                raise OSError("flush unavailable")

    def open_file(target, mode="r", *args, **kwargs):
        if Path(target) == path and mode == "a+b":
            if failure == "open":
                raise OSError("disk unavailable")
            return FailedAppend()
        return original_open(target, mode, *args, **kwargs)

    def dumps(value, *args, **kwargs):
        if isinstance(value, dict) and value.get("kind") == "transcript_run_start":
            raise ValueError("serialization unavailable")
        return original_dumps(value, *args, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "serialize":
            patch.setattr(json, "dumps", dumps)
        else:
            patch.setattr(builtins, "open", open_file)
        yield


def diagnostic_records(path):
    """Read committed records independently of the logger's cache/query helpers."""
    if not Path(path).exists():
        return []
    with closing(sqlite3.connect(f"{Path(path).as_uri()}?mode=ro", uri=True)) as connection:
        return [json.loads(row[0]) for row in connection.execute("SELECT payload FROM errors ORDER BY seq")]
