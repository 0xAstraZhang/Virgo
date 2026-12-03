"""Broker-owned output records with per-session persistence and UTF-8-aligned paging.

Model-facing references are opaque output IDs (never host filesystem paths).
Children write through an OS pipe; only the Broker holds the backing file.
"""
from __future__ import annotations

import codecs
import json
import os
import re
import secrets
import shutil
import stat
import threading
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from io import FileIO
from pathlib import Path
from weakref import ref

from .execution_types import ExecutionFailed, ExecutionUnavailable, FileAccessDenied
from .paths import SessionArtifacts, atomic_text_writer

_REGISTRY_FILE = "registry.json"


def _harden_dir(path: Path) -> None:
    if path.is_symlink():
        raise ExecutionUnavailable(
            f"Output directory must not be a symlink: {path}",
            reason="invalid_output_dir",
        )
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


_UTF8_CONTINUATIONS = re.compile(rb"[\x80-\xbf]*")


def leading_utf8_continuations(data: bytes, limit: int = 3) -> int:
    """Count continuation bytes at the beginning of a sliced UTF-8 sequence."""
    return _UTF8_CONTINUATIONS.match(data, 0, limit).end()


def seek_utf8_boundary(stream, start: int, total: int, *, live: bool = False, tail: bool = False) -> int:
    """Seek to a UTF-8 boundary, keeping the last character when it fills a tiny tail."""
    if 0 < start < total:
        previous = min(start, 3)
        stream.seek(start - previous)
        prefix = stream.read(previous)
        _, complete = codecs.utf_8_decode(prefix, "replace", False)
        pending = prefix[complete:]
        if pending:
            width = 2 if pending[0] < 0xE0 else 3 if pending[0] < 0xF0 else 4
            remaining = stream.read(min(width - len(pending), total - start))
            try:
                # Only a live writer can complete a partial character at the snapshot boundary.
                codecs.utf_8_decode(pending + remaining, "strict", not live)
            except UnicodeDecodeError:
                pass  # Stray bytes have their own source positions.
            else:
                # A tiny byte tail may consist solely of the end of one character.
                start = start - len(pending) if tail and start + len(remaining) == total else start + len(remaining)
    stream.seek(start)
    return start


def _trim_incomplete_utf8_tail(data: bytes) -> bytes:
    """An incremental decoder needs at most the last three bytes to detect a cut."""
    suffix = data[-3:]
    _, consumed = codecs.utf_8_decode(suffix, "replace", False)
    return data[:len(data) - len(suffix) + consumed]


@dataclass(frozen=True)
class OutputRecord:
    id: str
    store: OutputStore = field(repr=False, compare=False)
    _path: Path = field(repr=False, compare=False)
    _writer: ref[FileIO] | None = field(default=None, repr=False, compare=False)

    def __str__(self) -> str:
        return self.id

    def unlink(self, *, missing_ok: bool = False) -> None:
        self._path.unlink(missing_ok=missing_ok)
        self.store._remove_record(self.id)


class OutputPipe:
    """Expose only a pipe to children; only the Broker holds the spool file."""

    def __init__(self, destination):
        self._input, self._output = os.pipe()
        self._destination = destination
        self.captured_bytes = 0
        self._error: OSError | None = None
        self.closed = False
        self._reader = threading.Thread(target=self._drain, name="virgo-output", daemon=True)
        self._reader.start()

    def _drain(self) -> None:
        with os.fdopen(self._input, "rb", buffering=0) as source, self._destination as target:
            while chunk := source.read(64 * 1024):
                if self._error is None:
                    try:
                        pending = memoryview(chunk)
                        while pending:
                            written = target.write(pending)
                            if not written:
                                raise OSError("Output capture target stopped accepting bytes")
                            self.captured_bytes += written
                            pending = pending[written:]
                    except OSError as error:
                        # Continue draining so the child cannot block forever
                        # after a disk error. Report the failed capture at close.
                        self._error = error

    def fileno(self) -> int:
        return self._output

    def write(self, data: bytes) -> int:
        pending = memoryview(data)
        count = len(pending)
        while pending:
            pending = pending[os.write(self._output, pending):]
        return count

    def close(self) -> None:
        if not self.closed:
            os.close(self._output)
            self.closed = True
        self._reader.join(timeout=10)
        if self._reader.is_alive():
            raise RuntimeError("Output capture did not close after process cleanup")
        if self._error is not None:
            raise self._error

    def __enter__(self) -> OutputPipe:
        return self

    def __exit__(self, *_) -> None:
        self.close()


class DeferredOutputPipe:
    """Buffer bounded foreground output in memory, spilling to OutputStore only on overflow.

    Children still receive only a pipe descriptor; no host spool file or registry
    rewrite occurs for normal short foreground commands.
    """

    def __init__(self, store: OutputStore, prefix: str, *, spill_after: int):
        self._store = store
        self._prefix = prefix
        self._spill_after = max(0, spill_after)
        self._input, self._output = os.pipe()
        self._buffer = bytearray()
        self.record: OutputRecord | None = None
        self.total_bytes = 0
        self._error: Exception | None = None
        self.closed = False
        self._reader = threading.Thread(target=self._drain, name="virgo-output", daemon=True)
        self._reader.start()

    @staticmethod
    def _write_all(target, data) -> None:
        pending = memoryview(data)
        while pending:
            written = target.write(pending)
            if not written:
                raise OSError("Output capture target stopped accepting bytes")
            pending = pending[written:]

    def _drain(self) -> None:
        target = None
        try:
            with os.fdopen(self._input, "rb", buffering=0) as source:
                while chunk := source.read(64 * 1024):
                    self.total_bytes += len(chunk)
                    if self._error is not None:
                        continue
                    try:
                        if target is None:
                            if len(self._buffer) + len(chunk) <= self._spill_after:
                                self._buffer.extend(chunk)
                                continue
                            self.record, target = self._store._open_spool(self._prefix)
                            if self._buffer:
                                self._write_all(target, self._buffer)
                                self._buffer.clear()
                        self._write_all(target, chunk)
                    except Exception as error:
                        # Spool creation can fail after the child starts. Drain to EOF even then.
                        self._error = error
        except Exception as error:
            if self._error is None:
                self._error = error
        finally:
            if target is not None:
                try:
                    target.close()
                except Exception as error:
                    if self._error is None:
                        self._error = error

    @property
    def data(self) -> bytes:
        return bytes(self._buffer)

    def fileno(self) -> int:
        return self._output

    def close(self) -> None:
        if not self.closed:
            os.close(self._output)
            self.closed = True
        self._reader.join(timeout=10)
        if self._reader.is_alive():
            raise RuntimeError("Output capture did not close after process cleanup")
        if self._error is not None:
            if self.record is not None:
                try:
                    self.record.unlink(missing_ok=True)
                except OSError as error:
                    raise ExecutionFailed(f"Output capture failed: {self._error}. "
                                          f"Could not remove incomplete output: {error}") from error
                self.record = None
            raise ExecutionFailed(f"Output capture failed: {self._error}") from self._error

    def __enter__(self) -> DeferredOutputPipe:
        return self

    def __exit__(self, *_) -> None:
        self.close()


class OutputStore(SessionArtifacts):
    """Session-scoped private output store with persistent registry."""

    category = "outputs"

    def __init__(self, directory: Path, *, persist: bool = True):
        super().__init__(directory, persist=persist)
        self._detached = False
        self._records: dict[str, OutputRecord] = {}
        if self._persist:
            self._load_registry()

    def _registry_path(self) -> Path:
        return self.directory / _REGISTRY_FILE

    def _load_registry(self) -> None:
        reg = self._registry_path()
        try:
            raw = json.loads(reg.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return
        if not isinstance(raw, list):
            return
        for identifier in raw:
            if not isinstance(identifier, str) or not re.fullmatch(r"out_[0-9a-f]{8,48}", identifier):
                continue
            path = self.directory / f"{identifier}.log"
            if path.is_file() and not path.is_symlink():
                self._records.setdefault(identifier, OutputRecord(identifier, self, path))

    def _save_registry(self) -> None:
        if not self._persist or not self.directory.is_dir():
            return
        with atomic_text_writer(self._registry_path(), prefix=".registry-") as handle:
            json.dump(sorted(self._records), handle, ensure_ascii=True)
            if os.name == "posix":
                with suppress(OSError):
                    os.fchmod(handle.fileno(), 0o600)

    def _remove_record(self, identifier: str) -> None:
        with self._lock:
            removed = self._records.pop(identifier, None) is not None
            if removed and self._persist:
                try:
                    self._save_registry()
                except OSError:
                    pass

    def _open_spool(self, prefix: str = "output"):
        # prefix is descriptive only and never participates in a filesystem path.
        if self._detached:
            raise ValueError("Output store belongs to a deleted session")
        _harden_dir(self.directory.parent)
        _harden_dir(self.directory)
        identifier = "out_" + secrets.token_hex(6)
        path = self.directory / (identifier + ".log")
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            target = os.fdopen(descriptor, "wb", buffering=0)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        record = OutputRecord(identifier, self, path, ref(target))
        try:
            with self._lock:
                self._records[identifier] = record
                if self._persist:
                    self._save_registry()
        except BaseException:
            target.close()
            record.unlink(missing_ok=True)
            raise
        return record, target

    def create(self, prefix: str = "output") -> tuple[OutputRecord, OutputPipe]:
        record, target = self._open_spool(prefix)
        try:
            return record, OutputPipe(target)
        except BaseException:
            target.close()
            record.unlink(missing_ok=True)
            raise

    def create_deferred(self, prefix: str = "output", *, spill_after: int = 50 * 1024) -> DeferredOutputPipe:
        if self._detached:
            raise ValueError("Output store belongs to a deleted session")
        # Fail closed before starting the command if the private output directory is invalid or unwritable.
        _harden_dir(self.directory.parent)
        _harden_dir(self.directory)
        if not os.access(self.directory, os.W_OK | os.X_OK):
            raise PermissionError(f"Output directory is not writable: {self.directory}")
        return DeferredOutputPipe(self, prefix, spill_after=spill_after)

    def lookup(self, identifier: str) -> OutputRecord:
        with self._lock:
            record = self._records.get(identifier)
            if record is None and self._persist:
                self._load_registry()
                record = self._records.get(identifier)
        if record is None or record._path.is_symlink() or not record._path.is_file():
            raise FileAccessDenied("Output ID is unknown or belongs to another session", dimension="output_id")
        return record

    @contextmanager
    def open_read(self, record: OutputRecord):
        """Safely open a session-owned output record for streaming reads."""
        if not isinstance(record, OutputRecord) or self.lookup(record.id) is not record:
            raise FileAccessDenied("Output record does not belong to this session", dimension="output_id")
        try:
            if record._path.is_symlink() or not stat.S_ISREG(os.lstat(record._path).st_mode):
                raise FileAccessDenied("Output record cannot be opened safely: symlink", dimension="output_id")
        except OSError as error:
            raise FileAccessDenied(f"Output record cannot be opened safely: {error}", dimension="output_id") from error
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(record._path, flags)
        except OSError as error:
            raise FileAccessDenied(f"Output record cannot be opened safely: {error}", dimension="output_id") from error
        with os.fdopen(fd, "rb") as stream:
            total = stream.seek(0, os.SEEK_END)
            stream.seek(0)
            yield stream, total

    def read(self, record: OutputRecord, *, offset: int = 0, limit: int = 50 * 1024,
             tail: bool = False, align_utf8: bool = False) -> tuple[bytes, int, int]:
        # A writer can finish between observing the spool size and reading it.
        # Sample its state first and keep every read within the captured extent.
        writer = record._writer() if isinstance(record, OutputRecord) and record._writer else None
        live = writer is not None and not writer.closed
        with self.open_read(record) as (stream, total):
            start = max(0, total - limit) if tail else min(max(0, offset), total)
            if align_utf8:
                start = seek_utf8_boundary(stream, start, total, live=live, tail=tail)
            else:
                stream.seek(start)
            data = stream.read(total - start if tail else min(limit, total - start))
            if align_utf8 and data and not tail and limit < 4 and not _trim_incomplete_utf8_tail(data):
                # Allow the first character to exceed a tiny forward page's budget.
                extra = stream.read(min(4, total - start) - len(data))
                for byte in extra:
                    data += bytes([byte])
                    if _trim_incomplete_utf8_tail(data):
                        break
            if align_utf8 and (live or start + len(data) < total):
                data = _trim_incomplete_utf8_tail(data)
        return data, total, start

    def detach(self) -> None:
        with self._lock:
            self._detached = True
            self._records.clear()

    def delete_all(self) -> None:
        self.detach()
        shutil.rmtree(self.directory, ignore_errors=True)


def private_output_store() -> OutputStore:
    user = Path(os.environ.get("VIRGO_HOME") or Path.home() / ".virgo")
    return OutputStore(user / "outputs" / ("ephemeral-" + secrets.token_hex(12)), persist=False)
