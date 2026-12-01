"""Search and page through visible text on the calling main agent's branch."""

import json

from ..agent.types import AgentTool, ToolResult


def install_history_tools(session):
    def messages(ctx, roles, *, tool_name=None, entry_id=None):
        for entry in reversed(ctx.origin.root.entries()):
            if entry["type"] != "message" or (entry_id is not None and entry["id"] != entry_id):
                continue
            message = entry["message"]
            role = message["role"]
            if role not in roles or (tool_name is not None and message.get("tool_name") != tool_name):
                continue
            text = message["content"]
            if isinstance(text, list):
                separator = {"user": "\n", "assistant": "", "toolResult": "\n"}[role]
                text = separator.join(block["text"] for block in text if block["type"] == "text")
            if not text:
                continue
            fields = {"id": entry["id"], "role": role}
            if role == "toolResult":
                fields.update(tool_name=message["tool_name"], tool_call_id=message["tool_call_id"])
                details = message.get("details")
                if isinstance(details, dict) and isinstance(details.get("output_id"), str):
                    fields["output_id"] = details["output_id"]
            yield fields, text

    def search(args, ctx):
        if session.runtime_for_context(ctx) is None or ctx.agent != "main":
            return ToolResult.error("History requires the originating main conversation.")
        query = args["query"]
        matches = []
        tool_name = args.get("tool_name")
        scope = args.get("scope", "tool_results" if tool_name else "conversation")
        if tool_name and scope == "conversation":
            return ToolResult.error("tool_name applies only to tool result searches.")
        roles = {"toolResult"} if scope == "tool_results" else {"user", "assistant"}
        for fields, text in messages(ctx, roles, tool_name=tool_name):
            pos = text.find(query)
            if pos >= 0:
                start = max(0, pos - 80)
                matches.append({**fields, "excerpt": text[start:start + 320]})
                if len(matches) == 10:
                    break
        return ToolResult.text(json.dumps(matches, ensure_ascii=False))

    def read(args, ctx):
        if session.runtime_for_context(ctx) is None or ctx.agent != "main":
            return ToolResult.error("History requires the originating main conversation.")
        offset = args.get("offset", 0)
        for fields, text in messages(ctx, {"user", "assistant", "toolResult"}, entry_id=args["id"]):
            end = offset + 8192
            return ToolResult.text(json.dumps({
                **fields, "text": text[offset:end], "next_offset": end if end < len(text) else None,
            }, ensure_ascii=False))
        return ToolResult.error("Message unavailable on this branch.")

    for name, execute, fields, required in (
        ("history_search", search, {
            "query": {"type": "string", "minLength": 1},
            "scope": {"type": "string", "enum": ["conversation", "tool_results"]},
            "tool_name": {"type": "string", "minLength": 1},
        }, "query"),
        ("history_read", read, {"id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}}, "id"),
    ):
        session.register_tool(AgentTool.builtin(
            name, execute, fields, required=[required], additional_properties=False,
            side_effect="read", execution_scope="broker",
        ), owner="core")
