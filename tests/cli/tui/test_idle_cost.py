"""An idle fullscreen frontend neither re-lays out nor walks the transcript each frame."""

from __future__ import annotations

import gc
import tracemalloc
from types import SimpleNamespace
from unittest.mock import patch

from rich.text import Text
from textual.css.query import DOMQuery
from textual.widgets import Markdown, Static

from virgo.agent.types import AgentEvent
from virgo.ai.stream import StreamEvent
from virgo.ai.types import AssistantMessage, TextContent
from virgo.cli.tui import transcript as transcript_module
from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.bridge import FullscreenUI

from tests.support.tui import deliver, mounted_transcript, refresh_transcript


async def test_idle_frames_neither_relayout_nor_walk_the_transcript(ui, broker_session, monkeypatch):
    session = broker_session(ui=ui)
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause(0.2)
        app.update_status()  # settle every label once
        updates, walks = [], []
        original_update, original_bool = Static.update, DOMQuery.__bool__
        monkeypatch.setattr(Static, "update", lambda self, *a, **kw: (updates.append(self.id), original_update(self, *a, **kw))[1])
        monkeypatch.setattr(DOMQuery, "__bool__", lambda self: (walks.append(1), original_bool(self))[1])
        for _ in range(20):
            app.last_status = 0  # also force the twice-a-second status refresh
            await app.poll()
        # Each Static.update relayouts every widget, and query truthiness matches every
        # widget: both made an idle long conversation use a full CPU core.
        assert updates == [] and walks == []
        session.services["execution"].select_mode("read-only")
        app.update_status()
        assert "Read-Only" in str(app.screen_stack[0].query_one("#status", Static).content)


async def test_activity_label_refresh_via_poll_does_not_relayout(run_app, monkeypatch):
    async with run_app() as (app, pilot):
        await pilot.pause(0.1)
        app.ui.push("run_start", 1)
        app.ui.on_event(AgentEvent("agent_start"))
        app.ui.on_event(AgentEvent("turn_start"))
        await app.poll()
        card = app.transcript.activity_card
        assert card is not None
        app.update_status()
        updates = []
        original = Static.update
        monkeypatch.setattr(Static, "update", lambda self, content="", *, layout=True: (
            updates.append((self, layout)), original(self, content, layout=layout))[1])
        for _ in range(5):
            app.activity.started_at -= 0.12
            await app.poll()
            before = len(updates)
            app.update_status()
            assert len(updates) == before
        assert {widget for widget, _ in updates} == {card.thought_header}
        assert not any(layout for _, layout in updates)
        assert "Thinking" in card.thought_header.content.plain


async def test_text_stall_frames_skip_hidden_repaints_and_visible_relayouts(monkeypatch):
    now = 100.0
    monkeypatch.setattr(transcript_module, "time", SimpleNamespace(monotonic=lambda: now))

    async with mounted_transcript() as (view, pilot):

        async def send_text(text):
            stream = StreamEvent("text_delta", AssistantMessage([TextContent(text)]), index=0, delta=text[-1])
            await deliver(view, "message_update", stream_event=stream)

        await send_text("a")
        header = view.activity_card.thought_header
        with patch.object(header, "update", wraps=header.update) as repaint:
            for text in ("ab", "abc", "abcd"):
                now += 0.25
                await send_text(text)
                view.show_activity(Text(f"{text[-1]} Responding… (0s)"))
                assert not header.display
            repaint.assert_not_called()

        now += 2
        view.show_activity(Text("✻ Responding… (2s)"))
        assert header.display
        # Wait for the content mount and resulting layout before measuring only idle frames.
        await view.activity_card.events[0].flush_markdown()
        await refresh_transcript(view, pilot)
        with (
            patch.object(header, "update", wraps=header.update) as repaint,
            patch.object(Markdown, "update", autospec=True, side_effect=Markdown.update) as markdown,
            patch.object(pilot.app.screen, "_refresh_layout", wraps=pilot.app.screen._refresh_layout) as relayout,
        ):
            for frame in ("✽", "✻", "✶"):
                label = Text(f"{frame} Responding… (2s)")
                view.show_activity(label)
                view.show_activity(label)
                await pilot.pause()
            assert repaint.call_count == 3
            assert all(call.kwargs == {"layout": False} for call in repaint.call_args_list)
            markdown.assert_not_called()
            relayout.assert_not_called()


def _push_text(ui, message, delta):
    message.content[0].text += delta
    stream = StreamEvent("text_delta", message, index=0, delta=delta)
    ui.on_event(AgentEvent("message_update", message=message, stream_event=stream))


def test_blocked_bridge_retains_linear_memory_for_one_growing_block():
    def measure(count):
        ui = FullscreenUI()
        message = AssistantMessage([TextContent("")])
        delta = "0123456789abcdef"
        gc.collect()
        tracemalloc.start()
        try:
            for _ in range(count):
                _push_text(ui, message, delta)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        update, = ui.drain()
        assert update.payload.stream_event.partial.text() == delta * count
        return peak

    small, large = measure(500), measure(2000)
    assert large <= 6 * small, (small, large)


async def test_hidden_pane_coalesces_across_polls_and_restores_full_text(ui, make_session):
    session = make_session(ui=ui, persist=True)
    app = VirgoApp(session, ui)
    message = AssistantMessage([TextContent("")])
    async with app.run_test(size=(80, 24)):
        original = app._pane
        _push_text(ui, message, "shown")
        await app.poll()
        assert app.transcript.activity_card.events[0].text == "shown"
        unsubscribe = session.bus.on("pending_work", lambda *_: True)
        try:
            await app.change_conversation("new")
        finally:
            unsubscribe()
        assert app._pane is not original
        for _ in range(25):
            _push_text(ui, message, " more")
            await app.poll()
        assert len(original.updates) == 1
        await app.change_conversation(original.key)
        await app.poll()
        assert app.transcript.activity_card.events[0].text == "shown" + " more" * 25
