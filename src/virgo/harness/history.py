"""Read visible conversation text from the calling main agent's branch."""

import json

from ..agent.types import AgentTool, ToolResult


def install_history_tools(session):
    def messages(ctx):
        for entry in reversed(ctx.origin.root.entries()):
            if entry["type"] != "message":
                continue
            message = entry["message"]
            if message["role"] in {"user", "assistant"}:
                text = message["content"]
                if isinstance(text, list):
                    separator = "\n" if message["role"] == "user" else ""
                    text = separator.join(block["text"] for block in text if block["type"] == "text")
                if text:
                    yield entry["id"], message["role"], text

    def search(args, ctx):
        if session.runtime_for_context(ctx) is None or ctx.agent != "main":
            return ToolResult.error("History requires the originating main conversation.")
        query = args["query"]
        matches = []
        for entry_id, role, text in messages(ctx):
            pos = text.find(query)
            if pos >= 0:
                start = max(0, pos - 80)
                matches.append({"id": entry_id, "role": role, "excerpt": text[start:start + 320]})
                if len(matches) == 10:
                    break
        return ToolResult.text(json.dumps(matches, ensure_ascii=False))

    def read(args, ctx):
        if session.runtime_for_context(ctx) is None or ctx.agent != "main":
            return ToolResult.error("History requires the originating main conversation.")
        offset = args.get("offset", 0)
        for entry_id, role, text in messages(ctx):
            if entry_id == args["id"]:
                end = offset + 8192
                return ToolResult.text(json.dumps({
                    "id": entry_id, "role": role, "text": text[offset:end],
                    "next_offset": end if end < len(text) else None,
                }, ensure_ascii=False))
        return ToolResult.error("Message unavailable on this branch.")

    for name, execute, fields, required in (
        ("history_search", search, {"query": {"type": "string", "minLength": 1}}, "query"),
        ("history_read", read, {"id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}}, "id"),
    ):
        session.register_tool(AgentTool.builtin(
            name, execute, fields, required=[required], additional_properties=False,
            side_effect="read", execution_scope="broker",
        ), owner="core")
