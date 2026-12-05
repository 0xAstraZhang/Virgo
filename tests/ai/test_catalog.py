"""Provider model directory requests, authentication, pagination and cancellation."""

from __future__ import annotations

import base64
import json
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from virgo.ai import catalog, catalog_versions, oauth
from virgo.ai.auth import AuthStore
from virgo.ai.auth_presets import AUTH_PRESETS
from virgo.ai.catalog_versions import CodexCatalogVersion
from virgo.ai.models import resolve_model

from tests.support.http import FixtureHandler, bypass_proxies, fake_api, serve


def _codex_jwt(account_id: str = "account") -> str:
    payload = json.dumps({"https://api.openai.com/auth": {"chatgpt_account_id": account_id}}).encode()
    return "header." + base64.urlsafe_b64encode(payload).decode().rstrip("=") + ".sig"


@pytest.fixture
def loopback_catalog(tmp_path, monkeypatch):
    bypass_proxies(monkeypatch)
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    def start(replies=None, **overrides):
        if replies is not None:
            return fake_api(replies=replies, content_type="application/json", **overrides)
        return fake_api(content_type="application/json", **overrides)

    return start


def test_catalog_directories_pagination_metadata_and_filtering(loopback_catalog, monkeypatch):
    assert resolve_model("deepseek/old-preset").base_url == "https://api.deepseek.com"
    with loopback_catalog(body=json.dumps({"data": [
        {"id": "brand-new-chat", "context_window": 456000, "max_output_tokens": 32000},
        {"id": "brand-new-chat"}, {"id": "text-embedding-3-large"}, {"id": "gpt-image-1"},
        {"id": "hidden-chat", "available": False}, {"id": "retired-chat", "status": "retired"},
        {"id": "bad\nmodel"}, {"id": "voice-only", "output_modalities": ["audio"]},
    ]}).encode()) as server:
        monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
        models = catalog.fetch_model_catalog(resolve_model("deepseek/old-preset", {"deepseek": {"baseUrl": server["url"]}}))
        assert [m.id for m in models] == ["brand-new-chat"]
        assert server["requests"][0]["path"] == "/models"
        assert server["requests"][0]["headers"]["authorization"] == "Bearer test-key"
        assert server["requests"][0]["json"] is None

    with loopback_catalog(body=json.dumps({"data": [
        {"id": "unix", "created": 1735689600},
        {"id": "iso", "created_at": "2025-01-01T08:00:00+08:00"},
        {"id": "release", "release_date": "2025-01-01", "created": 100},
        {"id": "invalid", "created_at": "not-a-date", "created": True},
        {"id": "undated"},
        {"id": "fallback", "released_at": "invalid", "created": 100},
    ]}).encode()) as server:
        models = catalog.fetch_model_catalog(resolve_model("openai/current", {"openai": {"baseUrl": server["url"]}}))
        assert [m.released_at for m in models] == [1735689600, 1735689600, 1735689600, None, None, 100]
        assert [m.id for m in models] == ["unix", "iso", "release", "invalid", "undated", "fallback"]

    with loopback_catalog(body=json.dumps({"data": [
        {"id": "unknown", "reasoning": True},
        {"id": "listed", "reasoning": ["low", "high"], "default_reasoning_level": "high"},
        {"id": "empty", "supported_reasoning_levels": [], "reasoning": True},
        {"id": "default-only", "default_reasoning_level": "medium"},
        {"id": "disabled", "supported_reasoning_levels": [{"effort": "low"}],
         "default_reasoning_level": "low", "capabilities": {"thinking": {"supported": False}}},
        {"id": "invalid", "supported_reasoning_levels": [None, {"effort": False}, 3],
         "default_reasoning_level": False},
    ]}).encode()) as server:
        metadata = {
            m.id: m.metadata
            for m in catalog.fetch_model_catalog(resolve_model("openai/current", {"openai": {"baseUrl": server["url"]}}))
        }
        assert metadata == {
            "unknown": {"reasoning": True},
            "listed": {"reasoning": True, "supported_reasoning_levels": ("low", "high"), "default_reasoning_level": "high"},
            "empty": {"reasoning": False, "supported_reasoning_levels": ()},
            "default-only": {"reasoning": True, "default_reasoning_level": "medium"},
            "disabled": {"reasoning": False, "supported_reasoning_levels": ()},
            "invalid": {},
        }

    AuthStore().set("anthropic", {"type": "api_key", "key": "saved-key"})

    def anthropic_reply(request):
        assert request["headers"]["x-api-key"] == "saved-key"
        assert request["headers"]["anthropic-version"]
        query = parse_qs(urlsplit(request["path"]).query)
        if "after_id" not in query:
            return {"status": 200, "body": json.dumps({
                "data": [{"id": "claude-new", "max_input_tokens": 900000}],
                "has_more": True, "last_id": "claude-new",
            }).encode()}
        assert query["after_id"] == ["claude-new"]
        return {"status": 200, "body": json.dumps({
            "data": [{"id": "claude-other", "capabilities": {"thinking": {"supported": True}}}],
            "has_more": False,
        }).encode()}

    with loopback_catalog(replies=anthropic_reply) as server:
        model = resolve_model("anthropic/old", {"anthropic": {"baseUrl": server["url"]}})
        models = catalog.fetch_model_catalog(model)
        assert [m.id for m in models] == ["claude-new", "claude-other"]
        assert models[0].metadata["context_window"] == 900000
        assert models[1].metadata["reasoning"] is True
        assert len(server["requests"]) == 2
        assert urlsplit(server["requests"][0]["path"]).path == "/v1/models"
        assert server["requests"][0]["headers"]["anthropic-version"]

        model.options["apiVersion"] = "2023-06-01"
        catalog.fetch_model_catalog(model)
        assert server["requests"][-1]["headers"]["anthropic-version"] == "2023-06-01"


def test_codex_oauth_refresh_and_directory_over_http(loopback_catalog, monkeypatch):
    class TokenHandler(FixtureHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("content-length", 0))
            self.rfile.read(length)
            body = json.dumps({
                "access_token": _codex_jwt("account"),
                "refresh_token": "rotated-refresh",
                "expires_in": 3600,
            }).encode()
            self.send_body(body, status=200, content_type="application/json", content_length=True)

    def handle(request):
        parsed = urlsplit(request["path"])
        if parsed.path == "/codex-latest":
            return {"status": 200, "body": b'{"name":"@openai/codex","version":"0.167.0"}'}
        query = parse_qs(parsed.query)
        assert query["client_version"] == ["0.167.0"]
        return {"status": 200, "body": json.dumps({"models": [
            {"slug": "fresh-codex", "visibility": "list", "context_window": 700000,
             "supported_reasoning_levels": [{"effort": "high"}], "default_reasoning_level": "high"},
            {"slug": "internal", "visibility": "hide"},
        ]}).encode()}

    with serve(TokenHandler) as token_url, loopback_catalog(replies=handle) as server:
        codex_base = server["url"] + "/backend-api/codex"
        monkeypatch.setattr(catalog_versions, "CODEX_RELEASE_URL", server["url"] + "/codex-latest")
        monkeypatch.setattr(oauth, "OPENAI_TOKEN", token_url + "/oauth/token")
        monkeypatch.setitem(AUTH_PRESETS["openai-codex"]["config"], "baseUrl", codex_base)
        AuthStore().set("openai-codex", {
            "type": "oauth", "access": "expired", "refresh": "refresh", "expires": 0,
            "accountId": "account", "connection": {"api": "openai-codex", "baseUrl": codex_base},
        })
        models = catalog.fetch_model_catalog(resolve_model("openai-codex/old", {"openai-codex": {"baseUrl": codex_base}}))
        assert [m.id for m in models] == ["fresh-codex"]
        assert models[0].metadata == {
            "context_window": 700000,
            "reasoning": True,
            "supported_reasoning_levels": ("high",),
            "default_reasoning_level": "high",
        }
        directory_req = [r for r in server["requests"] if urlsplit(r["path"]).path == "/backend-api/codex/models"][0]
        assert directory_req["headers"]["authorization"].startswith("Bearer header.")
        assert directory_req["headers"]["chatgpt-account-id"] == "account"


@pytest.mark.parametrize("status", [200, 400, 426])
def test_codex_version_retry_pin_and_error_policies(loopback_catalog, monkeypatch, status):
    def handle(request):
        parsed = urlsplit(request["path"])
        if parsed.path == "/codex-latest":
            return {"status": 200, "body": b'{"name":"@openai/codex","version":"0.200.0"}'}
        version = parse_qs(parsed.query)["client_version"][0]
        if version == "0.100.0":
            return {"status": status, "body": b'{"models":[]}'}
        assert version == "0.200.0"
        return {"status": 200, "body": b'{"models":[{"slug":"live-model","visibility":"list"}]}'}

    with loopback_catalog(replies=handle) as server:
        monkeypatch.setattr(catalog_versions, "CODEX_RELEASE_URL", server["url"] + "/codex-latest")
        model = resolve_model("openai-codex/old", {"openai-codex": {
            "baseUrl": server["url"], "apiKey": "token", "authMetadata": {"accountId": "account"},
        }})
        state = CodexCatalogVersion(model)
        state.path.parent.mkdir(parents=True)
        state.path.write_text(json.dumps({"published": "0.100.0", "checked_at": time.time()}))
        assert [m.id for m in catalog.fetch_model_catalog(model)] == ["live-model"]
        directory_calls = [r for r in server["requests"] if urlsplit(r["path"]).path == "/codex/models"]
        release_calls = [r for r in server["requests"] if urlsplit(r["path"]).path == "/codex-latest"]
        assert len(directory_calls) == 2 and len(release_calls) == 1
        assert json.loads(state.path.read_text())["verified"] == "0.200.0"

        pinned = resolve_model("openai-codex/old", {"openai-codex": {
            "baseUrl": server["url"], "apiKey": "token", "authMetadata": {"accountId": "account"},
            "clientVersion": "1.2.3",
        }})
        with loopback_catalog(body=b'{"models":[]}') as pin_server:
            pinned.base_url = pin_server["url"]
            assert catalog.fetch_model_catalog(pinned) == []
            assert parse_qs(urlsplit(pin_server["requests"][0]["path"]).query)["client_version"] == ["1.2.3"]


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_codex_does_not_retry_auth_or_service_failures(loopback_catalog, monkeypatch, status):
    def handle(request):
        if urlsplit(request["path"]).path == "/codex-latest":
            return {"status": 200, "body": b'{"name":"@openai/codex","version":"0.200.0"}'}
        return {"status": status, "body": b"{}"}

    with loopback_catalog(replies=handle) as server:
        monkeypatch.setattr(catalog_versions, "CODEX_RELEASE_URL", server["url"] + "/codex-latest")
        model = resolve_model("openai-codex/old", {"openai-codex": {
            "baseUrl": server["url"], "apiKey": "token", "authMetadata": {"accountId": "account"},
        }})
        state = CodexCatalogVersion(model)
        state.path.parent.mkdir(parents=True, exist_ok=True)
        state.path.write_text(json.dumps({"verified": "0.190.0"}))
        with pytest.raises(catalog.CatalogError, match=f"HTTP {status}"):
            catalog.fetch_model_catalog(model)
        assert len([r for r in server["requests"] if urlsplit(r["path"]).path == "/codex/models"]) == 1
        assert len([r for r in server["requests"] if urlsplit(r["path"]).path == "/codex-latest"]) == 1


def test_codex_empty_latest_and_verified_fallback(loopback_catalog, monkeypatch):
    def handle_empty(request):
        if urlsplit(request["path"]).path == "/codex-latest":
            return {"status": 200, "body": b'{"name":"@openai/codex","version":"0.167.0"}'}
        return {"status": 200, "body": b'{"models":[]}'}

    with loopback_catalog(replies=handle_empty) as server:
        monkeypatch.setattr(catalog_versions, "CODEX_RELEASE_URL", server["url"] + "/codex-latest")
        model = resolve_model("openai-codex/old", {"openai-codex": {
            "baseUrl": server["url"], "apiKey": "token", "authMetadata": {"accountId": "account"},
        }})
        with pytest.raises(catalog.CatalogError, match="Automatic version refresh found no alternative"):
            catalog.fetch_model_catalog(model)
        assert "verified" not in CodexCatalogVersion(model).cache

    def handle_fallback(request):
        parsed = urlsplit(request["path"])
        if parsed.path == "/codex-latest":
            return {"status": 200, "body": b'{"name":"@openai/codex","version":"0.300.0"}'}
        if parse_qs(parsed.query)["client_version"] == ["0.300.0"]:
            return {"status": 400, "body": b"{}"}
        return {"status": 200, "body": b'{"models":[{"slug":"working-model"}]}'}

    with loopback_catalog(replies=handle_fallback) as server:
        monkeypatch.setattr(catalog_versions, "CODEX_RELEASE_URL", server["url"] + "/codex-latest")
        model = resolve_model("openai-codex/old", {"openai-codex": {
            "baseUrl": server["url"], "apiKey": "token", "authMetadata": {"accountId": "account"},
        }})
        state = CodexCatalogVersion(model)
        state.path.parent.mkdir(parents=True, exist_ok=True)
        state.path.write_text(json.dumps({"verified": "0.200.0"}))
        assert catalog.fetch_model_catalog(model)[0].id == "working-model"
        assert json.loads(state.path.read_text())["verified"] == "0.200.0"


@pytest.mark.parametrize("status", [301, 401, 403, 404, 429, 500])
def test_catalog_errors_never_echo_body_or_follow_redirects(loopback_catalog, status):
    def handle(request):
        if urlsplit(request["path"]).path == "/redirected":
            return {"status": 200, "body": b'{"data":[{"id":"wrong"}]}'}
        return {
            "status": status,
            "response_headers": {"Location": "/redirected"},
            "body": b'{"error":"secret-token"}',
        }

    with loopback_catalog(replies=handle) as server:
        model = resolve_model("openai/chat", {"openai": {"baseUrl": server["url"]}})
        with pytest.raises(catalog.CatalogError, match=f"HTTP {status}") as exc:
            catalog.fetch_model_catalog(model)
        assert "secret-token" not in str(exc.value)
        assert [urlsplit(r["path"]).path for r in server["requests"]] == ["/models"]


@pytest.mark.parametrize("body", [{}, {"data": None}, {"data": ["bad"]}, {"data": [], "has_more": True}])
def test_bad_directory_does_not_invent_fallback(loopback_catalog, body):
    with loopback_catalog(body=json.dumps(body).encode()) as server:
        with pytest.raises(catalog.CatalogError):
            catalog.fetch_model_catalog(resolve_model("openai/chat", {"openai": {"baseUrl": server["url"]}}))


def test_custom_headers_empty_dir_and_endpoint_mismatch(loopback_catalog, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    with loopback_catalog(body=b'{"data":[{"id":"local-live"}]}') as server:
        model = resolve_model("local/old", {"local": {
            "api": "openai", "baseUrl": server["url"] + "/v1", "headers": {"x-route": "test"},
        }})
        assert catalog.fetch_model_catalog(model)[0].id == "local-live"
        assert server["requests"][0]["path"] == "/v1/models"
        assert server["requests"][0]["headers"]["x-route"] == "test"
        assert "authorization" not in server["requests"][0]["headers"]

    with loopback_catalog(body=b'{"data":[]}') as server:
        assert catalog.fetch_model_catalog(resolve_model("openai/chat", {"openai": {"baseUrl": server["url"]}})) == []

    AuthStore().set("custom", {
        "type": "api_key", "key": "secret",
        "connection": {"api": "openai", "baseUrl": "https://original.example/v1"},
    })
    with loopback_catalog(body=b'{"data":[]}') as server:
        changed = resolve_model("custom/chat", {"custom": {"api": "openai", "baseUrl": server["url"]}})
        with pytest.raises(catalog.CatalogError):
            catalog.fetch_model_catalog(changed)
        assert not server["requests"]


def test_catalog_cancel_and_deadline_on_stalled_server(loopback_catalog, monkeypatch):
    with loopback_catalog(stall=True, stall_at="body") as server:
        model = resolve_model("openai/chat", {"openai": {"baseUrl": server["url"]}})
        signal = threading.Event()
        timer = threading.Thread(target=lambda: (server["started"].wait(2), signal.set()), daemon=True)
        timer.start()
        start = time.monotonic()
        with pytest.raises(catalog.CatalogCancelled):
            catalog.fetch_model_catalog(model, signal)
        assert time.monotonic() - start < 1.0

    with loopback_catalog(stall=True, stall_at="body") as server:
        model = resolve_model("openai/chat", {"openai": {"baseUrl": server["url"]}})
        monkeypatch.setattr(catalog, "CATALOG_TIMEOUT", 0.1)
        with pytest.raises(catalog.CatalogError, match="timed out"):
            catalog.fetch_model_catalog(model)
