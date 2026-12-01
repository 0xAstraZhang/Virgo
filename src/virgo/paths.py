"""Configuration and state paths shared by the CLI and session loader."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

from .i18n import DEFAULT_LANGUAGE

_locks: dict[str, tuple[threading.Lock, int]] = {}
_locks_guard = threading.Lock()


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Serialize in-process operations on the same file without leaking lock entries."""
    key = str(path)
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
def atomic_text_writer(path: Path, *, prefix: str, suffix: str = ".tmp") -> Iterator[TextIO]:
    """Publish a UTF-8 state file only after writing and closing its private temporary file."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            yield stream
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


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
        slug = str(self.cwd).strip("/\\").replace("/", "-").replace("\\", "-").replace(":", "") or "root"
        return self.state / "sessions" / slug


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
            return DEFAULT_LANGUAGE if layer["language"] is None else layer["language"]
    return DEFAULT_LANGUAGE
