"""Core broker-only model tools registered directly by AgentSession."""

from __future__ import annotations

from ..agent.types import AgentTool, ToolResult


def install_core_tools(session) -> None:
    """Register core non-file, non-shell model tools under the 'core' owner."""
    def compact_context(args, ctx):
        runtime = session.runtime_for_context(ctx)
        if not session.settings.get("compaction.enabled", True) or runtime is None or not runtime.compaction:
            return ToolResult.error("Context compaction is disabled for this conversation.")
        # The successful result registers the request in its own conversation journal.
        return ToolResult.text("Context compaction request registered.", details={"compaction_request": args})

    session.register_tool(
        AgentTool.builtin(
            "compact_context", compact_context, {"focus": {"type": "string"}},
            additional_properties=False, side_effect="read", execution_scope="broker",
        ),
        roles=("main", "subagent"), owner="core",
    )
