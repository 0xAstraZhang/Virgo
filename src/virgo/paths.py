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
_sidecar_locks: dict[str, _SidecarLockState] = {}
_locks_guard = threading.Lock()
_SLUG_DISALLOWED = re.compile(r"[^A-Za-z0-9._-]+")
_SLUG_MAX_TAIL = 48


class _SidecarLockState:
    __slots__ = ("lock", "refs", "depth")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.refs = 0
        self.depth = 0


def _lock_key(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Serialize in-process operations on the same canonical path without leaking lock entries.

    Non-reentrant per canonical path.
    """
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
def _os_file_lock(handle: BinaryIO, *, exclusive: bool) -> Iterator[None]:
    """Acquire an OS-level advisory/mandatory lock on an already-open binary handle."""
    if os.name != "nt":
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            if exclusive:
                handle.flush()
        return  # Closing handle releases flock after flush.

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
        yield
    finally:
        if exclusive:
            handle.flush()
        win32_call(win32file.UnlockFileEx, native_handle, 1, 0, offset)


@contextmanager
def locked_file(path: Path, mode: str) -> Iterator[BinaryIO]:
    """Hold an in-process and OS-level shared read or exclusive write lock on an in-place file.

    Intended for append/truncate files such as session journals (never ``os.replace()``d).
    Non-reentrant per canonical path; for read-modify-write files published via
    :func:`atomic_text_writer`, lock a stable companion file with :func:`sidecar_lock`.
    """
    exclusive = mode not in ("rb", "r")
    with file_lock(path), open(path, mode) as handle, _os_file_lock(handle, exclusive=exclusive):
        yield handle


@contextmanager
def sidecar_lock(lock_path: Path) -> Iterator[None]:
    """Hold an exclusive in-process and cross-process lock on a stable sidecar lock file.

    Intended to guard read-modify-write transactions whose target file is published via
    ``os.replace()`` (such as ``auth.json`` or ``settings.json``). Because the sidecar lock
    file itself is never replaced, competing processes contend on the same inode. Safe for
    same-thread re-entry: nested calls on the owning thread reuse the already-held OS lock
    without opening a second file descriptor.
    """
    key = _lock_key(lock_path)
    with _locks_guard:
        state = _sidecar_locks.get(key)
        if state is None:
            state = _SidecarLockState()
            _sidecar_locks[key] = state
        state.refs += 1
    state.lock.acquire()
    try:
        if state.depth > 0:
            state.depth += 1
            try:
                yield
            finally:
                state.depth -= 1
            return
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            handle = os.fdopen(fd, "r+b")
        except BaseException:
            os.close(fd)
            raise
        with handle, _os_file_lock(handle, exclusive=True):
            state.depth = 1
            try:
                yield
            finally:
                state.depth = 0
    finally:
        state.lock.release()
        with _locks_guard:
            state.refs -= 1
            if state.refs <= 0:
                _sidecar_locks.pop(key, None)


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
