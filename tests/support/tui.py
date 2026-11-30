"""Helpers for Textual Pilot tests of the fullscreen frontend."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager

from textual.app import App, ComposeResult

from virgo.agent.types import AgentEvent
from virgo.ai.stream import StreamEvent
from virgo.ai.types import message_to_dict
from virgo.cli.tui.transcript import AssistantView, Transcript

from tests.support.harness import wait_until


async def wait_for(pilot, predicate, *, timeout: float = 4) -> None:
    """Let the app process events until ``predicate`` holds; fail the test if it never does."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "UI did not reach the expected state"
        await pilot.pause(0.01)


async def refresh_transcript(view, pilot):
    """Wait for already queued refresh callbacks, then process their updates."""
    refreshed = asyncio.Event()
    view.call_after_refresh(refreshed.set)
    await asyncio.wait_for(refreshed.wait(), 4)
    await pilot.pause()


def post_mouse(app, event_type, x, y, *, widget=None, delta_x=0, delta_y=0):
    """Queue a primary-button event at a screen coordinate without waiting for a refresh."""
    app.post_message(event_type(
        widget, x=x, y=y, screen_x=x, screen_y=y,
        delta_x=delta_x, delta_y=delta_y, button=1, shift=False, meta=False, ctrl=False,
    ))


def pump(controller, predicate=lambda c: not c.busy) -> list:
    """Poll a RunController (as the app's timer would) until ``predicate``; return the updates."""
    updates = []

    def done():
        updates.extend(controller.poll())
        return predicate(controller)

    wait_until(done, timeout=3)
    return updates


def has_reply(app, text) -> bool:
    return any(
        card.text == text and card.body._markdown == text for card in app.transcript.query(AssistantView)
    )


def form_is_ready(app, question=None) -> bool:
    request = app.input_request
    return (
        request is not None
        and (question is None or request.question == question)
        # State changes precede Textual's layout pass; geometry assertions need
        # the newly displayed form to have reached the screen as well.
        and app.query_one("#prompt-hints").region.height > 0
    )


class TranscriptApp(App):
    """A bare app around one Transcript, for rendering tests without a session."""

    def compose(self) -> ComposeResult:
        yield Transcript(id="transcript")


@asynccontextmanager
async def mounted_transcript(**options):
    """Mount a real Transcript in isolation and return its Textual pilot."""
    async with TranscriptApp().run_test(**options) as pilot:
        yield pilot.app.query_one(Transcript), pilot


def saved_entry(message) -> dict:
    """A message entry as the session store writes it."""
    return {"type": "message", "message": message_to_dict(message)}

async def deliver(view: Transcript, kind: str, **fields) -> None:
    """Drive the live transcript through its public event consumer."""
    await view.consume(AgentEvent(kind, **fields))


async def commit_message(view: Transcript, message, *, agent="main") -> None:
    await deliver(view, "message_end", message=message, agent=agent)


async def stream_update(view: Transcript, kind, partial, *, agent="main", **fields) -> None:
    await deliver(view, "message_update", agent=agent, stream_event=StreamEvent(kind, partial, **fields))
