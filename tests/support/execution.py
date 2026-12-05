"""Broker-only resource tests; never evidence of native isolation."""

import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from virgo.agent.types import ToolCallEvent
from virgo.execution import SandboxContext
from virgo.execution_policy import (
    ExecutionMode,
    PathRule,
    PermissionPolicy,
    default_deny_rules,
    parse_network,
)
from virgo.harness.session import AgentSession


def file_policy(workspace, *, read_paths=None, write_paths=(), network_allowed=False, private_paths=()):
    workspace = Path(workspace).resolve()
    reads = (workspace,) if read_paths is None else tuple(Path(p).resolve() for p in read_paths)
    writes = tuple(Path(p).resolve() for p in write_paths)
    privates = tuple(Path(p).resolve() for p in private_paths)
    rules = (
        *(PathRule(p, "read", "allow") for p in reads),
        *(PathRule(p, "write", "allow") for p in writes),
        *default_deny_rules(workspace, privates),
    )
    mode = ExecutionMode("test", "Test", PermissionPolicy(rules, parse_network(network_allowed)))
    return SandboxContext(workspace, mode, privates, SimpleNamespace(backend="not-launched"))


def sandbox_config(preset="workspace-edit"):
    return {"execution": {"mode": preset}}


@contextmanager
def profile_session(project, **options):
    """Start with product execution defaults, omitting the make_session fixture's Host override."""
    session = AgentSession(project, model="faux/test", session=None, extensions=False, refresh_models=False, **options)
    try:
        yield session
    finally:
        session.shutdown()


@contextmanager
def child_runtime(session, name, *, parent, **options):
    runtime = session.create_runtime(name, "subagent", parent=parent, **options)
    try:
        yield runtime
    finally:
        session.release_runtime(runtime)


def admit_inline(session, tool, args, *, runtime=None):
    """Exercise inline admission without starting a new turn or executing the payload."""
    runtime = runtime or session.main
    event = ToolCallEvent("approval", tool, args, session.tool(tool), runtime.name, runtime.cwd,
                          signal=threading.Event(), origin=runtime.origin)
    return session._before_tool(event) or session._before_tool_execute(event)
