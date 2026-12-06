"""Client web tools through a session, real loopback HTTP, and a virtual clock."""

import json
import socket
from types import SimpleNamespace

import pytest

from virgo.i18n import english
from virgo.tools import web, web_fetch

from tests.support.harness import run_tool
from tests.support.http import bypass_proxies, fake_api


def test_search_uses_saved_timeout_in_current_and_new_sessions(make_session, monkeypatch):
    elapsed = 0
    monkeypatch.setattr(web, "time", SimpleNamespace(monotonic=lambda: elapsed))
    bypass_proxies(monkeypatch)

    def respond(_request):
        nonlocal elapsed
        elapsed += 2
        return {"body": b'<a class="result__a" href="https://example.com/">Evidence</a>'}

    def search(session):
        return run_tool(session, "Search for evidence", "web_search", {"query": "evidence"})

    with fake_api(replies=respond) as server:
        monkeypatch.setattr(web, "DUCKDUCKGO_URL", server["url"] + "/search")
        session = make_session(refresh_models=False)
        assert not search(session).is_error
        session.settings.save_user({"search": {"timeout": 1}})
        for active in (session, make_session(refresh_models=False)):
            assert active.settings.get("search.timeout") == 1
            result = search(active)
            assert result.is_error and english("tools.search.timeout") in result.text(), result.text()
        assert [r["path"] for r in server["requests"]] == ["/search?q=evidence"] * 3


@pytest.mark.parametrize(("mode", "timeout", "reader_budget", "reader_seconds", "page_seconds", "outcome"), [
    ("auto", 20, 12, 0.4, 19.5, "success"),
    ("auto", 20, 12, 12, 7.5, "success"),
    ("auto", 10, 6, 6, 3.5, "success"),
    ("auto", 60, 52, 52, 7.5, "success"),
    ("auto", 20, 12, 12, 8, "timeout"),
    ("auto", 20, 12, 20, None, "timeout"),
    ("auto", 20, 12, 0.4, None, "cancelled"),
    ("builtin", 20, 20, 19, None, "reader-error"),
], ids=["fast-failure", "reserved-budget", "short-budget", "reserve-cap", "http-expired", "total-expired",
        "cancelled", "explicit-reader"])
def test_auto_fetch_shares_deadline(make_session, monkeypatch, mode, timeout, reader_budget, reader_seconds, page_seconds, outcome):
    now = 100.0
    bypass_proxies(monkeypatch)
    monkeypatch.setattr(web_fetch, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setenv("FETCH_TEST_KEY", "test-key")
    config = {"mode": mode, "timeout": timeout, "backend": "deepseek", "apiKeyEnv": "FETCH_TEST_KEY"}
    session = make_session(refresh_models=False, settings={"fetch": config})

    def respond(request):
        nonlocal now
        if request["path"] == "/reader":
            now += reader_seconds
            if outcome == "cancelled":
                session.main.agent.signal.set()
            return {"status": 503}
        now += page_seconds or 0
        return {"content_type": "text/plain", "body": b"Evidence"}

    with fake_api(replies=respond) as server:
        monkeypatch.setattr(web_fetch, "DEEPSEEK_URL", server["url"] + "/reader")
        port = int(server["url"].rsplit(":", 1)[1])
        public_ip = "93.184.216.34"
        connect = socket.create_connection
        reader_timeouts = []
        page_timeouts = []

        def local_connect(address, timeout, **kwargs):
            if address == (public_ip, port):
                page_timeouts.append(timeout)
            else:
                assert address == ("127.0.0.1", port)
                reader_timeouts.append(timeout)
            return connect(("127.0.0.1", port), timeout, **kwargs)

        monkeypatch.setattr(socket, "create_connection", local_connect)
        result = run_tool(session, "Read the page", "web_fetch", {"url": f"http://{public_ip}:{port}/page"})
        receipt = json.loads(result.content[0].text)
        if outcome == "success":
            assert not result.is_error and receipt["backend"] == "http" and result.content[1].text == "Evidence"
        elif outcome == "cancelled":
            assert result.is_error and result.details["cancelled"]
            assert receipt == {"error": english("tools.fetch.cancelled")}
        elif outcome == "reader-error":
            assert result.is_error and receipt["backend"] == "deepseek" and "503" in receipt["error"]
            assert "deepseek_error" not in receipt
        else:
            assert result.is_error and receipt["error"] == receipt["deepseek_error"] == english("tools.fetch.timeout")
            assert receipt["backend"] == ("deepseek" if page_seconds is None else "http")
        paths = [r["path"] for r in server["requests"]]
        assert paths == (["/reader"] if page_seconds is None else ["/reader", "/page"])
        assert reader_timeouts == [reader_budget]
        assert page_timeouts == pytest.approx([] if page_seconds is None else [timeout - reader_seconds])
