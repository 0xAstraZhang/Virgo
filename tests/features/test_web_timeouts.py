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


@pytest.mark.parametrize(("reader_seconds", "page_seconds", "outcome"), [
    (19, 0.5, "success"),
    (19, 2, "timeout"),
    (20, None, "timeout"),
    (19, None, "cancelled"),
], ids=["within-budget", "over-budget", "exhausted", "cancelled"])
def test_auto_fetch_shares_deadline(make_session, monkeypatch, reader_seconds, page_seconds, outcome):
    elapsed = 0
    bypass_proxies(monkeypatch)
    monkeypatch.setattr(web_fetch, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setenv("FETCH_TEST_KEY", "test-key")
    session = make_session(refresh_models=False, settings={"fetch": {"backend": "deepseek", "apiKeyEnv": "FETCH_TEST_KEY"}})

    def respond(request):
        nonlocal elapsed
        if request["path"] == "/reader":
            elapsed += reader_seconds
            if outcome == "cancelled":
                session.main.agent.signal.set()
            return {"status": 503}
        elapsed += page_seconds or 0
        return {"content_type": "text/plain", "body": b"Evidence"}

    with fake_api(replies=respond) as server:
        monkeypatch.setattr(web_fetch, "DEEPSEEK_URL", server["url"] + "/reader")
        port = int(server["url"].rsplit(":", 1)[1])
        public_ip = "93.184.216.34"
        connect = socket.create_connection
        page_timeouts = []

        def local_connect(address, timeout, **kwargs):
            if address == (public_ip, port):
                page_timeouts.append(timeout)
            else:
                assert address == ("127.0.0.1", port)
            return connect(("127.0.0.1", port), timeout, **kwargs)

        monkeypatch.setattr(socket, "create_connection", local_connect)
        result = run_tool(session, "Read the page", "web_fetch", {"url": f"http://{public_ip}:{port}/page"})
        receipt = json.loads(result.text())
        if outcome == "success":
            assert not result.is_error and receipt["backend"] == "http" and receipt["content"] == "Evidence"
        else:
            assert result.is_error and receipt["error"] == english(f"tools.fetch.{outcome}"), receipt
            if outcome == "cancelled":
                assert result.details["cancelled"]
        paths = [r["path"] for r in server["requests"]]
        assert paths == (["/reader"] if page_seconds is None else ["/reader", "/page"])
        assert page_timeouts == ([] if page_seconds is None else [20 - reader_seconds])


@pytest.mark.parametrize("mode", ["statuses", "transport-errors"])
def test_auto_fetch_failure_evidence_loopback(make_session, monkeypatch, mode):
    elapsed = 0
    bypass_proxies(monkeypatch)
    monkeypatch.setattr(web_fetch, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setenv("FETCH_TEST_KEY", "fixture-key")
    session = make_session(refresh_models=False, settings={
        "compaction": {"enabled": False},
        "fetch": {"backend": "deepseek", "apiKeyEnv": "FETCH_TEST_KEY"},
    })

    def respond(request):
        nonlocal elapsed
        if request["path"] == "/reader":
            elapsed += 19
            if mode == "transport-errors":
                return {"drop": True, "body": b'{"partial":'}
            return {"status": 503, "response_headers": {"Retry-After": "8"}}
        return {"status": 429, "response_headers": {"Retry-After": "4"}}

    with fake_api(replies=respond) as server:
        monkeypatch.setattr(web_fetch, "DEEPSEEK_URL", server["url"] + "/reader")
        port = int(server["url"].rsplit(":", 1)[1])
        public_ip = "93.184.216.34"
        connect = socket.create_connection

        def local_connect(address, timeout, **kwargs):
            if address == (public_ip, port) and mode == "transport-errors":
                raise OSError("ConnectError: connection refused for private host")
            if address == (public_ip, port):
                return connect(("127.0.0.1", port), timeout, **kwargs)
            return connect(address, timeout, **kwargs)

        monkeypatch.setattr(socket, "create_connection", local_connect)
        result = run_tool(
            session, "Read the guide", "web_fetch",
            {"url": f"http://{public_ip}:{port}/guide?ticket=private"},
        )
        assert result.is_error
        evidence = json.loads(result.text())
        assert "private" not in result.text() and "fixture-key" not in result.text()
        if mode == "transport-errors":
            assert "RemoteProtocolError" in evidence["deepseek_error"]
            assert "ConnectError" in evidence["error"] and "check network" in evidence["error"]
        else:
            assert [r["path"] for r in server["requests"]] == ["/reader", "/guide?ticket=private"]
            assert "503" in evidence["deepseek_error"] and '"Retry-After": "8"' in evidence["deepseek_error"]
            assert "429" in evidence["error"] and '"Retry-After": "4"' in evidence["error"]
