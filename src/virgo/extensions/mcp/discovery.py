"""Opt-in model-side discovery over the currently published MCP catalog."""

from __future__ import annotations

import re
import threading
import weakref

from virgo.agent import AgentTool, ToolResult


def _terms(text):
    # Keep joined spellings searchable by substring as well as by identifier words.
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return frozenset(re.findall(r"[^\W_]+", words.casefold()) + re.findall(r"[^\W_]+", text.casefold()))


class ToolDiscovery:
    def __init__(self, api):
        self.api = api
        self.catalog = {}
        # A runtime can still hold a retired object when preparation overlaps publication.
        # AgentTool is unhashable, so track the live objects by identity with weak values.
        self.published = weakref.WeakValueDictionary()
        self.selected = weakref.WeakKeyDictionary()
        self.lock = threading.Lock()
        self.tool = AgentTool(
            "tool_search", "Find MCP tools by server, tool name or description. Each search adds up to five "
            "matching definitions to future requests from this agent. The latest 20 distinct selections are retained.",
            {
                "type": "object",
                "properties": {"query": {
                    "type": "string", "minLength": 1,
                    "description": "Keywords for the operation or server, or an exact tool name.",
                }, "offset": {"type": "integer", "minimum": 0, "description": "Pass next_offset for more matches."}},
                "required": ["query"], "additionalProperties": False,
            },
            self.search, side_effect="read", execution_scope="broker",
        )
        api.add_request_preparer("mcp_tool_search", self.prepare)

    def publish(self, entries, servers):
        catalog = {tool.name: (tool, servers[tool.name], _terms(tool.name) | _terms(servers[tool.name]),
                               _terms(tool.description)) for tool, _ in entries}
        with self.lock:
            self.published.update((id(tool), tool) for tool, _ in entries)
            self.catalog = catalog
            for selected in self.selected.values():
                for name in selected.keys() - catalog.keys():
                    del selected[name]
        if catalog:
            entries.append((self.tool, ("main", "subagent")))

    def search(self, args, ctx):
        runtime = self.api.runtime_for_context(ctx)
        if runtime is None:
            return ToolResult.error("Missing originating runtime.")
        query = args["query"]
        terms = _terms(query)
        def score_terms(words):
            return sum(2 if term in words else int(any(term in word for word in words)) for term in terms)

        ranked = []
        servers = set()
        offset = args.get("offset", 0)
        with self.lock:
            for tool in runtime.tools:
                item = self.catalog.get(tool.name)
                if item is None or item[0] is not tool:
                    continue
                _, server, name_terms, description_terms = item
                servers.add(server)
                score = 3 * score_terms(name_terms) + score_terms(description_terms)
                if score:
                    ranked.append((tool.name != query, -score, tool.name))
            names = [name for _, _, name in sorted(ranked)[offset:offset + 5]]
            if names:
                selected = self.selected.setdefault(runtime, {})
                for name in names:
                    selected.pop(name, None)
                    selected[name] = None
                while len(selected) > 20:
                    del selected[next(iter(selected))]
        message = "\n".join(names) or ("Offset is past the last match." if ranked else "No matching MCP tools.")
        message += f"\nTotal matches: {len(ranked)}."
        if offset + len(names) < len(ranked):
            message += f" next_offset={offset + len(names)}"
        if not names:
            message += " Available servers: " + ", ".join(sorted(servers))
        return ToolResult.text(message)

    def prepare(self, runtime, context, _model):
        with self.lock:
            selected = self.selected.get(runtime, ())
            hidden = {tool.name for tool in runtime.tools if self.published.get(id(tool)) is tool
                      and (tool.name not in selected or self.catalog[tool.name][0] is not tool)}
            if not self.catalog and any(tool is self.tool for tool in runtime.tools):
                hidden.add(self.tool.name)
            context.tools = [tool for tool in context.tools if tool.name not in hidden]
