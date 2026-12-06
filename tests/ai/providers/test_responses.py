"""Responses account requests exercise the SDK against a local HTTP server."""

from __future__ import annotations

import copy
import json

import pytest

from virgo.ai.providers import responses
from virgo.ai.types import (
    AssistantMessage,
    Context,
    Model,
    StreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    UserMessage,
)

from tests.ai.providers.responses_wire import OVERLOAD, replay_responses, terminal_response
from tests.support.http import sse


def model(url="https://api.x.ai/v1"):
    return Model(
        provider="xai",
        id="grok-4.3",
        api="openai-responses",
        base_url=url,
        reasoning=True,
        options={"apiKey": "account-token", "authType": "oauth", "headers": {"x-custom": "test"}},
    )


REASONING = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "Thinking"}],
    "encrypted_content": "encrypted-reasoning",
}
MESSAGE = {
    "type": "message",
    "id": "msg_1",
    "role": "assistant",
    "status": "completed",
    "content": [{"type": "output_text", "text": "Reading.", "annotations": []}],
}
CALL = {
    "type": "function_call",
    "id": "fc_1",
    "call_id": "call_1",
    "name": "read",
    "arguments": '{"path":"README.md"}',
    "status": "completed",
}
EVENTS = [
    {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning", "id": "rs_1"}},
    {"type": "response.reasoning_summary_text.delta", "output_index": 0, "delta": "Thinking"},
    {
        "type": "response.output_item.done",
        "output_index": 0,
        "item": {k: v for k, v in REASONING.items() if k != "encrypted_content"},
    },
    {"type": "response.output_item.added", "output_index": 1, "item": {**MESSAGE, "content": []}},
    {"type": "response.output_text.delta", "output_index": 1, "delta": "Reading."},
    {"type": "response.output_item.done", "output_index": 1, "item": MESSAGE},
    {"type": "response.output_item.added", "output_index": 2, "item": {**CALL, "arguments": ""}},
    {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": '{"path":'},
    {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": '"README.md"}'},
    {"type": "response.output_item.done", "output_index": 2, "item": CALL},
    terminal_response(id="resp_1", output=[REASONING, MESSAGE, CALL],
                      usage={"input_tokens": 20, "output_tokens": 8, "input_tokens_details": {"cached_tokens": 5}}),
]


def test_responses_account_http_roundtrip(server):
    server["body"] = sse(EVENTS, named=True)
    context = Context("System", [UserMessage("Read README")], [ToolSpec("read", "Read", {"type": "object"})])
    result = responses.stream(model(server["url"]), context, StreamOptions(effort="high")).result()
    assert result.stop_reason == "tool_use"
    assert result.text() == "Reading."
    assert result.tool_calls()[0].id == "call_1|fc_1"
    assert result.tool_calls()[0].arguments == {"path": "README.md"}
    assert json.loads(result.content[0].signature)["encrypted_content"] == "encrypted-reasoning"
    assert (result.usage.input, result.usage.output, result.usage.cache_read) == (15, 8, 5)
    request = server["requests"][0]
    assert request["path"] == "/responses"
    headers = request["headers"]
    assert headers["authorization"] == "Bearer account-token"
    assert headers["x-custom"] == "test"
    assert request["json"]["store"] is False
    assert request["json"]["instructions"] == "System"
    assert request["json"]["tools"][0]["name"] == "read"
    assert request["json"]["reasoning"]["effort"] == "high"


def test_responses_read_tool_output(server, responses_read):
    selected = Model("openai", "reader", "openai-responses", base_url=server["url"], options={"apiKey": "test"})
    server["body"] = sse(EVENTS, named=True)
    responses_read(responses, selected, server, "tool_use")


@pytest.mark.parametrize("effort", ["xhigh", "max"])
@pytest.mark.parametrize("declared_by", ["supported", "default", "unknown"])
def test_responses_request_preserves_declared_effort_without_low(effort, declared_by, declared_effort):
    params = declared_effort(responses, model())
    expected = "xhigh" if declared_by == "unknown" and effort == "max" else effort
    assert params["reasoning"]["effort"] == expected


def test_responses_preserves_reasoning_tool_history_without_mutating():
    msg = AssistantMessage(
        api="openai-responses",
        content=[
            ThinkingContent("Thinking", signature=json.dumps(REASONING)),
            TextContent("Reading."),
            ToolCall("call_1|fc_1", "read", {"path": "README.md"}),
        ],
    )
    history = [UserMessage("Read"), msg, ToolResultMessage("call_1|fc_1", "read", [TextContent("contents")])]
    before = copy.deepcopy(history)
    converted = responses.convert_messages(history)
    assert converted[1] == REASONING
    assert converted[3]["call_id"] == "call_1" and converted[3]["id"] == "fc_1"
    assert converted[4] == {"type": "function_call_output", "call_id": "call_1", "output": "contents"}
    assert history == before
    foreign = responses.convert_messages(history, api="another")
    assert all(item.get("type") != "reasoning" for item in foreign)
    assert "id" not in foreign[2]


def test_responses_drops_reasoning_left_without_its_output_item():
    reasoning = ThinkingContent("Thinking", signature=json.dumps(REASONING))
    history = [
        UserMessage("Prove it"),
        # The output budget ran out while reasoning: no message or tool call followed.
        AssistantMessage(api="openai-responses", content=[reasoning], stop_reason="length"),
        UserMessage("Never mind"),
        AssistantMessage(api="openai-responses", content=[reasoning, TextContent("OK")]),
        UserMessage("Thanks"),
    ]
    converted = responses.convert_messages(history)
    assert converted == [
        {"role": "user", "content": "Prove it"},
        {"role": "user", "content": "Never mind"},
        REASONING,
        {"role": "assistant", "content": "OK"},
        {"role": "user", "content": "Thanks"},
    ]


@pytest.mark.parametrize("event,reason", [
    (terminal_response("incomplete", incomplete_details={"reason": "max_output_tokens"}), "length"),
    (terminal_response("incomplete", incomplete_details={"reason": "content_filter"}), "refusal"),
    (terminal_response("failed", error={"message": "failed"}), "error"),
    ({"type": "error", "code": "rate_limit_exceeded", "message": "slow down"}, "error"),
])
def test_responses_terminal_events(event, reason):
    out, parsed = replay_responses(model(), [event])
    assert out.stop_reason == reason
    assert parsed[-1].type == ("done" if reason == "length" else "error")


def test_responses_truncated_stream_is_error():
    out, parsed = replay_responses(model(), EVENTS[:-1])
    assert parsed[-1].type == "error"
    assert out.error_kind == "retryable"


def test_responses_cancelled_request_does_not_contact_server(server, cancelled_signal):
    out = responses.stream(
        model(server["url"]), Context("", [UserMessage("x")]), StreamOptions(signal=cancelled_signal)
    ).result()
    assert out.stop_reason == "aborted"
    assert not server["requests"]


def test_responses_stream_error_redacts_access_token(server):
    server["body"] = sse([terminal_response("failed", error={"message": "Rejected account-token"})], named=True)
    out = responses.stream(model(server["url"]), Context("", [UserMessage("x")]), StreamOptions()).result()
    assert out.stop_reason == "error"
    assert out.error_message == "Rejected [redacted]"


@pytest.mark.parametrize("event, expected_kind, expected_message", [
    pytest.param(terminal_response("failed", error=OVERLOAD),
                 "retryable", OVERLOAD["message"], id="response-failed-overloaded"),
    pytest.param({"type": "error", "code": OVERLOAD["code"], "message": OVERLOAD["message"]},
                 "retryable", OVERLOAD["message"], id="flat-error-overloaded"),
    pytest.param({"type": "error", "error": OVERLOAD},
                 "retryable", OVERLOAD["message"], id="nested-error-overloaded"),
    pytest.param({"type": "error", "error": {"code": "server_error", "message": "temporary upstream failure"}},
                 "retryable", "temporary upstream failure", id="nested-error-server-error"),
    pytest.param({"type": "error", "error": {"type": "invalid_request_error", "code": "invalid_request_error",
                                            "message": "bad param"}},
                 "fatal", "bad param", id="nested-error-fatal"),
    pytest.param(terminal_response("failed", error={"code": "content_policy_violation", "message": "Rejected"}),
                 "content_filter", "Rejected", id="input-policy-code"),
    pytest.param({"type": "error", "message": "Rejected by the safety system"},
                 "content_filter", "Rejected by the safety system", id="input-policy-message"),
    pytest.param({"type": "error", "code": "content_filter", "message": "Prompt is too long"},
                 "overflow", "Prompt is too long", id="input-overflow-before-policy"),
])
def test_responses_sse_error_classification_and_nested_unwrap(event, expected_kind, expected_message):
    out, parsed = replay_responses(model(), [event])
    assert parsed[-1].type == "error"
    assert out.stop_reason == "error"
    assert out.error_kind == expected_kind
    assert out.error_message == expected_message


def test_responses_reuses_connection_across_chunked_sse_tail_delay(check_chunked_connection_reuse):
    def open_stream(url, opts):
        return responses.stream(model(url), Context("", [UserMessage("hi")]), opts)

    check_chunked_connection_reuse(open_stream)


@pytest.mark.parametrize("completed_arguments", [False, True])
def test_interleaved_argument_deltas_use_each_calls_final_value(completed_arguments):
    calls = [{"type": "function_call", "call_id": str(i), "name": "write", "arguments": '{"body":'}
             for i in range(2)]
    events = [{"type": "response.output_item.added", "output_index": i, "item": call} for i, call in enumerate(calls)]
    for i in (1, 0):
        events.append({"type": "response.function_call_arguments.delta", "output_index": i, "delta": str(i) + "}"})
    if completed_arguments:
        events.append({"type": "response.function_call_arguments.done", "output_index": 1, "arguments": '{"body":8}'})
    for i, call in enumerate(calls):
        events.append({"type": "response.output_item.done", "output_index": i,
                       "item": {key: value for key, value in call.items() if key != "arguments"}})
    events.append(terminal_response())
    out, result = replay_responses(model(), events)
    assert result[-1].type == "done" and out.stop_reason == "tool_use"
    assert [call.arguments for call in out.tool_calls()] == [{"body": 0}, {"body": 8 if completed_arguments else 1}]
