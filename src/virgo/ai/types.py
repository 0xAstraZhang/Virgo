"""Provider-neutral message model."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any, Literal

# ---------------------------------------------------------------------------
# Content blocks
# ---------------------------------------------------------------------------


class _StreamedString:
    """A required dataclass field whose public value is always the current string."""

    def __set_name__(self, cls, name):
        cls._stream_field = name

    def __get__(self, block, owner=None):
        if block is None:
            # Dataclasses query the descriptor on the class to discover a default.
            raise AttributeError("required field")
        state = vars(block)
        prefix = state[block._stream_field]
        if block._pending is not None:
            prefix += block._pending.getvalue()
            state[block._stream_field] = prefix
            block._pending = None
        return prefix

    def __set__(self, block, value):
        vars(block)[block._stream_field] = value
        block._pending = None


class _StreamedContent:
    _stream_field: str
    # Buffer only the deltas received since the public field was last read or assigned.
    _pending: StringIO | None = None

    def _append(self, delta: str) -> None:
        pending = self._pending
        if pending is None:
            self._pending = pending = StringIO()
        pending.write(delta)

    def __getstate__(self):
        # A copied block owns its prefix even if the original stream continues.
        getattr(self, self._stream_field)
        return vars(self)


@dataclass
class TextContent(_StreamedContent):
    text: str = _StreamedString()
    type: Literal["text"] = "text"
    citations: list[dict] = field(default_factory=list)
    native: dict | None = None  # original annotated message for same-provider replay

    append_text = _StreamedContent._append

    def text_length(self) -> int:
        pending = self._pending
        return len(vars(self)["text"]) + (pending.tell() if pending is not None else 0)


@dataclass
class ThinkingContent(_StreamedContent):
    thinking: str = _StreamedString()
    signature: str | None = None
    redacted: bool = False  # Anthropic redacted_thinking: payload lives in `signature`
    type: Literal["thinking"] = "thinking"

    append_thinking = _StreamedContent._append


@dataclass
class ImageContent:
    data: str  # base64
    mime_type: str
    type: Literal["image"] = "image"


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    type: Literal["tool_call"] = "tool_call"


@dataclass
class RawContent:
    """A provider-specific block that must be echoed back verbatim (e.g. Anthropic `fallback`)."""

    api: str
    data: dict
    type: Literal["raw"] = "raw"


Content = TextContent | ThinkingContent | ImageContent | ToolCall | RawContent

_BLOCKS = {
    "text": TextContent,
    "thinking": ThinkingContent,
    "image": ImageContent,
    "tool_call": ToolCall,
    "raw": RawContent,
}


def block_from_dict(d: dict) -> Content:
    cls = _BLOCKS[d["type"]]
    return cls(**{k: v for k, v in d.items() if k != "type"})


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


@dataclass
class Usage:
    # Providers normalize input into disjoint uncached, cache-read and cache-write counts.
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @property
    def input_total(self) -> int:
        return self.input + self.cache_read + self.cache_write

    @property
    def cache_hit_rate(self) -> float:
        return self.cache_read / self.input_total if self.input_total else 0.0

    @property
    def total(self) -> int:
        return self.input_total + self.output


@dataclass
class UserMessage:
    content: str | list
    kind: str | None = None  # internal tag: "summary", "notification", ... (never sent)
    timestamp: float = field(default_factory=time.time)
    role: Literal["user"] = "user"

    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "\n".join(b.text for b in self.content if isinstance(b, TextContent))


@dataclass
class AssistantMessage:
    content: list = field(default_factory=list)
    api: str = ""
    provider: str = ""
    model: str = ""
    usage: Usage = field(default_factory=Usage)
    stop_reason: str = "stop"
    error_message: str | None = None
    error_kind: str | None = None  # "retryable" | "overflow" | "content_filter" (input) | "search_unsupported" | "fatal"
    timestamp: float = field(default_factory=time.time)
    role: Literal["assistant"] = "assistant"
    native_started: bool = False  # server-side web work may have incurred costs; do not blindly replay
    error_details: dict | None = None  # diagnostic metadata, never sent to the model

    def text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, TextContent))

    def tool_calls(self) -> list[ToolCall]:
        return [b for b in self.content if isinstance(b, ToolCall)]


@dataclass
class ToolResultMessage:
    tool_call_id: str
    tool_name: str
    content: list
    details: Any = None
    is_error: bool = False
    timestamp: float = field(default_factory=time.time)
    role: Literal["toolResult"] = "toolResult"

    def split_content(self) -> tuple[list[str], list[ImageContent]]:
        text, images = [], []
        for block in self.content:
            if isinstance(block, TextContent):
                text.append(block.text)
            elif isinstance(block, ImageContent):
                images.append(block)
        return text, images

    def text(self) -> str:
        return "\n".join(b.text for b in self.content if isinstance(b, TextContent))


Message = UserMessage | AssistantMessage | ToolResultMessage


def message_to_dict(m: Message) -> dict:
    return asdict(m)


def message_from_dict(d: dict) -> Message:
    d = dict(d)
    role = d.get("role")
    content = d.get("content")
    if isinstance(content, list):
        d["content"] = [block_from_dict(b) for b in content]
    if role == "user":
        return UserMessage(**d)
    if role == "assistant":
        if "search_started" in d:
            legacy_search_started = bool(d.pop("search_started"))
            d["native_started"] = bool(d.get("native_started", False)) or legacy_search_started
        d["usage"] = Usage(**(d.get("usage") or {}))
        return AssistantMessage(**d)
    if role == "toolResult":
        return ToolResultMessage(**d)
    raise ValueError(f"unknown message role: {role!r}")


# ---------------------------------------------------------------------------
# Model / request context
# ---------------------------------------------------------------------------


@dataclass
class Model:
    provider: str  # settings key, e.g. "anthropic", "openai", "deepseek"
    id: str
    api: str  # "anthropic" | "openai" | "openai-responses" | "openai-codex" | "faux"
    base_url: str | None = None
    api_key_env: str | None = None
    context_window: int = 200_000
    max_tokens: int = 32_000
    reasoning: bool = False
    vision: bool = True
    options: dict = field(default_factory=dict)  # provider-specific knobs
    auth_path: str | None = field(default=None, repr=False)
    supported_reasoning_levels: tuple[str, ...] | None = None  # None: unknown; (): unsupported
    default_reasoning_level: str | None = None  # May include a known provider preset.
    automatic_effort: str | None = None  # Request level when the user has no preference.

    @property
    def spec(self) -> str:
        return f"{self.provider}/{self.id}"


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict


@dataclass
class Context:
    system: str
    messages: list
    tools: list[ToolSpec] = field(default_factory=list)
    web_tools: list[dict] = field(default_factory=list)
    web_offers: list = field(default_factory=list)  # request-local routing metadata, not sent


@dataclass(frozen=True)
class WebOffer:
    id: str
    covers: frozenset[str]
    declaration: dict | None = None
    backend: str | None = None
    native: bool = True
    # Provider parameter -> (logical capability, setting). No parameter-name guesses in the planner.
    controls: dict[str, tuple[str, str]] = field(default_factory=dict)
    evidence: str = "actions_and_citations"

    @property
    def hosted(self) -> bool:
        return self.declaration is not None

    @property
    def capabilities(self) -> frozenset[str]:
        # Page finding is controlled by the reading permission, not a new user setting.
        return frozenset("fetch" if c == "find" else c for c in self.covers)


@dataclass
class StreamOptions:
    signal: Any = None  # threading.Event
    max_tokens: int | None = None
    effort: str | None = None
    prompt_cache_key: str | None = None
    io_bridge: Any = field(default=None, repr=False, compare=False)
    before_dispatch: Callable[[Model, StreamOptions], None] | None = field(default=None, repr=False, compare=False)
    request_observer: Callable[[dict], None] | None = field(default=None, repr=False, compare=False)
    attempt_observer: Callable[[dict], None] | None = field(default=None, repr=False, compare=False)
    on_dispatch: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    on_response: Callable[[int | None, int | None], None] | None = field(default=None, repr=False, compare=False)
    response_dir: Path | None = field(default=None, repr=False, compare=False)
    observation_id: str | None = field(default=None, repr=False, compare=False)
    request_dir: Path | None = field(default=None, repr=False, compare=False)
    on_request: Callable[[dict], None] | None = field(default=None, repr=False, compare=False)
    request_secrets: tuple[str, ...] = field(default=(), repr=False, compare=False)
    # ai.stream gives each observed attempt its own options before calling the adapter.
    dispatch_budget: dict | None = field(default=None, init=False, repr=False, compare=False)

    def request_params(self, params: dict) -> dict:
        """Capture only the output limit from the parameters handed to the transport."""
        if self.request_observer is not None or self.attempt_observer is not None:
            field_name = next((key for key in ("max_tokens", "max_completion_tokens", "max_output_tokens")
                               if key in params), None)
            self.dispatch_budget = {"field": field_name, "value": params.get(field_name)}
        return params
