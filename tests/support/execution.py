"""Broker-only resource tests; never evidence of native isolation."""

import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from virgo.agent.types import ToolContext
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


def request_permission(session, tool, arguments, *, permissions=None, call_id="request"):
    context = ToolContext(call_id, session.cwd, threading.Event(), origin=session.main.origin)
    return session.tool("request_permissions").execute({
        "tool": tool, "arguments": arguments,
        "permissions": permissions or {"write_paths": [arguments["path"]]},
        "reason": "Run this exact operation outside the default boundary",
    }, context)
