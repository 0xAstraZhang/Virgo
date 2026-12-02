"""Read-only, runtime-scoped diagnostic evidence for the model."""

from __future__ import annotations

import json

from ..agent.types import AgentTool, ToolContext, ToolResult
from ..diagnostics import capture_error, emergency_write
from ..harness.diagnostic_access import SECTIONS, DiagnosticAccess
from ..harness.extensions import ROLES_ALL, ExtensionAPI
from ..i18n import english


def setup(api: ExtensionAPI) -> None:
    def execute(args: dict, ctx: ToolContext) -> ToolResult:
        runtime = api.runtime_for_context(ctx)
        if runtime is None:
            result = {"status": "denied", "message": english("features.diagnostics.runtime")}
        elif not isinstance(getattr(runtime, "diagnostic_access", None), DiagnosticAccess):
            result = {"status": "unavailable", "message": english("features.diagnostics.unavailable")}
        else:
            try:
                result = runtime.diagnostic_access.read(
                    args.get("error_id"), args.get("section", "summary"), args.get("cursor")
                )
            except Exception as error:  # The evidence reader must not recursively diagnose itself.
                emergency_write(capture_error(error, phase="diagnostics.lookup"))
                result = {"status": "unavailable", "message": english("features.diagnostics.failed")}
        # Missing/unavailable evidence is a normal lookup outcome. Turning it into a
        # tool failure would manufacture a new diagnostic for each query miss.
        return ToolResult.text(json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")))

    api.register_tool(
        AgentTool.builtin(
            "diagnostic_get", execute,
            {
                "error_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "section": {"type": "string", "enum": list(SECTIONS)},
                "cursor": {"type": "string", "minLength": 1, "maxLength": 64},
            },
            required=["error_id"],
            additional_properties=False,
            execution_scope="broker",
            side_effect="read",
        ),
        roles=ROLES_ALL,
    )
    api.declare_diagnostic_query_tool("diagnostic_get")
