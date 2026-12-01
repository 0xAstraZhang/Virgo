"""Per-session sub-agent trace storage and reuse registry.

Each sub-agent gets its own ``SessionStore`` under
``<session_dir>/subagents/<agent_id>.jsonl`` (or in memory for
ephemeral sessions). Storing sub-agent transcripts separately keeps the main
session JSONL small and failure-isolated while allowing:

- On-demand trace inspection (live or after resuming a saved session)
- Multi-turn reuse of an existing sub-agent within the same parent session
"""

from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..paths import SessionArtifacts
from .store import SessionStore

_AGENT_ID_RE = re.compile(r"subagent-([1-9][0-9]*)")


class SubagentError(ValueError):
    """Base error for sub-agent registry operations."""


class SubagentLookupError(SubagentError):
    """Requested sub-agent ID is invalid or does not exist in this session."""


class SubagentBusyError(SubagentError):
    """Requested sub-agent is currently executing another task."""

    def __init__(self, agent_id: str, job_id: str | None):
        super().__init__(f"Sub-agent {agent_id!r} is already running.")
        self.job_id = job_id


class SubagentModeConflictError(SubagentError):
    """Requested read_only mode conflicts with an existing sub-agent's creation mode."""

    def __init__(self, agent_id: str, existing_read_only: bool, requested_read_only: bool):
        existing = "read-only" if existing_read_only else "writable"
        requested = "true" if requested_read_only else "false"
        super().__init__(
            f"Sub-agent {agent_id!r} was created as {existing} and cannot be reused with "
            f"read_only={requested}. Omit read_only to reuse it or start a new sub-agent."
        )
        self.agent_id = agent_id
        self.existing_read_only = existing_read_only
        self.requested_read_only = requested_read_only


@dataclass
class SubagentHandle:
    id: str
    store: SessionStore
    description: str = ""
    status: str = "done"  # running | done | error | aborted | incomplete
    read_only: bool = False
    model: str | None = None
    inspected_only: bool = False
    active: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    runs: int = 0
    parent_tool_call_id: str | None = None
    job_id: str | None = None

    def assistant_turns(self) -> int:
        # Compaction only replaces the model-visible context. The full trace
        # keeps earlier turns, including after reopening the parent session.
        messages = (entry["message"] for entry in self.store.entries if entry["type"] == "message")
        return sum(
            message.get("role") == "assistant" and message.get("stop_reason") not in ("turn_limit", "search_paused")
            for message in messages
        )

    def summary(self) -> dict:
        return {
            "id": self.id,
            "description": self.description,
            "status": "running" if self.active else self.status,
            "read_only": self.read_only,
            "active": self.active,
            "runs": self.runs,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "path": self.store.path,
            "parent_tool_call_id": self.parent_tool_call_id,
            "job_id": self.job_id,
        }


def _extract_meta(store: SessionStore) -> tuple[str, str, int, bool, str | None]:
    """Recover creation identity and run state from a saved child trace."""
    description = ""
    status = "done"
    runs = 0
    read_only = False
    model = None
    for entry in store.branch():
        if model is None and entry["type"] == "message":
            # Earlier traces did not record creation, but provider replies carry their origin.
            msg = entry["message"]
            if msg["role"] == "assistant" and msg.get("provider") and msg.get("model"):
                model = f"{msg['provider']}/{msg['model']}"
        if entry.get("type") == "custom":
            kind = entry.get("kind")
            data = entry.get("data") or {}
            if kind == "subagent_identity":
                model = data["model"]
                read_only = data["read_only"]
                status = "incomplete"
            elif kind == "subagent_run":
                runs += 1
                status = "incomplete"
                if isinstance(data.get("description"), str) and data["description"]:
                    description = data["description"]
                if isinstance(data.get("read_only"), bool):
                    read_only = data["read_only"]
            elif kind == "subagent_status":
                if isinstance(data.get("status"), str) and data["status"]:
                    status = data["status"]
    if not description:
        description = store.describe().get("title", "")
        if description == "(empty)":
            description = ""
    return description, status, runs, read_only, model


class SubagentStore(SessionArtifacts):
    """Session-scoped registry of reusable sub-agents and their JSONL traces."""

    category = "subagents"

    def __init__(self, directory: Path, *, persist: bool = True) -> None:
        super().__init__(directory, persist=persist)
        self._deleted = False
        self._handles: dict[str, SubagentHandle] = {}

    def detach(self) -> None:
        with self._lock:
            self._deleted = True
            handles = list(self._handles.values())
            self._handles.clear()
            for handle in handles:
                handle.store.detach()

    def delete_all(self) -> None:
        self.detach()
        shutil.rmtree(self.directory, ignore_errors=True)

    @staticmethod
    def is_valid_id(agent_id: str) -> bool:
        return isinstance(agent_id, str) and bool(_AGENT_ID_RE.fullmatch(agent_id))

    def _next_id_locked(self) -> str:
        highest = 0
        for agent_id in self._handles:
            if match := _AGENT_ID_RE.fullmatch(agent_id):
                highest = max(highest, int(match.group(1)))
        if self._persist and self.directory.is_dir():
            try:
                for path in self.directory.glob("subagent-*.jsonl"):
                    if match := _AGENT_ID_RE.fullmatch(path.stem):
                        highest = max(highest, int(match.group(1)))
            except OSError:
                pass
        return f"subagent-{highest + 1}"

    def _load_handle_locked(self, agent_id: str, *, writable: bool) -> SubagentHandle | None:
        existing = self._handles.get(agent_id)
        if existing is not None and not (writable and existing.inspected_only):
            return existing
        if not self._persist or not self.is_valid_id(agent_id):
            return None
        path = self.directory / f"{agent_id}.jsonl"
        if path.is_symlink() or not path.is_file():
            return None
        try:
            if writable:
                store, _ = SessionStore.resume(path)
            else:
                store = SessionStore.load(path)
        except (OSError, ValueError):
            return None
        description, status, runs, read_only, model = _extract_meta(store)
        handle = SubagentHandle(
            id=agent_id,
            store=store,
            description=description,
            status=status,
            read_only=read_only,
            model=model,
            inspected_only=not writable,
            active=False,
            created_at=store.created_at,
            updated_at=store.updated_at,
            runs=runs,
        )
        self._handles[agent_id] = handle
        return handle

    def acquire(
        self,
        agent_id: str | None,
        *,
        description: str,
        cwd: Path,
        parent_tool_call_id: str | None = None,
        job_id: str | None = None,
        read_only: bool | None = None,
        model: str | None = None,
    ) -> tuple[SubagentHandle, bool]:
        """Acquire a new or existing sub-agent exclusively for one run."""
        with self._lock:
            if agent_id is not None:
                if not self.is_valid_id(agent_id):
                    raise SubagentLookupError(f"Unknown sub-agent {agent_id!r}.")
                handle = self._load_handle_locked(agent_id, writable=True)
                if handle is None:
                    raise SubagentLookupError(f"Unknown sub-agent {agent_id!r} in this session.")
                if handle.active:
                    raise SubagentBusyError(agent_id, handle.job_id)
                if read_only is not None and read_only != handle.read_only:
                    raise SubagentModeConflictError(agent_id, handle.read_only, read_only)
                resumed = True
            else:
                new_id = self._next_id_locked()
                path = (self.directory / f"{new_id}.jsonl") if (self._persist and not self._deleted) else None
                store = SessionStore(path, Path(cwd), session_id=new_id)
                handle = SubagentHandle(id=new_id, store=store, description=description, read_only=bool(read_only))
                self._handles[new_id] = handle
                resumed = False
            if handle.model is None and model is not None:
                handle.store.append("custom", kind="subagent_identity", data={"model": model, "read_only": handle.read_only})
                handle.model = model
            handle.active = True
            handle.status = "running"
            if description:
                handle.description = description
            handle.parent_tool_call_id = parent_tool_call_id
            handle.job_id = job_id
            handle.runs += 1
            handle.updated_at = time.time()
            return handle, resumed

    def release(self, handle: SubagentHandle, *, status: str) -> None:
        with self._lock:
            handle.active = False
            handle.status = status
            handle.updated_at = time.time()
            try:
                if not self._deleted and handle.store.path is not None and handle.store.save_error is None:
                    handle.store.append("custom", kind="subagent_status", data={"status": status})
            except OSError:
                pass

    def record_run(
        self,
        handle: SubagentHandle,
        *,
        description: str,
        parent_tool_call_id: str | None = None,
        job_id: str | None = None,
    ) -> None:
        with self._lock:
            if self._deleted:
                return
            handle.store.append(
                "custom",
                kind="subagent_run",
                data={
                    "description": description,
                    "parent_tool_call_id": parent_tool_call_id,
                    "job_id": job_id,
                    "read_only": handle.read_only,
                },
            )

    def get(self, agent_id: str) -> SubagentHandle | None:
        with self._lock:
            return self._load_handle_locked(agent_id, writable=False)

    def summary(self, agent_id: str) -> dict | None:
        with self._lock:
            handle = self._load_handle_locked(agent_id, writable=False)
            return handle.summary() if handle is not None else None

    def entries(self, agent_id: str) -> list[dict]:
        with self._lock:
            handle = self._load_handle_locked(agent_id, writable=False)
            if handle is None:
                return []
            return handle.store.branch_snapshot()

    def list(self) -> list[dict]:
        with self._lock:
            if self._persist and self.directory.is_dir():
                try:
                    for path in self.directory.glob("subagent-*.jsonl"):
                        if self.is_valid_id(path.stem):
                            self._load_handle_locked(path.stem, writable=False)
                except OSError:
                    pass
            items = [handle.summary() for handle in self._handles.values()]
        items.sort(key=lambda item: (-item["updated_at"], item["id"]))
        return items
