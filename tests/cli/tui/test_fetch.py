"""The actual Textual transcript and picker show reading distinctly from search."""


import json

import pytest
from textual.widgets import OptionList

from virgo.agent.types import AgentEvent
from virgo.ai.types import AssistantMessage, RawContent, TextContent
from virgo.cli.tui.transcript import ToolView

from tests.support.tui import mounted_transcript, saved_entry, wait_for


async def test_native_open_page_and_find_are_reading_events_live_and_replayed():
    message = AssistantMessage(content=[
        RawContent("openai-responses", {"type": "web_search_call", "id": "open", "status": "completed",
            "action": {"type": "open_page", "url": "https://example.com"}}),
        RawContent("openai-responses", {"type": "web_search_call", "id": "find", "status": "completed",
            "action": {"type": "find_in_page", "url": "https://example.com", "pattern": "evidence"}}),
        TextContent("Read the page."),
    ])

    async with mounted_transcript(size=(90, 30)) as (view, pilot):
        await view.consume(AgentEvent("message_start", message=message))
        await view.consume(AgentEvent("message_end", message=message))
        for replay in (False, True):
            if replay:
                await view.load_history([saved_entry(message)])
            await pilot.pause()
            rows = list(view.query(ToolView))
            assert [row.tool_name for row in rows] == ["web_fetch", "web_find"]
            assert all("https://example.com" in row.text for row in rows)


@pytest.mark.parametrize("command, backend", [("fetch", "http"), ("search", "duckduckgo")])
async def test_web_backend_picker_applies_selection(run_app, command, backend):
    async with run_app(size=(90, 26)) as (app, pilot):
        app.controller.submit(f"/{command}")
        await wait_for(pilot, lambda: app.input_request is not None)
        choices = app.query_one("#completions", OptionList)
        assert choices.option_count == 4 and choices.highlighted == 0
        assert len(app.screen_stack) == 1
        await pilot.press("down", "enter")
        await wait_for(pilot, lambda: not app.controller.busy and app.input_request is None)
        session = app.session
        assert session.services[command].selection == backend
        assert session.model.spec == "faux/test" and not session.main.messages
        assert json.loads((session.paths.user / "settings.json").read_text())[command]["backend"] == backend
