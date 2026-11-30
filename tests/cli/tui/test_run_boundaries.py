"""Run and call boundaries keep earlier answers and repeated tool IDs intact."""

import pytest

from virgo.ai.types import AssistantMessage, TextContent, ToolCall, ToolResultMessage, UserMessage
from virgo.cli.tui.transcript import AssistantView, ToolView

from tests.support.tui import commit_message, deliver, mounted_transcript, saved_entry


def boundary(kind: str) -> dict:
    return {"type": "custom", "kind": f"transcript_run_{kind}", "data": {"agent": "main"}}


@pytest.mark.parametrize("marked", [True, False], ids=["run-markers", "legacy"])
async def test_notification_wake_preserves_previous_answer(marked):
    entries = []
    for message, answer in [(UserMessage("First request"), "First answer"),
                            (UserMessage("Job completed", kind="notification"), "Notification answer")]:
        turn = [saved_entry(message), saved_entry(AssistantMessage([TextContent(answer)]))]
        entries.extend([boundary("start"), *turn, boundary("end")] if marked else turn)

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
