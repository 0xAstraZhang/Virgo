"""Real-session fixtures for Textual's asyncio test driver."""

from contextlib import asynccontextmanager

import pytest

from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.bridge import FullscreenUI
from virgo.cli.tui.controller import RunController


@pytest.fixture(autouse=True)
def anyio_backend():
    return "asyncio"


@pytest.fixture
def ui():
    return FullscreenUI()


@pytest.fixture
def make_app(make_session, ui):
    def build(*responses, initial=None, pick_session=False, **options):
        session = make_session(*responses, ui=ui, **options)
        return VirgoApp(session, ui, initial=initial, pick_session=pick_session)

    return build


@pytest.fixture
def run_app(make_app):
    @asynccontextmanager
    async def mount(*responses, size=(80, 24), **options):
        app = make_app(*responses, **options)
        async with app.run_test(size=size) as pilot:
            yield app, pilot

    return mount


@pytest.fixture
def start_controller(make_session, ui):
    def start(*responses, initial=None, **options):
        session = make_session(*responses, ui=ui, **options)
        controller = RunController(session, ui)
        controller.start(initial)
        return session, controller

    return start
