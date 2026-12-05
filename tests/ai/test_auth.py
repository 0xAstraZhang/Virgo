"""The credential store: file permissions, refresh, and request-only secrets."""

from __future__ import annotations

import json
import multiprocessing
import os
import threading
import time
from urllib.parse import parse_qs

import pytest

from virgo import ai
from virgo.ai.auth import AuthStore, authenticated_model

from tests.support.http import PROXY_VARIABLES, FixtureHandler, bypass_proxies, serve


def test_store_permissions_merge_logout_and_malformed_preservation(tmp_path):
    path = tmp_path / "private" / "auth.json"
    store = AuthStore(path)
    store.set("one", {"type": "api_key", "key": "first-secret"})
    AuthStore(path).set("two", {"type": "api_key", "key": "second-secret"})
    assert set(store.all()) == {"one", "two"}
    if os.name == "posix":  # Windows st_mode does not represent POSIX permissions.
        assert path.stat().st_mode & 0o777 == 0o600
    assert store.remove(["one", "missing"]) == ["one"]
    assert store.all()["two"]["key"] == "second-secret"
    path.write_text('{"secret": broken}')
    with pytest.raises(ValueError, match="Invalid credentials file"):
        store.set("three", {"type": "api_key", "key": "third"})
    assert path.read_text() == '{"secret": broken}'


def test_expired_credentials_refresh_once_across_store_instances(tmp_path, monkeypatch):
    from virgo.ai import oauth

    path = tmp_path / "auth.json"
    AuthStore(path).set("xai", {"type": "oauth", "access": "old", "refresh": "refresh", "expires": 0})
    calls = []

    def refresh(provider, credential, signal=None):
        calls.append(provider)
        time.sleep(0.03)
        return {**credential, "access": "new", "refresh": "rotated", "expires": time.time() + 3600}

    monkeypatch.setattr(oauth, "refresh", refresh)
    results = []
    threads = [threading.Thread(target=lambda: results.append(AuthStore(path).credential("xai"))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert calls == ["xai"]
    assert all(result["access"] == "new" for result in results)
    assert AuthStore(path).all()["xai"]["refresh"] == "rotated"


def test_refresh_failure_keeps_saved_credential(tmp_path, monkeypatch):
    from virgo.ai import oauth

    store = AuthStore(tmp_path / "auth.json")
    old = {"type": "oauth", "access": "old", "refresh": "refresh", "expires": 0}
    store.set("xai", old)

    def fail(*args, **kwargs):
        raise ValueError("Login expired")

    monkeypatch.setattr(oauth, "refresh", fail)
    with pytest.raises(ValueError, match="Login expired"):
        store.credential("xai")
    assert store.all()["xai"] == old


def test_cancelled_refresh_returns_aborted_stream(tmp_path):
    store = AuthStore(tmp_path / "auth.json")
    store.set("xai", {"type": "oauth", "access": "old", "refresh": "refresh", "expires": 0})
    model = ai.resolve_model("xai/grok-4.3")
    model.auth_path = str(store.path)
    signal = threading.Event()
    signal.set()
    message = ai.stream(model, ai.Context("", []), ai.StreamOptions(signal=signal)).result()
    assert message.stop_reason == "aborted"
    assert store.all()["xai"]["access"] == "old"


def test_request_copy_reads_latest_credentials_without_retaining_secrets(tmp_path):
    store = AuthStore(tmp_path / "auth.json")
    model = ai.resolve_model("deepseek/deepseek-flash")
    model.auth_path = str(store.path)
    store.set("deepseek", {"type": "api_key", "key": "key-1"})
    assert authenticated_model(model).options["apiKey"] == "key-1"
    store.set("deepseek", {"type": "api_key", "key": "key-2"})
    assert authenticated_model(model).options["apiKey"] == "key-2"
    store.remove(["deepseek"])
    assert "apiKey" not in authenticated_model(model).options
    assert "apiKey" not in model.options


def test_account_token_cannot_follow_custom_endpoint(tmp_path):
    store = AuthStore(tmp_path / "auth.json")
    store.set("xai", {"type": "oauth", "access": "secret", "refresh": "refresh", "expires": time.time() + 3600})
    model = ai.resolve_model("xai/grok-4.3", {"xai": {"baseUrl": "https://custom.invalid"}})
    model.auth_path = str(store.path)
    with pytest.raises(ValueError, match="official endpoint"):
        authenticated_model(model)


def _serve_form_token(handler_fn):
    class Handler(FixtureHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("content-length", 0))
            form = parse_qs(self.rfile.read(length).decode("utf-8"))
            status, payload = handler_fn(form)
            self.send_body(json.dumps(payload).encode(), status=status,
                           content_type="application/json", content_length=True)

    return serve(Handler)


@pytest.mark.parametrize("cancel_at", ["before", "response", "parsed"])
def test_refresh_cancellation_preserves_rotation_over_http(tmp_path, monkeypatch, cancel_at):
    from virgo.ai import oauth

    bypass_proxies(monkeypatch)
    path = tmp_path / "auth.json"
    old = {"type": "oauth", "access": "old", "refresh": "old-refresh", "expires": 0}
    AuthStore(path).set("xai", old)
    signal = threading.Event()
    calls = []

    def respond(form):
        calls.append(form["refresh_token"][0])
        if cancel_at == "response":
            signal.set()
        return 200, {"access_token": "new", "refresh_token": "rotated"}

    orig_refresh = oauth.refresh

    def finish_refresh(*args, **kwargs):
        updated = orig_refresh(*args, **kwargs)
        if cancel_at == "parsed":
            signal.set()
        return updated

    with _serve_form_token(respond) as url:
        monkeypatch.setattr(oauth, "XAI_TOKEN", url)
        monkeypatch.setattr(oauth, "refresh", finish_refresh)
        if cancel_at == "before":
            signal.set()
        with pytest.raises(ValueError, match="cancelled"):
            AuthStore(path).credential("xai", signal)

    if cancel_at == "before":
        assert AuthStore(path).all()["xai"] == old
        assert calls == []
    else:
        saved = AuthStore(path).all()["xai"]
        assert (saved["access"], saved["refresh"]) == ("new", "rotated")
        assert AuthStore(path).credential("xai") == saved
        assert calls == ["old-refresh"]


@pytest.mark.parametrize(("status", "body"), [
    (401, {"error": "invalid_grant"}),
    (200, {"refresh_token": "invalid-without-access"}),
])
def test_invalid_refresh_over_http_keeps_existing_credential(tmp_path, monkeypatch, status, body):
    from virgo.ai import oauth

    bypass_proxies(monkeypatch)
    store = AuthStore(tmp_path / "auth.json")
    old = {"type": "oauth", "access": "old", "refresh": "old-refresh", "expires": 0}
    store.set("xai", old)
    with _serve_form_token(lambda _: (status, body)) as url:
        monkeypatch.setattr(oauth, "XAI_TOKEN", url)
        with pytest.raises(oauth.AuthError):
            store.credential("xai")
    assert AuthStore(store.path).all()["xai"] == old


def _refresh_in_process_over_http(path, token_url, at_lock, results):
    from virgo.ai import oauth

    for key in PROXY_VARIABLES:
        os.environ.pop(key, None)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    oauth.XAI_TOKEN = token_url
    store = AuthStore(path)
    locked = store.locked

    def enter_lock():
        at_lock.wait(timeout=10)
        return locked()

    store.locked = enter_lock
    results.put(store.credential("xai"))


def test_concurrent_processes_share_one_refresh_over_http(tmp_path, monkeypatch):
    bypass_proxies(monkeypatch)
    store = AuthStore(tmp_path / "auth.json")
    store.set("xai", {"type": "oauth", "access": "old", "refresh": "old-refresh", "expires": 0})
    ctx = multiprocessing.get_context("spawn")
    at_lock, results = ctx.Barrier(2), ctx.Queue()
    calls = []

    def respond(form):
        calls.append(form["refresh_token"][0])
        return 200, {"access_token": "new", "refresh_token": "rotated"}

    with _serve_form_token(respond) as url:
        workers = [
            ctx.Process(target=_refresh_in_process_over_http, args=(store.path, url, at_lock, results))
            for _ in range(2)
        ]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(15)
                assert worker.exitcode == 0
            saved = AuthStore(store.path).all()["xai"]
            assert calls == ["old-refresh"] and saved["refresh"] == "rotated"
            assert results.get(timeout=1) == results.get(timeout=1) == saved
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.kill()
                    worker.join()
            results.close()
