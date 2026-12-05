"""Run timelines preserve arrival order while details remain opt-in."""

from __future__ import annotations

import pytest
from rich.text import Text

from virgo.agent.types import ToolResult
from virgo.ai.stream import StreamEvent
from virgo.ai.types import (
    AssistantMessage,
    RawContent,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    message_to_dict,
)
from virgo.cli.tui.transcript import AssistantView, EventView, ToolView

from tests.support.tui import commit_message, deliver, mounted_transcript, saved_entry, stream_update


def result_message(call_id: str, text: str, name: str = "bash") -> ToolResultMessage:
    return ToolResultMessage(call_id, name, [TextContent(text)])


def saved_result(message, agent: str = "main") -> dict:
    return {
        "type": "custom",
        "kind": "transcript_tool_result",
        "data": {"agent": agent, "message": message_to_dict(message)},
    }


async def test_parallel_results_notifications_and_agents_share_arrival_order():
    async with mounted_transcript(size=(100, 40)) as (view, pilot):
        await deliver(view, "agent_start")
        await deliver(view, "turn_start")
        await commit_message(view, UserMessage("Run both tools"))
        await commit_message(view, AssistantMessage([
            ThinkingContent("Check both"),
            TextContent("Starting the checks"),
            ToolCall("a", "bash", {"command": "slow"}),
            ToolCall("b", "bash", {"command": "fast"}),
        ], stop_reason="tool_use"))
        for call_id in ("a", "b"):
            await deliver(view, "tool_execution_start", tool_call_id=call_id, tool_name="bash")

        view.show_activity(Text("✻ Running 2 tools… (1s)"))
        calls = {(t.agent, t.call_id): t for t in view.query(ToolView)}
        assert all(str(calls[("main", key)].header.content).startswith("✻ Using · bash") for key in ("a", "b"))
        assert not view.activity_card.thought_header.display
        await deliver(
            view, "tool_execution_end",
            tool_call_id="b", tool_name="bash", result=ToolResult.text("B finished"),
        )
        assert "Using" not in str(calls[("main", "b")].header.content)
        assert "Using" in str(calls[("main", "a")].header.content)
        await commit_message(view, UserMessage("Background news", kind="notification"))
        await commit_message(view, AssistantMessage([
            ThinkingContent("Inspect child work"), TextContent("Child observation")
        ]), agent="explorer")
        await deliver(
            view, "tool_execution_end",
            tool_call_id="a", tool_name="bash", result=ToolResult.text("A finished"),
        )
        # The later model-history records must not reorder or duplicate rows.
        for call_id in ("a", "b"):
            await commit_message(view, result_message(call_id, call_id.upper() + " finished"))
        await commit_message(view, AssistantMessage([TextContent("Both checks passed")]))
        await pilot.pause()
        runs = list(view.query(AssistantView))
        assert len(runs) == 1
        run = runs[0]
        assert [(event.kind, event.agent) for event in run.events] == [
            ("thinking", "main"), ("text", "main"),
            ("tool_call", "main"), ("tool_call", "main"),
            ("notification", "main"),
            ("text", "main"),
        ]
        assert [event.call_id for event in run.events if isinstance(event, ToolView)] == ["a", "b"]
        for key in ("a", "b"):
            call = calls[("main", key)]
            assert call.result == key.upper() + " finished"
            assert call.status == "done"
        assert all(event.parent is run.thought_body for event in run.events)
        assert run.thought_body.display
        assert all(not event.expanded and not event.output.display for event in run.events if event.kind != "text")
        assert run.body.display and run.body.source == "Both checks passed"
        assert not run.events[-1].display
        assert all(event.display for event in run.events[:-1])
        assert len(view.query(".user-message")) == 1


async def test_streamed_blocks_update_in_place_without_losing_interleaved_events():
    async with mounted_transcript() as (view, pilot):
        await deliver(view, "message_start", message=AssistantMessage())
        await stream_update(view, "thinking_delta", AssistantMessage([ThinkingContent("First")]), index=0)
        await commit_message(view, UserMessage("News", kind="notification"))
        partial = AssistantMessage([ThinkingContent("First and second"), TextContent("Answer")])
        await stream_update(view, "text_delta", partial, index=1)
        await commit_message(view, partial)
        await pilot.pause()
        run = view.query_one(AssistantView)
        assert [(event.kind, event.text) for event in run.events] == [
            ("thinking", "First and second"), ("notification", "News"), ("text", "Answer")
        ]
        assert run.body.source == "Answer"


async def test_anthropic_native_search_and_sources_are_folded_events():
    async with mounted_transcript() as (view, pilot):
        message = AssistantMessage([
            RawContent("anthropic", {
                "type": "server_tool_use", "id": "native", "name": "web_search", "input": {"query": "release"},
            }),
            RawContent("anthropic", {
                "type": "web_search_tool_result", "tool_use_id": "native",
                "content": [{"type": "web_search_result", "url": "https://example.com", "title": "Release"}],
            }),
            TextContent("A new release is available."),
            TextContent("\n\nSources:\n- Release: https://example.com"),
        ])
        await commit_message(view, message)
        await pilot.pause()
        run = view.query_one(AssistantView)
        assert [event.kind for event in run.events] == ["tool_call", "text", "sources"]
        assert run.events[0].tool_name == "web_search"
        assert "https://example.com" in run.events[0].text
        assert run.thought_body.display
        assert all(not event.output.display for event in run.events if event.kind != "text")
        assert run.body.source == "A new release is available."
        run.set_thinking(True)
        await pilot.pause()
        assert all(event.size.height == 1 for event in run.events if event.display)
        assert run.events[2].display


async def test_responses_native_completion_updates_call_before_final_text():
    async with mounted_transcript() as (view, pilot):
        await deliver(view, "message_start", message=AssistantMessage())
        for status in ("in_progress", "searching", "completed"):
            message = AssistantMessage([RawContent("openai-responses", {
                "type": "web_search_call", "id": "search-1", "status": status,
                "action": {"type": "search", "query": "news"},
            })])
            await stream_update(view, "native_tool_end", message, index=0)
        message.content.extend([TextContent("Search answer"), TextContent("\n\nSources:\nhttps://example.com")])
        await commit_message(view, message)
        await pilot.pause()
        run = view.query_one(AssistantView)
        assert [event.kind for event in run.events] == ["tool_call", "text", "sources"]
        assert len(run.query(ToolView)) == 1
        assert run.events[0].status == "done"
        assert run.body.source == "Search answer"


async def test_collapsed_events_fit_one_line_and_keep_bold_names_after_resizing():
    async with mounted_transcript(size=(80, 24)) as (view, pilot):
        await commit_message(view, AssistantMessage([
            TextContent("A very long\nmessage with 中文 " * 20),
            ToolCall("search", "web_search", {"query": "中文 and more words " * 30}),
        ], stop_reason="tool_use"))
        await commit_message(view, result_message(
            "search", "Long first line " * 20 + "\nMore detail", "web_search"
        ))
        run = view.query_one(AssistantView)
        run.set_thinking(True)
        for width in (80, 32, 120):
            await pilot.resize_terminal(width, 24)
            await pilot.pause()
            assert not run.thought_header.display
            for event in run.events:
                if event.kind == "text":
                    assert not event.header.display
                    assert event.output.display
                    assert event.size.height > 1
                    continue
                assert isinstance(event, EventView)
                assert event.size.height == event.header.size.height == 1
                assert not event.output.display
                title = event.header.content
                assert "\n" not in title.plain
                assert title.cell_len <= event.header.size.width
                assert title.plain.endswith("...")
                if event.tool_name:
                    assert any(str(span.style) == "bold" and title.plain[span.start:span.end] == "web_search" for span in title.spans)


@pytest.mark.parametrize(("is_error", "status"), [(False, "done"), (True, "failed")])
async def test_mounted_call_header_updates_on_result_without_execution_start(is_error, status):
    async with mounted_transcript() as (view, pilot):
        await commit_message(view, AssistantMessage([
            ToolCall("search", "web_search", {"query": "release"})
        ], stop_reason="tool_use"))
        await pilot.pause()
        call = view.query_one(ToolView)
        assert "▸ pending · web_search" in call.header.content.plain

        call.action_toggle()
        assert "release" in str(call.output.content)
        result = ToolResultMessage("search", "web_search", [TextContent("result")], is_error=is_error)
        await commit_message(view, result)
        assert list(view.query(ToolView)) == [call]
        assert call.expanded
        assert call.output.content == "result"
        assert status in call.header.content.plain


async def test_web_search_result_header_toggles_and_body_keeps_details_open():
    async with mounted_transcript(size=(80, 30)) as (view, pilot):
        await commit_message(view, AssistantMessage([
            ToolCall("search", "web_search", {"query": "release"})
        ], stop_reason="tool_use"))
        await commit_message(view, result_message(
            "search", "Release title\n\nhttps://example.com\nFull search snippet", "web_search"
        ))
        run = view.query_one(AssistantView)
        result = view.query_one(ToolView)
        run.set_thinking(True)
        await pilot.pause()
        assert result.header.content.plain == "▸ done · web_search · release"
        await pilot.click(result.header, offset=(5, 0))
        await pilot.pause(pilot.app.CLICK_CHAIN_TIME_THRESHOLD + 0.05)
        assert result.expanded and result.output.display
        assert result.header.content.plain == "▾ done · web_search · release"
        assert "Full search snippet" in str(result.output.content)
        assert run.show_thinking and run.thought_body.display
        await pilot.click(result.output, offset=(6, 1))
        await pilot.pause(pilot.app.CLICK_CHAIN_TIME_THRESHOLD + 0.05)
        assert result.expanded and result.output.display
        await pilot.click(result.header, offset=(5, 0))
        await pilot.pause()
        assert not result.expanded and not result.output.display
        assert run.show_thinking and run.thought_body.display
        assert result.size.height == 1


async def test_history_custom_results_preserve_call_order_without_duplicates():
    async with mounted_transcript() as (view, pilot):
        result_a, result_b = result_message("a", "A"), result_message("b", "B")
        entries = [
            saved_entry(UserMessage("Check A and B")),
            saved_entry(AssistantMessage([
                ToolCall("a", "bash", {"command": "slow"}), ToolCall("b", "bash", {"command": "fast"}),
            ], stop_reason="tool_use")),
            saved_result(result_b),
            saved_result(result_a),
            saved_entry(result_a),
            saved_entry(result_b),
            saved_entry(AssistantMessage([TextContent("Complete")])),
        ]
        await view.load_history(entries)
        await pilot.pause()
        run = view.query_one(AssistantView)
        assert [(row.kind, row.call_id) for row in run.events if isinstance(row, ToolView)] == [
            ("tool_call", "a"), ("tool_call", "b")
        ]
        assert run.body.source == "Complete"
        assert all(not event.expanded for event in run.events)
        assert view.activity_card is None
        await view.load_history(entries)
        await pilot.pause()
        assert len(view.query(AssistantView)) == 1
        assert len(view.query(ToolView)) == 2
        assert [tool.result for tool in view.query(ToolView)] == ["A", "B"]


async def test_live_messages_are_visible_and_folds_are_independent():
    async with mounted_transcript(size=(80, 30)) as (view, pilot):
        message = AssistantMessage([
            ThinkingContent(""),
            TextContent("Checking **sources**.\n\nPlease wait."),
            ToolCall("search", "web_search", {"query": "release"}),
        ], stop_reason="tool_use")
        await deliver(view, "message_start", message=message)
        await pilot.pause()
        run = view.query_one(AssistantView)
        thought, progress, tool = run.events
        assert not thought.display
        assert progress.display and progress.output.display
        assert not progress.header.display
        assert progress.output.source == message.content[1].text
        assert tool.display and not tool.output.display
        message.content[0].thinking = "Compare official sources"
        await deliver(view, "message_update", stream_event=StreamEvent("thinking_delta", message, 0))
        await pilot.pause()
        assert thought.display and not thought.output.display
        thought.header.focus()
        await pilot.press("enter")
        assert thought.output.display and not tool.output.display
        tool.header.focus()
        await pilot.press("enter")
        assert thought.output.display and tool.output.display
        view.toggle_thinking()
        view.toggle_thinking()
        assert not thought.output.display and tool.output.display
        assert progress.output.display and run.thought_body.display
        await commit_message(view, message)
        await deliver(view, "message_start", message=AssistantMessage([TextContent("Done")]))
        assert progress.display and progress.output.display


def _run_boundary(kind: str) -> dict:
    return {"type": "custom", "kind": f"transcript_run_{kind}", "data": {"agent": "main"}}


@pytest.mark.parametrize("marked", [True, False], ids=["run-markers", "legacy"])
async def test_notification_wake_preserves_previous_answer(marked):
    entries = []
    for message, answer in [(UserMessage("First request"), "First answer"),
                            (UserMessage("Job completed", kind="notification"), "Notification answer")]:
        turn = [saved_entry(message), saved_entry(AssistantMessage([TextContent(answer)]))]
        entries.extend([_run_boundary("start"), *turn, _run_boundary("end")] if marked else turn)

    async with mounted_transcript() as (view, pilot):
        await view.load_history(entries)
        await pilot.pause()
        runs = list(view.query(AssistantView))
        assert [run.text for run in runs] == ["First answer", "Notification answer"]
        assert all(run.body.display for run in runs)
        assert not any(event.kind == "notification" for event in runs[0].events)
        assert any(event.kind == "notification" for event in runs[1].events)


@pytest.mark.parametrize("runs", [[(1, 2)], [(1,), (2,)]], ids=["within-run", "across-runs"])
async def test_repeated_call_ids_preserve_each_result(runs):
    async with mounted_transcript() as (view, pilot):
        for numbers in runs:
            await deliver(view, "agent_start")
            for number in numbers:
                call = ToolCall("reused-id", "bash", {"command": f"echo {number}"})
                await commit_message(view, AssistantMessage([call], stop_reason="tool_use"))
                await commit_message(view, ToolResultMessage(call.id, call.name, [TextContent(f"result {number}")]))
            if len(runs) > 1:
                await commit_message(view, AssistantMessage([TextContent(f"Answer {number}")]))
                await deliver(view, "agent_end")
        await pilot.pause()
        cards = list(view.query(AssistantView))
        if len(runs) > 1:
            assert [card.text for card in cards] == ["Answer 1", "Answer 2"]
        for numbers, card in zip(runs, cards, strict=True):
            rows = [event for event in card.events if isinstance(event, ToolView)]
            for number, row in zip(numbers, rows, strict=True):
                assert row.kind == "tool_call"
                assert row.args == {"command": f"echo {number}"}
                assert row.result == f"result {number}"
