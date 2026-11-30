"""Canned Anthropic Messages API wire data."""

def message_start(*, model="claude-opus-5-5", message_id="msg_1", **usage):
    return {"type": "message_start", "message": {
        "id": message_id, "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": usage,
    }}


def block_events(index, content, *deltas):
    """One Messages API content block, with zero or more streamed deltas."""
    return [
        {"type": "content_block_start", "index": index, "content_block": content},
        *({"type": "content_block_delta", "index": index, "delta": part} for part in deltas),
        {"type": "content_block_stop", "index": index},
    ]


def message_end(reason, output_tokens):
    return [
        {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None},
         "usage": {"output_tokens": output_tokens}},
        {"type": "message_stop"},
    ]


# A complete streamed reply: signed thinking, text, then a tool call split across two deltas.
ANTHROPIC_EVENTS = [
    message_start(input_tokens=12, output_tokens=1, cache_read_input_tokens=100),
    *block_events(0, {"type": "thinking", "thinking": "", "signature": ""},
                  {"type": "thinking_delta", "thinking": "Let me think."},
                  {"type": "signature_delta", "signature": "sig-abc"}),
    *block_events(1, {"type": "text", "text": ""}, {"type": "text_delta", "text": "Reading it."}),
    *block_events(2, {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {}},
                  {"type": "input_json_delta", "partial_json": '{"path": "RE'},
                  {"type": "input_json_delta", "partial_json": 'ADME.md"}'}),
    *message_end("tool_use", 40),
]
