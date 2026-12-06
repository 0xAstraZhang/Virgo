"""Core execution composition facade and common executor.

A context is captured for its originating task and passed unchanged to deferred
operations. Native backend discovery is lazy so explicit No-Limit execution does
not depend on an isolation backend being installed.
"""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Literal

from . import execution_policy
from .execution_policy import (
    HOST_MODE,
    ExecutionMode,
    PermissionPolicy,
    PermissionSnapshot,
    lexical_ancestors,
)
from .execution_types import (
    ExecutionCancelled,
    ExecutionContext,
    ExecutionFailed,
    ExecutionUnavailable,
    FileAccessDenied,
    InvalidWorkingDirectory,
    ProcessHandle,
    ProcessRequest,
    _merge_environment,
    cleanup_process,
    environment_overrides,
)
from .file_access import (
    MAX_WALK_FILES,
    check_read,
    check_write,
    open_mutation,
    open_read,
    read_bytes,
    walk_files,
)
from .output_store import OutputStore, private_output_store
from .process import HostProcess


def is_windows_sandbox_supported() -> bool:
    """Return True when native Windows supports unelevated Standard AppContainer (Win11 null.sys Feature 60692039)."""
    if not execution_policy.is_native_windows():
        return False
    from .sandbox.windows_acl import is_windows_appcontainer_supported

    return bool(is_windows_appcontainer_supported())


def default_execution_mode() -> str:
    """Default execution mode: Workspace-Edit on supported Tier 1 hosts, No-Limit on unsupported Windows."""
    if execution_policy.is_native_windows() and not is_windows_sandbox_supported():
        return "no-limit"
    return "workspace-edit"


class SandboxExecutor:
    """Establish the selected boundary before releasing any local payload."""

    @cached_property
    def native(self):
        from .sandbox.native import NativeExecutor

        return NativeExecutor()

    @property
    def backend(self):
        # A description is not a capability probe. Discovery and trust checks
        # belong to launch, not prompt construction or displaying permissions.
        return {"linux": "bubblewrap", "darwin": "seatbelt", "win32": "windows-appcontainer"}.get(
            sys.platform, "unsupported"
        )

    def close_idle(self):
        native = self.__dict__.get("native")
        if native is not None and hasattr(native, "close_idle"):
            native.close_idle()

    def close(self):
        native = self.__dict__.get("native")
        if native is not None and hasattr(native, "close"):
            native.close()

    @property
    def identity(self):
        return (id(self), self.backend)

    def policy(self, context):
        return self.native.policy(context)

    def run_process(
        self, request: ProcessRequest, context=None, cancellation=None, *, session_dir: Path | None = None,
    ) -> ProcessHandle:
        if cancellation is not None and cancellation.is_set():
            raise ExecutionCancelled("Execution cancelled before process start")
        if not request.argv or not all(isinstance(part, str) for part in request.argv) or not request.argv[0]:
            raise ExecutionUnavailable("Process launch requires a nonempty command argv", reason="invalid_argv")
        if context is not None and not context.policy.unrestricted:
            return self.native.run_process(request, context, cancellation)
        env = _merge_environment(request.env, environment_overrides(request.env_overrides))
        if session_dir is not None:
            env = _merge_environment(env, {"VIRGO_SESSION_DIR": str(session_dir)})
        if os.name == "nt":
            from .process import WindowsProcess

            return WindowsProcess(
                request.argv, cwd=request.cwd, env=env, stdin=request.stdin,
                stdout=request.stdout, stderr=request.stderr,
            )
        return HostProcess(subprocess.Popen(
            request.argv, cwd=str(request.cwd), env=env,
            stdin=request.stdin, stdout=request.stdout, stderr=request.stderr, start_new_session=True,
        ))


@lru_cache(maxsize=8)
def _resolved_runtime_paths(prefix: str, base_prefix: str) -> tuple[Path, ...]:
    return tuple(dict.fromkeys(Path(value).resolve() for value in (prefix, base_prefix)))


class _BrokerFiles:
    workspace: Path
    resources: ExecutionMode

    @property
    def policy(self) -> PermissionPolicy:
        return self.resources.policy

    def read_bytes(self, path: Path, *, max_bytes: int | None = None,
                   resolved_parent: bool = False) -> bytes | None:
        return read_bytes(path, self.policy, max_bytes=max_bytes, resolved_parent=resolved_parent)

    def open_read(self, path: Path, *, resolved_parent: bool = False):
        return open_read(path, self.policy, resolved_parent=resolved_parent)

    def open_mutation(self, path: Path, *, create: bool, max_read_bytes: int | None = None):
        return open_mutation(path, self.policy, create=create, max_read_bytes=max_read_bytes)

    def walk_files(self, path: Path, ignore: set[str], *, max_depth: int | None = None,
                   max_files: int | None = None, respect_gitignore: bool = False,
                   include_directories: bool = False, need_stat: bool | Literal["entry"] = True,
                   dir_filter=None, signal=None, on_directory_error=None):
        return walk_files(
            path, self.policy, ignore, max_depth=max_depth,
            max_files=MAX_WALK_FILES if max_files is None else max_files,
            respect_gitignore=respect_gitignore, gitignore_root=self.workspace,
            include_directories=include_directories, need_stat=need_stat,
            dir_filter=dir_filter, signal=signal, on_directory_error=on_directory_error,
        )

@dataclass(frozen=True)
class HostContext(_BrokerFiles):
    workspace: Path
    provider: str = "host"
    executor: SandboxExecutor = field(default_factory=SandboxExecutor, compare=False, repr=False)
    resources: ExecutionMode = HOST_MODE
    outputs: OutputStore = field(default_factory=private_output_store, compare=False, repr=False)
    fallback: str | None = None
    session_dir: Path | None = None

    @classmethod
    def unrestricted(cls, workspace: Path, executor: SandboxExecutor | None = None,
                     outputs: OutputStore | None = None) -> HostContext:
        return cls(
            Path(workspace).resolve(),
            executor=executor or SandboxExecutor(),
            outputs=outputs or private_output_store(),
        )

    def check_read(self, path: Path) -> None:
        pass

    def check_write(self, path: Path) -> None:
        pass

    def open_output(self, cwd: Path, prefix: str):
        return self.outputs.create(prefix)

    def open_deferred_output(self, cwd: Path, prefix: str, *, spill_after: int = 50 * 1024):
        return self.outputs.create_deferred(prefix, spill_after=spill_after)

    def run_process(self, request: ProcessRequest, cancellation=None):
        if self.session_dir is not None:
            self.session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self.executor.run_process(request, cancellation=cancellation, session_dir=self.session_dir)

    def describe(self) -> dict:
        return {
            "provider": "host", "state": "host", "workspace": str(self.workspace),
            "requested": "host", "effective": "host operating-system authority",
            **({"fallback": self.fallback} if self.fallback is not None else {}),
        }


@dataclass(frozen=True)
class SandboxContext(_BrokerFiles):
    """Broker execution context enforcing PermissionPolicy for file tools and native Shell."""

    workspace: Path
    resources: ExecutionMode
    private_paths: tuple[Path, ...]
    executor: SandboxExecutor = field(compare=False, repr=False)
    permission_snapshot: PermissionSnapshot | None = None
    provider: str = "sandbox"
    outputs: OutputStore = field(default_factory=private_output_store, compare=False, repr=False)
    session_dir: Path | None = None

    @property
    def revision(self) -> int:
        return self.permission_snapshot.revision if self.permission_snapshot is not None else 0

    def private_path(self, path: Path) -> bool:
        return not lexical_ancestors(path).isdisjoint(self.private_paths)

    def runtime_paths(self) -> tuple[Path, ...]:
        return _resolved_runtime_paths(sys.prefix, sys.base_prefix)

    def check_read(self, path: Path) -> None:
        check_read(path, self.policy)

    def check_write(self, path: Path) -> None:
        check_write(path, self.policy)

    def validate(self, cwd: Path) -> Path:
        cwd = Path(cwd).resolve()
        if self.private_path(cwd):
            raise ExecutionUnavailable(
                f"Working directory is inside private Virgo storage: {cwd}",
                reason="invalid_cwd", dimension="protected_path", target=cwd,
            )
        if execution_policy.is_native_windows():
            home = Path.home().resolve()
            if (
                self.workspace == home or home.is_relative_to(self.workspace)
                or any(root.is_relative_to(self.workspace) for root in self.private_paths)
            ):
                raise ExecutionUnavailable(
                    "Native Windows sandbox does not support running with your home or "
                    "Virgo private directory as the workspace. Switch to a project directory "
                    "or use No-Limit (--permission no-limit).",
                    reason="unsupported_workspace", target=self.workspace,
                )
        try:
            self.check_read(cwd)
        except FileAccessDenied as error:
            raise ExecutionUnavailable(
                str(error), reason="invalid_cwd", dimension=error.dimension, target=error.target,
            ) from error
        InvalidWorkingDirectory.require_directory(cwd)
        return cwd

    def validate_native(self, cwd: Path):
        self.validate(cwd)
        return self.executor.policy(self).validate(cwd)

    def open_output(self, cwd: Path, prefix: str):
        self.validate(cwd)
        return self.outputs.create(prefix)

    def open_deferred_output(self, cwd: Path, prefix: str, *, spill_after: int = 50 * 1024):
        self.validate(cwd)
        return self.outputs.create_deferred(prefix, spill_after=spill_after)

    def run_process(self, request: ProcessRequest, cancellation=None):
        self.validate(request.cwd)
        return self.executor.run_process(request, self, cancellation)

    def describe(self) -> dict:
        return {
            "provider": "sandbox",
            "mode": self.resources.id,
            "backend": self.executor.backend,
            "workspace": str(self.workspace),
            "requested": self.resources.flags(),
            "effective": {"file_tools": self.resources.flags(), "native_process": None},
            "revision": self.revision,
            "state": "launch_unverified",
            "native_support": "checked_at_launch",
            "windows_network": "AppContainer and host firewall policy apply" if os.name == "nt" else None,
            "runtime_read_dependencies": [str(p) for p in self.runtime_paths()],
            "unmanaged": ["broker", "trusted Python extensions", "hooks", "MCP services", "model transport"],
        }


__all__ = [
    "ExecutionCancelled",
    "ExecutionContext",
    "ExecutionFailed",
    "ExecutionUnavailable",
    "FileAccessDenied",
    "HostContext",
    "HostProcess",
    "ProcessHandle",
    "ProcessRequest",
    "SandboxContext",
    "SandboxExecutor",
    "cleanup_process",
    "default_execution_mode",
    "environment_overrides",
    "is_windows_sandbox_supported",
]
