"""Agent-level types: tools, tool results, events, loop configuration."""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..ai.stream import EventStream, StreamEvent
from ..ai.types import AssistantMessage, ImageContent, TextContent, ToolCall, ToolResultMessage, ToolSpec
from ..i18n.locales.en.tools import MESSAGES as ENGLISH_TOOL_TEXT


@dataclass
class ToolResult:
    content: list  # TextContent / ImageContent: what the model sees
    details: Any = None  # UI / state only, never sent to the model
    is_error: bool = False
    terminate: bool = False
    _budgeted_blocks: tuple | None = field(default=None, init=False, repr=False, compare=False)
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
    origin: Any = None  # Bound task/runtime source, never the currently selected chat.
    dispatch_event: ToolCallEvent | None = field(default=None, kw_only=True, repr=False, compare=False)
    # Scratch state for tools cooperating within this model response's single dispatch batch.
    batch: dict | None = field(default=None, kw_only=True, repr=False, compare=False)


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
    batch_path: Callable[[dict, Path], Path] | None = field(default=None, kw_only=True)
    batch_write_target: Callable[[ToolCallEvent, Path], Path | None] | None = field(default=None, kw_only=True)
    # Calls sharing this key are ordered when either writes (e.g. tools on one MCP server).
    batch_group: Callable[[dict], str] | None = field(default=None, kw_only=True)
    risk_input: Callable[[dict, Any], tuple[str, str, Path | None]] | None = field(default=None, kw_only=True)
    prerequisite_for: str | None = field(default=None, kw_only=True)
    sequential: bool = False  # run alone between the preceding and following calls
    prepare_arguments: Callable[[dict], dict] | None = None
    config_fingerprint: str | None = field(default=None, kw_only=True)
    requires_interactive_ui: bool = field(default=False, kw_only=True)

    # Structural match order predates the keyword-only execution scope.
    __match_args__ = ("name", "description", "parameters", "execute", "label", "side_effect",
                      "execution_scope", "sequential", "prepare_arguments")

    def __post_init__(self):
        if self.side_effect not in {"read", "write"}:
            raise ValueError("AgentTool.side_effect must be 'read' or 'write'")
        if self.execution_scope not in EXECUTION_SCOPES:
            raise ValueError(f"AgentTool.execution_scope must be one of {sorted(EXECUTION_SCOPES)}")

    @classmethod
    def builtin(
        cls, name: str, execute: Callable[[dict, ToolContext], ToolResult | str], properties: dict,
        *, required=(), additional_properties: bool | None = None, **options,
    ) -> AgentTool:
        """Attach canonical English text to a built-in tool's fresh parameter declarations."""
        prefix = f"tools.{name}"

        def describe(schema: dict, path: str, *, annotate=True) -> None:
            key = f"{path}.description"
            if annotate and key in ENGLISH_TOOL_TEXT:
                # An explicit placeholder keeps descriptions in their original wire order.
                schema["description"] = ENGLISH_TOOL_TEXT[key]
            for field_name, child in schema.get("properties", {}).items():
                describe(child, f"{path}.properties.{field_name}")
            for branch in schema.get("anyOf", []):
                describe(branch, path, annotate=False)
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
        return cls(name=name, parameters=params, execute=execute, **options)

    @property
    def read_only(self) -> bool:
        return self.side_effect == "read"

    def spec(self) -> ToolSpec:
        """Give request preparers their own copy of the declared schema."""
        description = self.description if self.description.strip() else (
            f"Call {self.name} using its declared parameters. The extension supplied no usage description."
        )
        return ToolSpec(self.name, description, copy.deepcopy(self.parameters))


@dataclass
class RequestTools:
    """Keep the advertised schemas and their original implementations.

    The catalog retains scheduling metadata for hidden or withdrawn prerequisites.
    """

    catalog: dict[str, AgentTool] = field(default_factory=dict)
    schemas: dict[str, dict] = field(default_factory=dict)
    withdrawn: set[str] = field(default_factory=set)

    def for_dispatch(self, current_tools: list[AgentTool]) -> RequestTools:
        current = {t.name: t for t in current_tools}
        withdrawn = {name for name in self.schemas if current.get(name) is not self.catalog.get(name)}
        return replace(self, withdrawn=withdrawn)


class AgentStream(EventStream):
    """Resolve the responding attempt's tool declarations once at batch admission."""

    def __init__(self, events: Iterator[StreamEvent], fallback: AssistantMessage,
                 request_tools: Callable[[], RequestTools]):
        super().__init__(events, fallback)
        self.request_tools = request_tools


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
    request_schemas: dict = field(default_factory=dict, kw_only=True)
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

    def tool_snapshot(self, specs: list[ToolSpec] | None = None) -> RequestTools:
        """Custom streams without declarations use the configured tool set."""
        catalog = {t.name: t for t in self.tools}
        schemas = ({s.name: s.parameters for s in specs} if specs is not None else
                   {name: self.request_schemas.get(name, tool.parameters) for name, tool in catalog.items()})
        return RequestTools(catalog, copy.deepcopy(schemas))


def image_result(data: str, mime: str, note: str = "") -> ToolResult:
    content: list = [TextContent(note)] if note else []
    content.append(ImageContent(data, mime))
    return ToolResult(content)
