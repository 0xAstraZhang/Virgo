"""Frame batching preserves native tool results relative to streamed messages."""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import asdict

import pytest

from virgo.agent.types import AgentEvent
from virgo.ai.providers.responses import parse_events
from virgo.ai.stream import StreamEvent
from virgo.ai.types import (
    AssistantMessage,
    Model,
    RawContent,
    StreamOptions,
    TextContent,
    ThinkingContent,
    UserMessage,
    message_to_dict,
)
from virgo.cli.tui.transcript import AssistantView, ToolView, Transcript

from tests.support.tui import (
    TranscriptApp,
    commit_message,
    deliver,
    mounted_transcript,
    saved_entry,
    stream_update,
)


@pytest.mark.parametrize("region", ["ordinary", "trailing", "fallback"])
async def test_answer_preserves_whitespace_blocks_live_and_in_history(region):
    answer = [TextContent("First paragraph."), TextContent("\n\n"), TextContent("Second paragraph.")]
    search = RawContent("openai-responses", {
        "type": "web_search_call", "id": "search", "status": "completed",
        "action": {"type": "search", "query": "release"},
    })
    content = answer
    expected = "First paragraph.\n\nSecond paragraph."
    if region == "trailing":
        content = [TextContent("Checking."), search, *answer]
    elif region == "fallback":
        content = [*answer, search, TextContent("\n\n")]
        expected += "\n\n"
    message = AssistantMessage(content, api="openai-responses")

    async with mounted_transcript(size=(80, 24)) as (view, pilot):
        await deliver(view, "message_start", message=message)
        await commit_message(view, message)
        for replay in (False, True):
            if replay:
                await view.load_history([{"type": "message", "message": message_to_dict(message)}])
            await pilot.pause()
            card = view.query_one(AssistantView)
            assert card.body.display
            assert card.body.source == expected
            assert len(card.body.query("MarkdownParagraph")) == 2
            if replay:
                # Only the trailing case has a visible paragraph before the search.
                assert len(card.query("MarkdownParagraph")) == (3 if region == "trailing" else 2)
            assert all(not event.display for event in card.answer_events)


def test_bridge_only_coalesces_matching_token_deltas(ui):
    updates = [
        ("text_delta", 0, "a"), ("text_delta", 0, "ab"),
        ("text_delta", 1, "next block"),
        ("thinking_delta", 1, "thought"), ("thinking_delta", 1, "more thought"),
        ("toolcall_delta", 1, "{"), ("toolcall_delta", 1, "{}"),
        ("native_tool_delta", 2, "in_progress"), ("native_tool_delta", 2, "completed"),
        ("text_end", 1, ""), ("text_start", 3, ""), ("text_delta", 3, "answer"),
    ]
    for kind, index, delta in updates:
        ui.on_event(AgentEvent("message_update", stream_event=StreamEvent(kind, AssistantMessage(), index, delta)))
    actual = [update.payload.stream_event for update in ui.drain()]
    assert [(event.type, event.index, event.delta) for event in actual] == [
        updates[i] for i in (1, 2, 4, 6, 7, 8, 9, 10, 11)
    ]


async def test_native_search_completion_keeps_call_before_interleaved_message(ui):
    search = {"type": "web_search_call", "id": "ws_1", "status": "in_progress"}
    completed = {**search, "status": "completed", "action": {"type": "search", "query": "Virgo"}}
    wire = [
        {"type": "response.output_item.added", "output_index": 0, "item": search},
        {"type": "response.output_text.delta", "output_index": 1, "delta": "Checking the release"},
        {"type": "response.output_item.done", "output_index": 0, "item": completed},
        {"type": "response.output_text.delta", "output_index": 1, "delta": " now."},
    ]
    for event in parse_events(wire, Model("openai", "test", "openai-responses"), AssistantMessage(), StreamOptions()):
        if event.type not in ("start", "done", "error"):
            ui.on_event(AgentEvent("message_update", stream_event=event))
    updates = ui.drain()

    app = TranscriptApp()
    async with app.run_test():
        transcript = app.query_one(Transcript)
        for update in updates:
            await transcript.consume(update.payload)
        rows = transcript.activity_card.events
        assert [row.kind for row in rows] == ["tool_call", "text"]
        assert rows[1].text == "Checking the release now."
        assert rows[0].tool_name == "web_search"
        assert rows[0].status == "done" and "Virgo" in rows[0].result
        assert all(not row.expanded for row in rows)


async def test_unreadable_thoughts_are_hidden_live_and_in_history():
    encrypted = json.dumps({"type": "reasoning", "summary": [], "encrypted_content": "opaque-secret"})
    message = AssistantMessage([
        ThinkingContent("", signature=encrypted),
        ThinkingContent("Readable summary", signature=encrypted),
        ThinkingContent("", signature="ordinary-signature"),
        ThinkingContent("", signature='[]'),
        ThinkingContent("", signature='{"summary": []}'),
        TextContent("Answer"),
    ], api="openai-responses")
    original = copy.deepcopy(message_to_dict(message))

    async with mounted_transcript(size=(80, 24)) as (view, pilot):
        await commit_message(view, message)
        for replay in (False, True):
            if replay:
                await view.load_history([{"type": "message", "message": original}])
            await pilot.pause()
            card = view.query_one(AssistantView)
            thoughts = [e for e in card.events if e.kind == "thinking"]
            assert not thoughts[0].display
            assert thoughts[1].text == "Readable summary"
            assert thoughts[1].display and not thoughts[1].output.display
            assert all(not e.display for e in thoughts[2:])
            card.set_thinking(True)
            await pilot.pause()
            assert thoughts[1].output.display
            assert not thoughts[0].display
            assert all(not e.display for e in thoughts[2:])
            assert card.text == "Answer" and card.body.display
            assert message_to_dict(card.message) == original
            assert "opaque-secret" not in "".join(e.text for e in card.events)
        assert message_to_dict(message) == original


def _stream_entry(event):
    stream = event.stream_event
    return {
        "type": "custom", "kind": "transcript_stream",
        "data": {
            "agent": event.agent, "stream_type": stream.type, "index": stream.index,
            "block": asdict(stream.partial.content[stream.index]) if stream.index >= 0 else None,
        },
    }


def _assert_history_matches_live(events, message, expected_kinds):
    prompt = UserMessage("Search for the releases")
    entries = [
        {"type": "custom", "kind": "transcript_run_start", "data": {"agent": "main"}},
        {"type": "message", "message": message_to_dict(prompt)},
        *[_stream_entry(event) for event in events],
        {"type": "message", "message": message_to_dict(message)},
        {"type": "custom", "kind": "transcript_run_end", "data": {"agent": "main"}},
    ]

    def state(transcript):
        card = transcript.query_one(AssistantView)
        return card.text, [(event.kind, event.tool_name, event.text, event.display) for event in card.events]

    async def scenario():
        app = TranscriptApp()
        async with app.run_test():
            transcript = app.query_one(Transcript)
            await deliver(transcript, "agent_start")
            await deliver(transcript, "turn_start")
            await commit_message(transcript, prompt)
            for event in events:
                await transcript.consume(event)
            await commit_message(transcript, message)
            live = state(transcript)
            assert [row[0] for row in live[1]] == expected_kinds
            assert live[0] == "Final answer."
            assert live[1][-1] == ("text", "", "Final answer.", False)
            await transcript.load_history(entries)
            assert state(transcript) == live

    asyncio.run(scenario())


def test_native_search_history_preserves_interleaved_completion_and_final_answer():
    message = AssistantMessage(api="openai-responses")
    events = []

    def emit(kind, index):
        events.append(AgentEvent("message_update", stream_event=StreamEvent(kind, copy.deepcopy(message), index)))

    message.content.append(RawContent("openai-responses", {
        "type": "web_search_call", "id": "ws_0", "status": "in_progress",
    }))
    emit("native_tool_start", 0)
    message.content.append(TextContent("Checking the first source."))
    emit("text_start", 1)
    message.content[0].data.update(status="completed", action={"type": "search", "query": "First source"})
    emit("native_tool_end", 0)
    message.content.append(RawContent("openai-responses", {
        "type": "web_search_call", "id": "ws_2", "status": "in_progress",
    }))
    emit("native_tool_start", 2)
    message.content[2].data.update(status="completed", action={"type": "search", "query": "Second source"})
    emit("native_tool_end", 2)
    message.content.append(TextContent("Final answer."))
    emit("text_start", 3)
    _assert_history_matches_live(events, message, ["tool_call", "text", "tool_call", "text"])


def test_stream_history_retry_keeps_attempts_separate():
    failed = AssistantMessage([TextContent("Partial from the failed attempt.")])
    message = AssistantMessage([TextContent("Final answer.")])
    events = [
        AgentEvent("message_update", stream_event=StreamEvent("text_start", failed, 0)),
        AgentEvent("message_update", stream_event=StreamEvent("retry", failed)),
        AgentEvent("message_update", stream_event=StreamEvent("text_start", message, 0)),
    ]
    _assert_history_matches_live(events, message, ["text", "retry", "text"])


async def test_reused_text_block_before_native_search_remains_visible_live_and_in_history():
    # Some Responses providers append the answer to a text block opened before
    # search. Content indices then no longer describe when the answer arrived.
    message = AssistantMessage([TextContent("Checking. ")], api="openai-responses")
    events = [AgentEvent("message_update", stream_event=StreamEvent(
        "text_start", copy.deepcopy(message), 0,
    ))]
    message.content.append(RawContent("openai-responses", {
        "type": "web_search_call", "id": "search", "status": "completed",
        "action": {"type": "search", "query": "release"},
    }))
    events.append(AgentEvent("message_update", stream_event=StreamEvent(
        "native_tool_end", copy.deepcopy(message), 1,
    )))
    message.content[0].text += "The complete answer."
    message.content.append(TextContent("\n\nSources:\nhttps://example.com"))
    entries = [
        {"type": "custom", "kind": "transcript_run_start", "data": {"agent": "main"}},
        {"type": "message", "message": message_to_dict(UserMessage("Search"))},
        *[_stream_entry(event) for event in events],
        {"type": "message", "message": message_to_dict(message)},
        {"type": "custom", "kind": "transcript_run_end", "data": {"agent": "main"}},
    ]

    async with mounted_transcript(size=(80, 24)) as (view, pilot):
        for event in events:
            await view.consume(event)
        await commit_message(view, message)
        for replay in (False, True):
            if replay:
                await view.load_history(entries)
            await pilot.pause()
            card = view.query_one(AssistantView)
            assert card.body.display
            assert card.body.source == "Checking. The complete answer."
            assert card.thought_body.display
            assert len(card.answer_events) == 1
            assert not card.answer_events[0].display
            card.set_thinking(True)
            await pilot.pause()
            assert card.body.display
            assert not card.answer_events[0].display
            assert all(e.display for e in card.events if e.kind in ("tool_call", "sources"))


async def test_streamed_markdown_fence_crosses_text_block_boundary():
    async with mounted_transcript() as (view, pilot):
        message = AssistantMessage([TextContent("Example\n\n```python\n")])
        await deliver(view, "message_start", message=message)
        message.content.append(TextContent("print(42)\n```"))
        await stream_update(view, "text_delta", message, index=1)
        await pilot.pause(0.2)
        card = view.query_one(AssistantView)
        rows = [event for event in card.events if event.kind == "text"]
        assert len(rows) == 1 and rows[0].output.source == message.text()
        assert len(rows[0].query("MarkdownFence")) == 1
        await commit_message(view, message)
        assert card.body.source == message.text()


async def test_native_open_page_and_find_are_reading_events_live_and_replayed():
    message = AssistantMessage(content=[
        RawContent("openai-responses", {"type": "web_search_call", "id": "open", "status": "completed",
            "action": {"type": "open_page", "url": "https://example.com"}}),
        RawContent("openai-responses", {"type": "web_search_call", "id": "find", "status": "completed",
            "action": {"type": "find_in_page", "url": "https://example.com", "pattern": "evidence"}}),
        TextContent("Read the page."),
    ])

    async with mounted_transcript(size=(90, 30)) as (view, pilot):
        await deliver(view, "message_start", message=message)
        await commit_message(view, message)
        for replay in (False, True):
            if replay:
                await view.load_history([saved_entry(message)])
            await pilot.pause()
            rows = list(view.query(ToolView))
            assert [row.tool_name for row in rows] == ["web_fetch", "web_find"]
            assert all("https://example.com" in row.text for row in rows)
