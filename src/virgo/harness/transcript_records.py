"""Persist arrival-order events alongside the model's call-ordered message history."""

from dataclasses import asdict

from ..agent import AgentEvent
from ..ai.stream import StreamEvent
from ..ai.types import AssistantMessage, block_from_dict, message_to_dict

_STREAM_SNAPSHOTS = {
    "text_start", "thinking_start", "toolcall_start",
    "native_tool_start", "native_tool_delta", "native_tool_end", "retry",
}


def transcript_record(event: AgentEvent) -> tuple[str, dict] | None:
    if event.type in ("agent_start", "agent_end"):
        kind = "transcript_run_start" if event.type == "agent_start" else "transcript_run_end"
        return kind, {"agent": event.agent}
    if event.type == "tool_execution_end":
        message = event.tool_result_message()
        return "transcript_tool_result", {
            "agent": event.agent, "args": event.args, "tool_call_id": message.tool_call_id,
            "tool_name": message.tool_name, "message": message_to_dict(message),
        }
    stream = event.stream_event
    if event.type == "message_update" and stream is not None and stream.type in _STREAM_SNAPSHOTS:
        index = stream.index
        block = None
        if stream.type != "retry" and 0 <= index < len(stream.partial.content):
            block = asdict(stream.partial.content[index])
        return "transcript_stream", {"agent": event.agent, "stream_type": stream.type, "index": index, "block": block}
    return None


def restore_stream(data: dict, partial: AssistantMessage, agent: str) -> StreamEvent | None:
    """Restore a saved content block into the current attempt's partial message."""
    kind = data["stream_type"]
    if data.get("agent", agent) != agent:
        return None
    if kind == "retry":
        return StreamEvent(kind, AssistantMessage())
    index = data["index"]
    if not isinstance(index, int) or not 0 <= index < 10_000:
        raise ValueError("Invalid saved stream block index")
    block = block_from_dict(data["block"])
    partial.content.extend([None] * max(0, index + 1 - len(partial.content)))
    partial.content[index] = block
    return StreamEvent(kind, partial, index=index)
