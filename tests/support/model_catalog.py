"""A gated model directory shared by session and fullscreen integration tests."""

import json
from contextlib import contextmanager
from threading import Event

from virgo.harness.session import AgentSession

from tests.support.http import FixtureHandler, bypass_proxies, serve


@contextmanager
def model_catalog(monkeypatch):
    bypass_proxies(monkeypatch)
    state = {
        "requests": [], "gate": Event(), "status": 200,
        "models": [
            {"id": "grok-4.7", "created": 300, "context_window": 600000, "max_output_tokens": 32000},
            {"id": "old", "created": 100},
        ],
    }

    class Handler(FixtureHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            state["gate"].wait(5)
            self.send_body(json.dumps({"data": state["models"]}).encode(), status=state["status"])


    with serve(Handler, join_handlers=True) as base_url:
        state["providers"] = {
            name: {"api": "openai", "baseUrl": f"{base_url}/{path}", "apiKey": "test"}
            for name, path in (("local", "v1"), ("other", "other"))
        }
        try:
            yield state
        finally:
            state["gate"].set()


@contextmanager
def catalog_session(tmp_path, catalog, ui):
    # Metadata tests exercise the session without probing or executing host shells.
    session = AgentSession(
        tmp_path, home=tmp_path / "home", model="local/grok-4.7", session=None, ui=ui,
        settings={"execution": {"mode": "no-limit"}, "providers": catalog["providers"]},
        extensions=False, shell_catalog=(),
    )
    try:
        yield session
    finally:
        catalog["gate"].set()
        session.shutdown()
