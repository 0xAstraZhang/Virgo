"""Core broker-only model tools registered directly by AgentSession."""

from __future__ import annotations

import json

from ..agent.types import AgentTool, ToolResult
from ..i18n import english
from ..tools.current_time import make_current_time_tool
from .history import install_history_tools


def install_core_tools(session) -> None:
    """Register core non-file, non-shell model tools under the 'core' owner."""
    session.register_tool(make_current_time_tool(), roles=("main", "subagent"), owner="core")
    install_history_tools(session)

    def compact_context(args, _ctx):
        # The successful result registers the request in its own conversation journal.
        return ToolResult.text("Context compaction request registered.", details={"compaction_request": args})

    session.register_tool(
        AgentTool.builtin(
            "compact_context", compact_context, {"focus": {"type": "string"}},
            additional_properties=False, side_effect="read", execution_scope="broker",
        ),
        roles=("main", "subagent"), owner="core",
    )

    def session_info(_args, ctx):
        runtime = session.runtime_for_context(ctx)
        if runtime is None or runtime.role != "main" or runtime.store is None:
            return ToolResult.error(english("tools.session_info.unavailable"))
        store = runtime.store
        window = runtime.model.context_window
        window = window if window and window > 0 else None
        info = {
            "session_id": store.id,
            "transcript_path": str(store.path) if store.path else None,
            "context_window": window,
            "estimated_remaining_tokens": max(0, window - runtime.context_tokens()) if window else None,
        }
        return ToolResult.text(json.dumps(info, ensure_ascii=False))

    session.register_tool(
        AgentTool.builtin(
            "session_info",
            session_info,
            {},
            additional_properties=False,
            side_effect="read",
            execution_scope="broker",
        ),
        owner="core",
    )
