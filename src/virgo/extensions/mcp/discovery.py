"""Opt-in model-side discovery over the currently published MCP catalog."""

from __future__ import annotations

import re
import threading
import weakref

from virgo.agent import AgentTool, ToolResult


def _terms(text):
    return frozenset(re.findall(r"[^\W_]+", text.casefold()))


class ToolDiscovery:
    def __init__(self, api):
        self.api = api
        self.catalog = {}
        self.selected = weakref.WeakKeyDictionary()
        self.lock = threading.Lock()
        self.tool = AgentTool(
            "tool_search", "Find MCP tools by server, tool name or description. Each search adds up to five "
            "matching definitions to future requests from this agent while the tools remain available.",
            {
                "type": "object",
                "properties": {"query": {
                    "type": "string", "minLength": 1,
                    "description": "Keywords for the operation or server, or an exact tool name.",
                }},
                "required": ["query"], "additionalProperties": False,
            },
            self.search, side_effect="read", execution_scope="broker",
        )
        api.add_request_preparer("mcp_tool_search", self.prepare)

    def publish(self, entries):
        catalog = {tool.name: (tool, _terms(tool.name), _terms(tool.description)) for tool, _ in entries}
        with self.lock:
            self.catalog = catalog
            for selected in self.selected.values():
                selected.intersection_update(catalog)
        if catalog:
            entries.append((self.tool, ("main", "subagent")))

    def search(self, args, ctx):
        runtime = self.api.runtime_for_context(ctx)
        if runtime is None:
            return ToolResult.error("Missing originating runtime.")
        query = args["query"]
        terms = _terms(query)
        ranked = []
        with self.lock:
            for tool in runtime.tools:
                item = self.catalog.get(tool.name)
                if item is None or item[0] is not tool:
                    continue
                _, name_terms, description_terms = item
                score = 3 * len(terms & name_terms) + len(terms & description_terms)
                if score:
                    ranked.append((tool.name != query, -score, tool.name))
            names = [name for _, _, name in sorted(ranked)[:5]]
            if names:
                self.selected.setdefault(runtime, set()).update(names)
        return ToolResult.text("\n".join(names) or "No matching MCP tools.")

    def prepare(self, runtime, context, _model):
        with self.lock:
            selected = self.selected.get(runtime, ())
            context.tools = [tool for tool in context.tools if tool.name not in self.catalog or tool.name in selected]
