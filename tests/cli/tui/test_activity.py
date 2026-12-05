"""Run feedback follows worker lifetimes without disturbing the conversation."""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from functools import partial
from time import strftime
from types import SimpleNamespace

import pytest
from textual.widgets import Static

from virgo.agent.types import AgentEvent
from virgo.ai.providers import faux
from virgo.ai.stream import StreamEvent
from virgo.ai.types import AssistantMessage, RawContent, TextContent, ThinkingContent
from virgo.cli.tui import activity as activity_module
from virgo.cli.tui import transcript as transcript_module
from virgo.cli.tui.activity import RunActivity
from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.bridge import FullscreenUI, RunFinished
from virgo.cli.tui.transcript import AssistantView

from tests.support.tui import deliver, stream_update, wait_for


def summaries(app):
    return [str(row.content) for row in app.transcript.query(".notice") if str(row.content).startswith("✻ ")]


def stream_event(kind, *blocks, index=0, delta="", agent="main"):
    stream = StreamEvent(kind, AssistantMessage(list(blocks)), index=index, delta=delta)
    return AgentEvent("message_update", agent=agent, stream_event=stream)


async def poll_events(app, *events):
    for event in events:
        app.ui.on_event(event)
    await app.poll()


@pytest.fixture
def live_turn(make_session, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    time = SimpleNamespace(monotonic=lambda: clock.now, strftime=strftime)
    monkeypatch.setattr(activity_module, "time", time)
    monkeypatch.setattr(transcript_module, "time", time)

    @asynccontextmanager
    async def start(size=(80, 24)):
        ui = FullscreenUI()
        app = VirgoApp(make_session(ui=ui), ui)
        monkeypatch.setattr(app, "set_interval", partial(app.set_interval, pause=True))
        async with app.run_test(size=size) as pilot:
            await app.poll()
            await pilot.pause()
            app.activity.begin(clock.now, None)
            await poll_events(app, AgentEvent("agent_start"), AgentEvent("turn_start"))
            yield app, pilot, clock

    return start


async def test_text_stall_lifecycle_first_token_and_block_boundaries(live_turn):
    async with live_turn() as (app, pilot, clock):
        header = app.transcript.activity_card.thought_header

        async def assert_header(label=None):
            await pilot.pause()
            assert header.display == header.has_class("active") == (label is not None)
            lines = [strip.text for strip in app.screen._compositor.render_strips()]
            if label is None:
                assert not any("Responding…" in line for line in lines)
            else:
                assert label in header.content.plain and label in lines[header.region.y]

        # Empty text_start/text_delta keeps first-token indicator until nonempty text arrives.
        for kind in ("text_start", "text_delta"):
            await poll_events(app, stream_event(kind, TextContent("")))
            await assert_header("Responding… (0s)")

        clock.now = 101.0
        await poll_events(app, stream_event("text_delta", TextContent("a"), delta="a"))
        await assert_header()
        clock.now = 102.0
        await poll_events(app, stream_event("text_delta", TextContent("ab"), delta="b"))
        clock.now = 103.99
        await app.poll()
        await assert_header()
        clock.now = 104.0
        await app.poll()
        await assert_header("Responding… (4s)")
        clock.now = 105.0
        await app.poll()
        await assert_header("Responding… (5s)")
        # Unchanged snapshot with empty delta keeps stall visible; nonempty delta clears it.
        await poll_events(app, stream_event("text_delta", TextContent("ab")))
        await assert_header("Responding… (5s)")
        await app.transcript.consume(stream_event("text_delta", TextContent("ab"), delta="!"))
        await assert_header()

        clock.now = 107.0
        await app.poll()
        await assert_header("Responding… (7s)")
        # Bridge coalesces into final empty delta with longer snapshot, which still clears stall.
        await poll_events(app, stream_event("text_delta", TextContent("abcd"), delta="d"),
                          stream_event("text_delta", TextContent("abcd")))
        await assert_header()
        clock.now = 109.0
        await app.poll()
        await assert_header("Responding… (9s)")
        await poll_events(app, AgentEvent("message_end", message=AssistantMessage([TextContent("abcd")])))
        assert "Working… (9s)" in header.content.plain
        app.transcript.finish_activity()
        await assert_header()

        # Block, message, and run boundaries disarm text stall so a new block restarts first-token indicator.
        text = TextContent("visible")
        for end in (
            stream_event("text_end", text),
            stream_event("done", text, index=-1),
            stream_event("error", text, index=-1),
            stream_event("thinking_start", text, ThinkingContent("checking"), index=1),
            AgentEvent("message_start", message=AssistantMessage()),
        ):
            app.activity.begin(clock.now, None)
            await poll_events(app, AgentEvent("agent_start"), AgentEvent("turn_start"))
            await poll_events(app, stream_event("text_delta", text, delta="visible"))
            assert not app.transcript.activity_card.thought_header.display
            await poll_events(app, end)
            clock.now += 0.5
            await poll_events(app, stream_event("text_start", TextContent("")))
            header = app.transcript.activity_card.thought_header
            assert header.display and "Responding…" in header.content.plain
        card = app.transcript.activity_card
        await poll_events(app, stream_event("text_delta", text))
        app.transcript.finish_activity()
        assert app.transcript.activity_card is None and not card.thought_header.display

        # Narrow-screen text stall preserves manual scroll and editor draft.
        await pilot.resize_terminal(40, 16)
        app.activity.begin(clock.now, None)
        await poll_events(app, AgentEvent("agent_start"), AgentEvent("turn_start"))
        long_text = "\n\n".join(f"Paragraph {i}" for i in range(35))
        await poll_events(app, stream_event("text_delta", TextContent(long_text)))
        app.editor.load_text("next message")
        await pilot.pause()
        await pilot.press("pageup")
        await pilot.pause()
        view = app.transcript
        y = view.scroll_y
        assert 0 < y < view.max_scroll_y and not view.follow_latest
        narrow_header = view.activity_card.thought_header
        for stalled in (True, False):
            if stalled:
                clock.now += 2
                await app.poll()
            else:
                await poll_events(app, stream_event("text_delta", TextContent(long_text + "."), delta="."))
            await pilot.pause()
            assert narrow_header.display == stalled
            if stalled:
                assert narrow_header.region.height == 1 and narrow_header.region.width <= 40
            assert view.scroll_y == y and not view.follow_latest and app.editor.text == "next message"
            assert app.editor.render_line(0).text.rstrip() == "› next message"

    # Replayed streams never arm text stall.
    async with live_turn() as (app, _pilot, clock):
        await app.transcript.load_history([
            {"type": "custom", "kind": "transcript_run_start"},
            {
                "type": "custom",
                "kind": "transcript_stream",
                "data": {"stream_type": "text_delta", "index": 0, "block": {"type": "text", "text": "saved"}},
            },
        ])
        card = app.transcript.query_one(AssistantView)
        assert card.events[0].text == "saved" and app.transcript.activity_card is None
        assert not card.active_events and not card.thought_header.display
        clock.now += 5
        await app.poll()
        assert not card.thought_header.display


async def test_visible_events_waiting_and_error_recovery_govern_activity_header(live_turn):
    async with live_turn() as (app, _, clock):
        card = app.transcript.activity_card
        text = TextContent("partial")
        await poll_events(app, stream_event("text_start", text))
        search = RawContent("openai-responses", {"type": "web_search_call", "id": "a", "status": "in_progress"})
        server = RawContent("anthropic", {"type": "server_tool_use", "id": "b", "name": "web_search"})
        await poll_events(app, stream_event("native_tool_start", text, search, index=1),
                          stream_event("native_tool_start", text, search, server, index=2))
        clock.now += 3
        await app.poll()
        assert {row.call_id for row in card.active_events if row.kind == "tool_call"} == {"a", "b"}
        assert not card.thought_header.display
        search.data["status"] = "completed"
        await poll_events(app, stream_event("native_tool_end", text, search, server, index=1))
        assert not card.thought_header.display
        result = RawContent("anthropic", {"type": "web_search_tool_result", "tool_use_id": "b", "content": []})
        await poll_events(app, stream_event("native_tool_end", text, search, server, result, index=3))
        assert card.thought_header.display and "Responding… (3s)" in card.thought_header.content.plain

        # Child agent events stay isolated from the main transcript.
        child = TextContent("child text")
        await poll_events(app, stream_event("text_delta", child, agent="explorer"),
                          AgentEvent("message_end", agent="explorer", message=AssistantMessage([child])))
        assert card.thought_header.display
        await poll_events(app, stream_event("thinking_start", text, search, server, result,
                                             ThinkingContent("checking"), index=4))
        clock.now += 3
        await app.poll()
        assert not card.thought_header.display and {row.kind for row in card.active_events} == {"thinking"}

        # Waiting state overrides fast text; aborted/error turns end cleanly and recover next turn.
        await poll_events(app, stream_event("text_delta", TextContent("fast"), delta="fast"))
        assert not app.transcript.activity_card.thought_header.display
        for key in ("approval", "input", "closing"):
            waiting = app.session.t("ui.state." + key)
            app.activity.waiting = waiting
            app.activity.tick()
            app.transcript.show_activity(app.activity.content, waiting=waiting)
            await app.transcript.consume(stream_event("text_delta", TextContent("fast " + key), delta=key))
            assert app.transcript.activity_card.thought_header.display
            assert f"{waiting}…" in app.transcript.activity_card.thought_header.content.plain
            clock.now += 0.1
            await app.poll()
            assert not app.transcript.activity_card.thought_header.display

        for reason in ("aborted", "error"):
            await poll_events(app, stream_event("text_delta", TextContent("fast"), delta="fast"))
            clock.now += 2
            await app.poll()
            old_card = app.transcript.activity_card
            assert old_card.thought_header.display
            await poll_events(app, AgentEvent("message_end", message=AssistantMessage([text], stop_reason=reason)))
            app.ui.push("done", RunFinished(1))
            await app.poll()
            assert not old_card.thought_header.display and not old_card.active_events

            app.activity.begin(clock.now, None)
            await poll_events(app, AgentEvent("agent_start"), AgentEvent("turn_start"),
                              stream_event("text_start", TextContent("")))
            fresh = app.transcript.activity_card
            assert fresh is not old_card and not old_card.thought_header.display
            assert fresh.thought_header.display and "Responding… (0s)" in fresh.thought_header.content.plain
            await poll_events(app, stream_event("text_delta", TextContent("recovered")))
            assert not fresh.thought_header.display


def test_activity_phases_elapsed_time_and_terminal_outcomes(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(activity_module, "time", SimpleNamespace(monotonic=lambda: clock[0], strftime=lambda _: "16:44"))

    activity = RunActivity()
    activity.begin(clock[0], "high")
    activity.consume(AgentEvent("agent_start"))
    assert "Thinking… (0s · thinking with high effort)" in str(activity.content)
    initial_frame = str(activity.content)[0]
    clock[0] += 0.2
    activity.tick()
    assert str(activity.content)[0] != initial_frame

    stream = lambda kind, agent="main": activity.consume(  # noqa: E731
        AgentEvent("message_update", agent=agent, stream_event=StreamEvent(kind, AssistantMessage()))
    )
    clock[0] = 165.0
    stream("thinking_delta")
    assert "Thinking… (1m 5s" in str(activity.content)
    stream("text_delta", agent="explorer")
    activity.consume(AgentEvent("tool_execution_start", agent="explorer", tool_call_id="child", tool_name="bash"))
    assert "Thinking…" in str(activity.content) and not activity.running_tools
    stream("text_start")
    assert "Responding… (1m 5s)" in str(activity.content)
    stream("toolcall_start")
    assert "Preparing tools…" in str(activity.content)
    for call_id, name in (("one", "read"), ("two", "glob")):
        activity.consume(AgentEvent("tool_execution_start", tool_call_id=call_id, tool_name=name))
    assert "Running 2 tools…" in str(activity.content)
    activity.consume(AgentEvent("tool_execution_end", tool_call_id="one"))
    assert "Running glob…" in str(activity.content)
    activity.consume(AgentEvent("tool_execution_end", tool_call_id="two"))
    stream("retry")
    assert "Retrying… (1m 5s)" in str(activity.content)
    stream("thinking_delta")
    assert "Thinking… (1m 5s" in str(activity.content)

    activity.waiting = "Waiting for approval"
    activity.tick()
    assert "Waiting for approval… (1m 5s)" in str(activity.content)
    assert activity.finish(RunFinished(1), 172.0) == "✻ Worked for 1m 12s · done 16:44"
    frozen = str(activity.content)
    clock[0] = 900.0
    activity.tick()
    assert str(activity.content) == frozen and not activity.display and activity.started_at is None
    assert activity.finish(RunFinished(1), 900.0) is None

    for reason, result, expected in (
        ("stop", RunFinished(1, interrupted=True), "Interrupted"), ("aborted", RunFinished(1), "Interrupted"),
        ("stop", RunFinished(1, failed=True), "Failed"), ("error", RunFinished(1), "Failed"),
        ("refusal", RunFinished(1), "Stopped"), ("length", RunFinished(1), "Stopped"),
        ("search_paused", RunFinished(1), "Stopped"), ("turn_limit", RunFinished(1), "Stopped"),
    ):
        activity.begin(100, "medium")
        activity.consume(AgentEvent("agent_start"))
        activity.consume(AgentEvent("message_end", message=AssistantMessage(stop_reason=reason)))
        assert activity.finish(result, 103) == f"✻ {expected} after 3s"
        assert not activity.display and activity.started_at is None


async def test_live_run_animation_concurrent_command_and_terminal_summaries(ui, make_session):
    entered, release = threading.Event(), threading.Event()

    def response(_context):
        entered.set()
        assert release.wait(4), "Test did not release the model response"
        return faux.reply("Ready now.")

    session = make_session(response, faux.error("offline"), faux.reply("cancel me", delay=4), "recovered", ui=ui)
    app = VirgoApp(session, ui, initial="Wait for the first token")
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for(pilot, lambda: entered.is_set() and app.transcript.activity_card is not None)
            card = app.transcript.activity_card
            await wait_for(pilot, lambda: "Thinking…" in str(card.thought_header.content))
            assert app.activity.display and "Thinking…" in str(app.activity.content)
            assert len(app.transcript.query(AssistantView)) == 1 and card.thought_header.display
            assert not card.thought_header.can_focus and not app.transcript.query(".speaker") and not app.query("#activity")
            started_at = app.activity.started_at
            first_frame = str(card.thought_header.content)[0]
            await wait_for(pilot, lambda: str(card.thought_header.content)[0] != first_frame)
            app.controller.submit("/help")
            await wait_for(pilot, lambda: bool(app.transcript.query(".notice")))
            assert app.activity.started_at == started_at and app.activity.display and not summaries(app)
            release.set()
            await wait_for(pilot, lambda: len(summaries(app)) == 1)
            assert summaries(app)[0].startswith("✻ Worked for ") and not app.activity.display
            await pilot.pause(0.2)
            assert len(summaries(app)) == 1

            app.controller.submit("request that fails")
            await wait_for(pilot, lambda: len(summaries(app)) == 2)
            assert summaries(app)[1].startswith("✻ Failed after ") and not app.activity.display

            app.controller.submit("request to interrupt")
            await wait_for(pilot, lambda: len(faux.CALLS["test"]) == 3
                           and session.main.agent.running and app.activity.display)
            await pilot.press("escape")
            await wait_for(pilot, lambda: len(summaries(app)) == 3)
            assert summaries(app)[2].startswith("✻ Interrupted after ") and app.editor.prompt_marker == "›"
            assert not app.activity.display

            app.controller.submit("try again")
            await wait_for(pilot, lambda: len(summaries(app)) == 4)
            assert summaries(app)[3].startswith("✻ Worked for ") and not app.activity.display
    finally:
        release.set()


async def test_queued_runs_and_automatic_wake_get_separate_summaries_but_local_commands_do_not(run_app):
    async with run_app("first", "second", "notification") as (app, pilot):
        session = app.session
        await pilot.pause()
        app._poll_timer.pause()
        app.controller.submit("first request")
        await asyncio.to_thread(app.controller._worker.join, 1)
        assert not app.controller._worker.is_alive() and app.controller.busy and not session.busy
        app.controller.submit("second request")
        assert app.controller.pending == ["after this run: second request"]
        await app.poll()
        app._poll_timer.resume()
        await wait_for(pilot, lambda: len(summaries(app)) == 2 and not app.controller.busy)
        order = [
            "user" if c.has_class("user-message") else "summary"
            for c in app.transcript.children
            if c.has_class("user-message") or (c.has_class("notice") and str(c.content).startswith("✻ "))
        ]
        assert order == ["user", "summary", "user", "summary"]
        session.notify("background work finished")
        await wait_for(pilot, lambda: len(summaries(app)) == 3 and not app.controller.busy)
        assert all(summary.startswith("✻ Worked for ") for summary in summaries(app))
        app.controller.submit("/model")
        await wait_for(pilot, lambda: app.query_one("#preferences").display)
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.controller.busy and not app._polling and not app.activity.display)
        assert len(summaries(app)) == 3 and not app.activity.display and len(faux.CALLS["test"]) == 3


async def test_activity_stays_in_message_on_narrow_screen_and_preserves_scroll_position(ui, make_session):
    entered, release = threading.Event(), threading.Event()

    def response(_context):
        entered.set()
        assert release.wait(5), "Test did not release the model response"
        return faux.reply("new answer")

    session = make_session(faux.reply("\n\n".join(f"Paragraph {i}." for i in range(40))), response, ui=ui)
    app = VirgoApp(session, ui, initial="long answer")
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for(pilot, lambda: len(summaries(app)) == 1)
            await pilot.press("ctrl+home")
            await wait_for(pilot, lambda: app.transcript.scroll_y == 0 and not app.transcript.follow_latest)
            app._poll_timer.pause()
            app.editor.load_text("next answer")
            await pilot.press("enter")
            assert app.controller.busy and not app.activity.display and app.editor.render_line(0).text.startswith("› ")
            assert "Esc interrupt" in app.query_one("#hints").render_line(0).text
            app._poll_timer.resume()
            await wait_for(pilot, lambda: entered.is_set() and app.activity.display)
            for width, height in ((40, 16), (80, 24)):
                await pilot.resize_terminal(width, height)
                await pilot.pause(0.15)
                header = app.transcript.activity_card.thought_header
                assert header.region.height == 1 and header.parent is app.transcript.activity_card
                assert header.region.width <= width and app.query_one("#status").region.bottom <= height
                status = app.query_one("#status")
                assert "Thinking" not in status.render_line(0).text
                first = str(header.content)[0]
                await wait_for(pilot, lambda first=first, header=header: str(header.content)[0] != first)
                assert app.editor.render_line(0).text.startswith("› ") and not app.query("#activity")
                assert app.transcript.scroll_y == 0 and not app.transcript.follow_latest
            await pilot.click("#jump")
            await wait_for(pilot, lambda: app.transcript.follow_latest and "Thinking" not in str(status.content))
            assert header.display and "Thinking" in str(header.content)
            await pilot.press("ctrl+home")
            release.set()
            await wait_for(pilot, lambda: len(summaries(app)) == 2)
            await pilot.pause()
            assert app.transcript.scroll_y == 0 and not app.transcript.follow_latest
            assert "Thinking" not in str(app.query_one("#status").content)
    finally:
        release.set()


async def test_draft_marker_stays_static_when_event_header_scrolls_away(run_app):
    async with run_app(size=(50, 16)) as (app, pilot):
        await pilot.pause()
        text = "\n\n".join(f"Paragraph {i}" for i in range(35))
        visible_marker = lambda: app.screen._compositor.render_strips()[app.editor.content_region.y].crop(  # noqa: E731
            app.editor.content_region.x, app.editor.content_region.x + 1,
        ).text
        for reasoning in (False, True):
            app.activity.begin(activity_module.time.monotonic(), "high")
            app.controller.busy = True
            message = AssistantMessage([ThinkingContent(text) if reasoning else TextContent(text)])
            await deliver(app.transcript, "message_start", message=message)
            await stream_update(app.transcript, "thinking_delta" if reasoning else "text_delta", message, index=0)
            if reasoning:
                await pilot.press("ctrl+t")
            app.editor.load_text("下一条消息")
            await pilot.pause()
            row = app.transcript.activity_card.events[0]
            assert row.header.region.bottom <= app.transcript.region.y and visible_marker() == "›"
            first = row.activity_frame
            await wait_for(pilot, lambda row=row, first=first: row.activity_frame != first)
            assert visible_marker() == "›"
            if reasoning:
                title = row.header.content
                assert title.plain.startswith(row.activity_frame + " Thinking")
                assert str(title.spans[0].style) == app.theme_variables["accent"]
            else:
                assert not row.header.display
            assert app.editor.render_line(0).text[2:].rstrip() == app.editor.text == "下一条消息"
            app.controller.busy = False
            app.activity.reset()
            app.transcript.finish_activity()
            await wait_for(pilot, lambda: app.editor.render_line(0).text.startswith("› 下一条消息"))
            await app.transcript.load_history([])
            app.editor.clear()


async def test_footer_and_thinking_banner_follow_model_effort(ui, make_session):
    session = make_session(ui=ui, settings={"effort": "medium"})
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        for spec, suffix, effort in (
            ("kimi/kimi-k3.1-pro", "kimi-k3.1-pro · medium→default", "default"),
            ("faux/test", "  test", None),
            ("deepseek/deepseek-flash", "deepseek-flash · medium→high", "high"),
        ):
            session.set_model(spec)
            ui.push("run_start", 1)
            ui.on_event(AgentEvent("agent_start"))
            await wait_for(pilot, lambda spec=spec, suffix=suffix: (
                app.activity.display
                and "Thinking…" in str(app.activity.content)
                and str(app.query_one("#status", Static).content).endswith(suffix)
            ))
            content = str(app.activity.content)
            assert ("effort" not in content) if effort is None else (f"thinking with {effort} effort" in content)
            app.activity.reset()
        await pilot.resize_terminal(35, 16)
        await pilot.pause()
        assert str(app.query_one("#status", Static).content).endswith("deepseek-flash · high")
