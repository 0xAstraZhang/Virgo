"""Real-session fixtures for Textual's asyncio test driver."""

import pytest

from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.bridge import FullscreenUI


@pytest.fixture(autouse=True)
def anyio_backend():
    return "asyncio"


@pytest.fixture
def ui():
    return FullscreenUI()


@pytest.fixture
def make_app(make_session, ui):
    def build(*responses, initial=None, **options):
        return VirgoApp(make_session(*responses, ui=ui, **options), ui, initial=initial)

    return build
