"""Configuration and state paths shared by the CLI and session loader."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, TextIO

from .i18n import DEFAULT_LANGUAGE

_locks: dict[str, tuple[threading.Lock, int]] = {}
_locks_guard = threading.Lock()
_SLUG_DISALLOWED = re.compile(r"[^A-Za-z0-9._-]+")
_SLUG_MAX_TAIL = 48


def _lock_key(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Serialize in-process operations on the same canonical path without leaking lock entries."""
    key = _lock_key(path)
    with _locks_guard:
        lock, refs = _locks.get(key, (threading.Lock(), 0))
        _locks[key] = (lock, refs + 1)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _locks_guard:
            cur_lock, refs = _locks[key]
            if refs <= 1:
                _locks.pop(key, None)
            else:
                _locks[key] = (cur_lock, refs - 1)


@contextmanager
def locked_file(path: Path, mode: str) -> Iterator[BinaryIO]:
    """Hold an in-process and OS-level shared read lock or exclusive write lock through flush."""
    exclusive = mode not in ("rb", "r")
    with file_lock(path), open(path, mode) as handle:
        if os.name != "nt":
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield handle
            return  # Close flushes before releasing flock.

        import msvcrt

        import pywintypes
        import win32con
        import win32file

        from ._win32 import win32_call

        native_handle = msvcrt.get_osfhandle(handle.fileno())
        offset = pywintypes.OVERLAPPED()  # Zero offset and event for a synchronous file handle.
        flags = win32con.LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0
        win32_call(win32file.LockFileEx, native_handle, flags, 1, 0, offset)
        try:
            yield handle
        finally:
            handle.flush()
            win32_call(win32file.UnlockFileEx, native_handle, 1, 0, offset)


@contextmanager
def atomic_text_writer(path: Path, *, prefix: str, suffix: str = ".tmp") -> Iterator[TextIO]:
    """Publish a UTF-8 state file only after writing and closing its private temporary file."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=suffix)
    try:
        try:
            stream = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            yield stream
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _workspace_slug(cwd: Path) -> str:
    """Build a collision-free, length-bounded directory name for a resolved workspace."""
    canonical = os.path.normcase(str(cwd))
    digest = hashlib.sha256(canonical.encode("utf-8", errors="surrogateescape")).hexdigest()[:12]
    tail = _SLUG_DISALLOWED.sub("-", cwd.name).strip("._-")[:_SLUG_MAX_TAIL].rstrip("._-")
    return f"{tail or 'root'}-{digest}"


class SessionArtifacts:
    """Directory layout and ownership shared by stores belonging to a saved session."""

    category: str

    def __init__(self, directory: Path, *, persist: bool = True):
        self.directory = Path(directory)
        self._persist = persist
        self._lock = threading.RLock()


class Paths:
    """Where Virgo keeps things. ``VIRGO_HOME`` overrides the user directory (default ~/.virgo)."""

    def __init__(self, cwd: Path, home: Path | None = None, state: Path | None = None):
        self.cwd = Path(cwd).resolve()
        self.user = Path(home or os.environ.get("VIRGO_HOME") or Path.home() / ".virgo")
        self.state = Path(state).resolve() if state is not None else self.user
        self.project = self.cwd / ".virgo"

    def both(self, *parts: str) -> list[Path]:
        """User-level then project-level location of the same resource."""
        return [self.user.joinpath(*parts), self.project.joinpath(*parts)]

    @property
    def sessions(self) -> Path:
        return self.state / "sessions" / _workspace_slug(self.cwd)


def read_settings(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as e:
        raise ValueError(f"invalid JSON in {path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"settings in {path} must be a JSON object")
    return data


def startup_language(paths: Paths) -> str:
    """Read the CLI language before startup arguments can supply execution settings."""
    for path in reversed(paths.both("settings.json")):
        layer = read_settings(path) or {}
        if "language" in layer:
            value = layer["language"]
            if value is None:
                return DEFAULT_LANGUAGE
            if not isinstance(value, str):
                raise ValueError(f"language in {path} must be a string")
            return value
    return DEFAULT_LANGUAGE
