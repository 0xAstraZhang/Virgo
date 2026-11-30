"""Agent-level types: tools, tool results, events, loop configuration."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..ai.stream import EventStream, StreamEvent
from ..ai.types import ImageContent, TextContent, ToolCall, ToolResultMessage, ToolSpec
from ..i18n import Translator, localize_tool
from ..i18n.locales.en.tools import MESSAGES as ENGLISH_TOOL_TEXT


@dataclass
class ToolResult:
    content: list  # TextContent / ImageContent: what the model sees
    details: Any = None  # UI / state only, never sent to the model
    is_error: bool = False
    terminate: bool = False
    error_kind: str | None = field(default=None, kw_only=True)  # "fatal" | "blocked" | None

    @staticmethod
    def text(text: str, details: Any = None, **kw) -> ToolResult:
        return ToolResult([TextContent(text)], details=details, **kw)

    @staticmethod
    def error(text: str, details: Any = None, *, error_kind: str | None = None) -> ToolResult:
        return ToolResult([TextContent(text)], details=details, is_error=True, error_kind=error_kind)

    def as_text(self) -> str:
        return "\n".join(b.text for b in self.content if isinstance(b, TextContent))


@dataclass
class ToolContext:
    call_id: str
    cwd: Path
    signal: threading.Event
    agent: str = "main"
    on_update: Callable[[str], None] | None = None
    origin: Any = None  # Bound task/runtime source, never the currently selected chat.
    translator: Translator | None = field(default=None, kw_only=True)
    dispatch_event: ToolCallEvent | None = field(default=None, kw_only=True, repr=False, compare=False)

    def t(self, key: str, /, **values: object) -> str:
        return (self.translator or Translator())(key, **values)


EXECUTION_SCOPES = frozenset({"file", "process", "web", "broker", "delegate", "external"})


@dataclass
class AgentTool:
    name: str
    description: str
    parameters: dict
    execute: Callable[[dict, ToolContext], ToolResult | str]
    label: str = ""
    side_effect: str = "write"  # "read" or "write"; separate from the run permission
    execution_scope: str = field(default="external", kw_only=True)  # trusted adapter contract, never inferred from command text
    sequential: bool = False  # force the whole batch to run sequentially
    prepare_arguments: Callable[[dict], dict] | None = None
    i18n_key: str = field(default="", kw_only=True)
    i18n_values: dict | Callable[[Translator], dict] | None = field(default=None, kw_only=True)
    config_fingerprint: str | None = field(default=None, kw_only=True)

    # Structural match order predates the keyword-only execution scope.
    __match_args__ = ("name", "description", "parameters", "execute", "label", "side_effect",
                      "execution_scope", "sequential", "prepare_arguments")

    def __post_init__(self):
        if self.side_effect not in {"read", "write"}:
            raise ValueError("AgentTool.side_effect must be 'read' or 'write'")
        if self.execution_scope not in EXECUTION_SCOPES:
            raise ValueError(f"AgentTool.execution_scope must be one of {sorted(EXECUTION_SCOPES)}")
        if self.i18n_values is None:
            self.i18n_values = {}

    @classmethod
    def builtin(
        cls, name: str, execute: Callable[[dict, ToolContext], ToolResult | str], properties: dict,
        *, required=(), additional_properties: bool | None = None, **options,
    ) -> AgentTool:
        """Attach canonical English text to a built-in tool's fresh parameter declarations."""
        prefix = f"tools.{name}"

        def describe(schema: dict, path: str) -> None:
            key = f"{path}.description"
            if key in ENGLISH_TOOL_TEXT:
                # An explicit placeholder keeps descriptions in their original wire order.
                schema["description"] = ENGLISH_TOOL_TEXT[key]
            for field_name, child in schema.get("properties", {}).items():
                describe(child, f"{path}.properties.{field_name}")
            if "items" in schema:
                describe(schema["items"], f"{path}.items")

        params = {"type": "object", "properties": properties}
        describe(params, f"{prefix}.parameters")
        if required:
            params["required"] = list(required)
        if additional_properties is not None:
            params["additionalProperties"] = additional_properties
        options.setdefault("description", ENGLISH_TOOL_TEXT[f"{prefix}.description"])
        options.setdefault("label", ENGLISH_TOOL_TEXT[f"{prefix}.label"])
        return cls(name=name, parameters=params, execute=execute, i18n_key=prefix, **options)

    @property
    def read_only(self) -> bool:
        return self.side_effect == "read"

    def spec(self, translator: Translator | None = None) -> ToolSpec:
        tool = localize_tool(self, translator) if translator is not None else self
        return ToolSpec(tool.name, tool.description, tool.parameters)


@dataclass
class ToolCallEvent:
    call_id: str
    tool_name: str
    args: dict  # handlers may mutate in place
    tool: AgentTool | None
    agent: str
    cwd: Path
    signal: threading.Event | None = None
    origin: Any = None


@dataclass
class Block:
    reason: str
    details: dict | None = None


@dataclass
class Continue:
    """Returned from a stop hook to keep the agent going with an extra user message."""

    text: str


@dataclass
class AgentEvent:
    type: str
    agent: str = "main"
    message: Any = None
    stream_event: StreamEvent | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    args: dict | None = None
    result: ToolResult | None = None
    is_error: bool = False
    tool_results: list = field(default_factory=list)

    def tool_result_message(self) -> ToolResultMessage:
        """The observed result, before projection into the model's history."""
        return ToolResultMessage(
            self.tool_call_id or "", self.tool_name or "tool",
            self.result.content if self.result is not None else [],
            details=self.result.details if self.result is not None else None, is_error=self.is_error,
        )


@dataclass
class AgentConfig:
    tools: list[AgentTool]
    call_model: Callable[[list, threading.Event], EventStream]
    name: str = "main"
    cwd: Path = field(default_factory=Path.cwd)
    before_tool_call: Callable[[ToolCallEvent], Block | None] | None = None
    after_tool_call: Callable[[ToolCallEvent, ToolResult], ToolResult | None] | None = None
    should_stop: Callable[[list], Continue | None] | None = None
    max_turns: int | None = None
    max_parallel: int = 8
    before_tool_execute: Callable[[ToolCallEvent], Block | None] | None = None
    can_run: Callable[[], bool] | None = None
    on_error: Callable[[dict], None] | None = None
    # Pure, optional view applied once before a result enters model history.
    project_tool_result: Callable[[ToolCall, ToolResult], list] | None = None
    # Optional upper-layer classifier mapping a returned error ToolResult to a diagnostic kind ("fatal" | "blocked" | None).
    classify_tool_error: Callable[[ToolResult, str | None], str | None] | None = None
    translator: Translator | None = field(default=None, kw_only=True)

    def t(self, key: str, /, **values: object) -> str:
        return (self.translator or Translator())(key, **values)


def image_result(data: str, mime: str, note: str = "") -> ToolResult:
    content: list = [TextContent(note)] if note else []
    content.append(ImageContent(data, mime))
    return ToolResult(content)
