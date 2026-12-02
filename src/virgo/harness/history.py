"""Search and page through visible text on the caller's branch or an owned sub-agent's history."""

from __future__ import annotations

import json

from ..agent.types import AgentTool, ToolResult
from ..tools.output import output_ids

_DEFAULT_LIMIT = 10
_MAX_LIMIT = 50
_ROLES = {
    "conversation": {"user", "assistant"},
    "tool_results": {"toolResult"},
    "tool_calls": {"assistant"},
    None: {"user", "assistant", "toolResult"},
}
_SCOPES = [scope for scope in _ROLES if scope is not None]


def install_history_tools(session):
    def conversation(ctx, agent_id):
        runtime = session.runtime_for_context(ctx)
        if runtime is None:
            return ToolResult.error("History requires the originating conversation.")
        if runtime.role == "subagent":
            if agent_id not in (None, runtime.name):
                return ToolResult.error("A sub-agent can only read its own history. Omit agent_id.")
            if runtime.store is None:
                return ToolResult.error("This sub-agent has no retained conversation history.")
            return runtime.store.branch_snapshot()
        if runtime.role != "main":
            return ToolResult.error("History is unavailable for this runtime.")
        if agent_id is None or agent_id == runtime.name:
            return runtime.origin.root.entries()
        child = session.subagent_store_for(runtime.origin.root).get(agent_id)
        if child is None:
            return ToolResult.error("Unknown agent_id in this conversation. Use agent_list to find its children.")
        return child.store.branch_snapshot()

    def messages(entries, scope, *, tool_name=None, entry_id=None, omit_lookups=False):
        for entry in reversed(entries):
            if entry["type"] != "message" or (entry_id is not None and entry["id"] != entry_id):
                continue
            message = entry["message"]
            role = message["role"]
            if role not in _ROLES[scope]:
                continue
            fields = {"id": entry["id"], "role": role}
            content = message.get("content", [])
            if scope == "tool_calls":
                calls = [
                    json.dumps({"id": block["id"], "name": block["name"], "arguments": block["arguments"]},
                               ensure_ascii=False)
                    for block in content if block["type"] == "tool_call"
                    and (tool_name is None or block["name"] == tool_name)
                    and not (omit_lookups and block["name"] in ("history_search", "history_read"))
                ]
                if calls:
                    yield {**fields, "scope": scope}, "\n".join(calls)
                continue
            if omit_lookups and message.get("tool_name") in ("history_search", "history_read"):
                continue
            if tool_name is not None and message.get("tool_name") != tool_name:
                continue
            text = content
            if isinstance(text, list):
                separator = {"user": "\n", "assistant": "", "toolResult": "\n"}[role]
                text = separator.join(block["text"] for block in text if block["type"] == "text")
            if not text:
                continue
            if role == "toolResult":
                fields.update(tool_name=message["tool_name"], tool_call_id=message["tool_call_id"],
                              is_error=message.get("is_error"))
                identifiers = output_ids(message.get("details"))
                if identifiers:
                    fields["output_id"] = identifiers[0]
                    if len(identifiers) > 1:
                        fields["output_ids"] = identifiers
            yield fields, text

    def search(args, ctx):
        entries = conversation(ctx, args.get("agent_id"))
        if isinstance(entries, ToolResult):
            return entries
        query = args["query"]
        ignore_case = bool(args.get("ignore_case"))
        needle = query.casefold() if ignore_case else query
        offset = max(0, int(args.get("offset") or 0))
        limit = max(1, min(int(args.get("limit") or _DEFAULT_LIMIT), _MAX_LIMIT))
        matches = []
        skipped = 0
        tool_name = args.get("tool_name")
        scope = args.get("scope", "tool_results" if tool_name else "conversation")
        if tool_name and scope == "conversation":
            return ToolResult.error("tool_name applies to tool_calls or tool_results.")
        if before := args.get("before_id"):
            if offset:
                return ToolResult.error("Use before_id without offset to continue a history search.")
            index = next((i for i, entry in enumerate(entries) if entry["id"] == before), None)
            if index is None:
                return ToolResult.error("before_id is unavailable on this branch. Start a new history_search.")
            entries = entries[:index]
        for fields, text in messages(entries, scope, tool_name=tool_name, omit_lookups=tool_name is None):
            haystack = text.casefold() if ignore_case else text
            pos = haystack.find(needle)
            if pos >= 0:
                if skipped < offset:
                    skipped += 1
                    continue
                if len(matches) == limit:
                    matches[-1]["next_before_id"] = matches[-1]["id"]
                    break
                start = max(0, pos - 80)
                matches.append({**fields, "excerpt": text[start : start + 320]})
        return ToolResult.text(json.dumps(matches, ensure_ascii=False))

    def read(args, ctx):
        entries = conversation(ctx, args.get("agent_id"))
        if isinstance(entries, ToolResult):
            return entries
        offset = args.get("offset", 0)
        for fields, text in messages(entries, args.get("scope"), entry_id=args["id"]):
            end = offset + 8192
            return ToolResult.text(
                json.dumps(
                    {
                        **fields,
                        "text": text[offset:end],
                        "next_offset": end if end < len(text) else None,
                    },
                    ensure_ascii=False,
                )
            )
        return ToolResult.error("Message unavailable on this branch.")

    for name, execute, fields, required in (
        (
            "history_search",
            search,
            {
                "query": {"type": "string", "minLength": 1},
                "before_id": {"type": "string", "minLength": 1},
                "scope": {"type": "string", "enum": _SCOPES},
                "tool_name": {"type": "string", "minLength": 1},
                "ignore_case": {"type": "boolean"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_LIMIT},
            },
            "query",
        ),
        (
            "history_read",
            read,
            {"id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0},
             "scope": {"type": "string", "enum": _SCOPES}},
            "id",
        ),
    ):
        session.register_tool(
            AgentTool.builtin(
                name,
                execute,
                {**fields, "agent_id": {"type": "string", "minLength": 1}},
                required=[required],
                additional_properties=False,
                side_effect="read",
                execution_scope="broker",
            ),
            roles=("main", "subagent"), owner="core",
        )
