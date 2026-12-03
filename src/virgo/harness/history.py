"""Search and page through visible text on the caller's branch or an owned sub-agent's history."""

from __future__ import annotations

import json
import re
from itertools import groupby

from ..agent.types import AgentTool, ToolResult
from ..tools.output import MAX_BYTES, output_ids

_DEFAULT_LIMIT = 10
_MAX_LIMIT = 50
_READ_CHARS = 8192
_ROLES = {
    "conversation": {"user", "assistant"},
    "tool_results": {"toolResult"},
    "tool_calls": {"assistant"},
    None: {"user", "assistant", "toolResult"},
}
_SCOPES = [scope for scope in _ROLES if scope is not None]


def _history_json(value) -> str:
    text = json.dumps(value, ensure_ascii=False)
    if text.isascii():
        return text
    # Preserve lone surrogates from recorded JSON and avoid raw preview line breaks inside strings.
    text = text.encode("utf-8", errors="backslashreplace").decode("utf-8")
    return text.replace("\x85", r"\u0085").replace("\u2028", r"\u2028").replace("\u2029", r"\u2029")


def _matches(spans, needle, ignore_case):
    pattern = re.compile(re.escape(needle))
    for offset, text in spans:
        folded = text.casefold() if ignore_case else text
        source = folded_start = 0
        for match in pattern.finditer(folded):
            pos = match.start()
            if len(folded) != len(text):
                while source < len(text) and folded_start + len(text[source].casefold()) <= pos:
                    folded_start += len(text[source].casefold())
                    source += 1
                pos = source
            yield offset, text, pos


def _call_spans(content, tool_name, omit_lookups):
    """Keep adjacent searchable calls together with their offset in the full JSON lines."""
    def included(block):
        name = block["name"]
        return ((tool_name is None or name == tool_name)
                and not (omit_lookups and name in ("history_search", "history_read")))

    offset = 0
    calls = [block for block in content if block["type"] == "tool_call"]
    # Only calls preceding an included call contribute to a searchable offset.
    while calls and not included(calls[-1]):
        calls.pop()
    for visible, group in groupby(calls, key=included):
        text = "\n".join(
            json.dumps({"id": call["id"], "name": call["name"], "arguments": call["arguments"]}, ensure_ascii=False)
            for call in group
        )
        if visible:
            yield offset, text
        offset += len(text) + 1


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
                spans = list(_call_spans(content, tool_name, omit_lookups))
                if spans:
                    yield {**fields, "scope": scope}, spans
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
            yield fields, [(0, text)]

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
        page_bytes = len('{"matches": []}')
        skipped = 0
        tool_name = args.get("tool_name")
        scope = args.get("scope", "tool_results" if tool_name else "conversation")
        if tool_name and scope == "conversation":
            return ToolResult.error("tool_name applies to tool_calls or tool_results.")
        match_index = args.get("match_index")
        if match_index is not None and not args.get("before_id"):
            return ToolResult.error("match_index requires the corresponding before_id.")
        if before := args.get("before_id"):
            if offset:
                return ToolResult.error("Use before_id without offset to continue a history search.")
            index = next((i for i, entry in enumerate(entries) if entry["id"] == before), None)
            if index is None:
                return ToolResult.error("before_id is unavailable on this branch. Start a new history_search.")
            entries = entries[:index + int(match_index is not None)]
        for fields, spans in messages(entries, scope, tool_name=tool_name, omit_lookups=tool_name is None):
            for number, (base, text, pos) in enumerate(_matches(spans, needle, ignore_case)):
                if fields["id"] == before and match_index is not None and number < match_index:
                    continue
                if skipped < offset:
                    skipped += 1
                    continue
                start = max(0, pos - 80)
                excerpt = text[start:start + 320]
                hit = {**fields, "match_offset": base + pos, "excerpt": excerpt}
                if base + start + len(excerpt) > _READ_CHARS:
                    hit["read_offset"] = base + start
                width = len(_history_json(hit).encode()) + (2 if matches else 0)
                cursor = {"next_before_id": fields["id"], "next_match_index": number}
                if matches and (len(matches) == limit or page_bytes + width + len(_history_json(cursor).encode()) + 4 > MAX_BYTES):
                    if number == 0:
                        cursor = {"next_before_id": matches[-1]["id"]}
                    return ToolResult.text(_history_json({"matches": matches, **cursor}))
                matches.append(hit)
                page_bytes += width
        return ToolResult.text(_history_json({"matches": matches}))

    def read(args, ctx):
        entries = conversation(ctx, args.get("agent_id"))
        if isinstance(entries, ToolResult):
            return entries
        offset = args.get("offset", 0)
        tool_calls = args.get("scope") is None and next(messages(entries, "tool_calls", entry_id=args["id"]), None)
        for fields, spans in messages(entries, args.get("scope"), entry_id=args["id"]):
            (_, text), = spans  # An unfiltered read always covers the entire entry.
            if offset > len(text):
                return ToolResult.error(f"Character offset {offset} exceeds total_chars={len(text)}.")
            end = offset + _READ_CHARS
            return ToolResult.text(
                _history_json(
                    {
                        **fields,
                        **({"tool_calls_scope": "Use scope=tool_calls to read the recorded calls."} if tool_calls else {}),
                        "text": text[offset:end], "total_chars": len(text),
                        "next_offset": end if end < len(text) else None,
                    },
                )
            )
        if tool_calls or args.get("scope") == "conversation" and any(messages(entries, "tool_calls", entry_id=args["id"])):
            return ToolResult.error('This entry contains tool calls. Read it with scope="tool_calls".')
        return ToolResult.error("Message unavailable on this branch.")

    for name, execute, fields, required in (
        (
            "history_search",
            search,
            {
                "query": {"type": "string", "minLength": 1},
                "match_index": {"type": "integer", "minimum": 0},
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
            {"id": {"type": "string", "minLength": 1}, "offset": {"type": "integer", "minimum": 0},
             "scope": {"type": "string", "enum": _SCOPES}},
            "id",
        ),
    ):
        variants = []
        for role in ("main", "subagent"):
            properties = dict(fields)
            if role == "main":
                properties["agent_id"] = {"type": "string", "minLength": 1}
            variants.append((AgentTool.builtin(name, execute, properties, required=[required],
                                               additional_properties=False, side_effect="read",
                                               execution_scope="broker"), (role,)))
        session.replace_tools(name, variants, owner="core")
