"""Configuration and state paths shared by the CLI and session loader."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .i18n import DEFAULT_LANGUAGE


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
