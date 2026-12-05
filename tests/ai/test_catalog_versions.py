"""Automatic version sources, offline recovery, and credential-free release checks."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time

import pytest

from virgo.ai import catalog_versions as versions
from virgo.ai.models import resolve_model

from tests.support.http import bypass_proxies, fake_api


def resolver():
    return versions.CodexCatalogVersion(resolve_model("openai-codex/test"))


@pytest.fixture(autouse=True)
def codex_env(tmp_path, monkeypatch):
    bypass_proxies(monkeypatch)
    pkg_dir = tmp_path / "codex-pkg"
    bin_dir = pkg_dir / "bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.setenv("PATH", str(bin_dir))

    def install(version=None, *, name="@openai/codex", layout="npm", script=None, raw_manifest=None):
        exe = bin_dir / ("codex.cmd" if os.name == "nt" else "codex")
        exe.write_text(script or ("@echo off\n" if os.name == "nt" else "#!/bin/sh\n"), encoding="utf-8")
        exe.chmod(0o755)
        manifest = (
            pkg_dir / "package.json"
            if layout == "npm"
            else bin_dir / "node_modules" / "@openai" / "codex" / "package.json"
        )
        if version is None and raw_manifest is None:
            if manifest.exists():
                manifest.unlink()
            return exe, manifest
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            raw_manifest if raw_manifest is not None else json.dumps({"name": name, "version": version}),
            encoding="utf-8",
        )
        return exe, manifest

    return install


def _closed_loopback_url() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}/@openai/codex/latest"


def test_path_discovery_never_executes_and_validates_manifests(codex_env, project, monkeypatch):
    marker = project / "executed"
    probe = project / "probe.py"
    probe.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8")
    command = [sys.executable, str(probe)]
    script = ("@" + subprocess.list2cmdline(command) if os.name == "nt" else "#!/bin/sh\n" + shlex.join(command)) + "\n"
    codex_env(None, script=script)
    assert versions.installed_codex_version() is None

    for version, name, layout, expected in (
        ("0.220.0", "@openai/codex", "npm", "0.220.0"),
        ("1.2.3", "@openai/codex", "shim", "1.2.3"),
        ("0.220.0-alpha.1", "@openai/codex", "npm", None),
        ("1.2.3", "another-package", "npm", None),
    ):
        _, manifest = codex_env(version, name=name, layout=layout, script=script)
        assert versions.installed_codex_version() == expected
        manifest.unlink()

    codex_env(raw_manifest=" " * (64 * 1024) + '{"name":"@openai/codex","version":"1.2.3"}', script=script)
    assert versions.installed_codex_version() is None
    codex_env(raw_manifest="broken json", script=script)
    assert versions.installed_codex_version() is None
    codex_env(raw_manifest="[" * 10000 + "0" + "]" * 10000, script=script)
    assert versions.installed_codex_version() is None

    with fake_api(body=json.dumps({"name": "@openai/codex", "version": "0.230.0"}).encode(),
                  content_type="application/json") as server:
        monkeypatch.setattr(versions, "CODEX_RELEASE_URL", server["url"] + "/@openai/codex/latest")
        codex_env("0.220.0", script=script)
        assert resolver().choose() == "0.230.0"
    assert not marker.exists()


def test_official_stable_release_cached_without_credentials_or_redirects(codex_env, monkeypatch):
    def serve(request):
        if request["path"] == "/redirected":
            return {"status": 200, "body": b'{"name":"@openai/codex","version":"9.9.9"}', "content_type": "application/json"}
        if request["path"] == "/redirect":
            return {"status": 302, "response_headers": {"Location": "/redirected"}, "body": b""}
        return {"status": 200, "body": b'{"name":"@openai/codex","version":"0.200.0"}', "content_type": "application/json"}

    with fake_api(replies=serve) as server:
        monkeypatch.setattr(versions, "CODEX_RELEASE_URL", server["url"] + "/@openai/codex/latest")
        model = resolve_model("openai-codex/test", {"openai-codex": {"apiKey": "secret", "headers": {"x-secret": "secret"}}})
        state = versions.CodexCatalogVersion(model)
        assert state.choose() == "0.200.0"
        assert len(server["requests"]) == 1
        headers = server["requests"][0]["headers"]
        assert "authorization" not in headers and "chatgpt-account-id" not in headers and "x-secret" not in headers
        assert "verified" not in json.loads(state.path.read_text())
        assert resolver().choose() == "0.200.0" and len(server["requests"]) == 1
        state.remember("0.200.0")
        cached = state.path.read_text()
        assert json.loads(cached)["verified"] == "0.200.0" and "secret" not in cached

        monkeypatch.setattr(versions, "CODEX_RELEASE_URL", server["url"] + "/redirect")
        assert resolver().choose(force=True) == "0.200.0"
        assert all(req["path"] != "/redirected" for req in server["requests"])


def test_version_resolution_cache_ttl_pin_and_offline_recovery(codex_env, monkeypatch):
    published = ["0.210.0"]
    with fake_api(replies=lambda _: {
        "status": 200,
        "body": json.dumps({"name": "@openai/codex", "version": published[0]}).encode(),
        "content_type": "application/json",
    }) as server:
        monkeypatch.setattr(versions, "CODEX_RELEASE_URL", server["url"] + "/latest")
        codex_env("0.200.0")
        assert resolver().choose() == "0.210.0" and len(server["requests"]) == 1
        codex_env("0.220.0")
        assert resolver().choose() == "0.220.0" and len(server["requests"]) == 1
        published[0] = "0.230.0"
        assert resolver().choose(force=True) == "0.230.0" and len(server["requests"]) == 2
        state = resolver()
        state.cache["checked_at"] = time.time() - versions.VERSION_TTL - 1
        published[0] = "0.240.0"
        assert state.choose() == "0.240.0" and len(server["requests"]) == 3

        pinned = resolve_model("openai-codex/test", {"openai-codex": {"clientVersion": "1.2.3"}})
        pinned_state = versions.CodexCatalogVersion(pinned)
        pinned_state.path.unlink()
        assert pinned_state.choose(force=True) == "1.2.3"
        pinned_state.remember("1.2.3")
        assert not pinned_state.path.exists()
        assert len(server["requests"]) == 3
        pinned.options["clientVersion"] = "latest; shell command"
        with pytest.raises(versions.VersionError, match="must be a stable version"):
            versions.CodexCatalogVersion(pinned).choose()

    monkeypatch.setattr(versions, "CODEX_RELEASE_URL", _closed_loopback_url())
    codex_env(None)
    with pytest.raises(versions.VersionError, match="No Codex catalog version"):
        resolver().choose()
    codex_env("0.210.0")
    offline_state = resolver()
    assert offline_state.choose() == "0.210.0"
    offline_state.remember("0.220.0")
    codex_env(None)
    assert resolver().choose() == "0.220.0"


@pytest.mark.parametrize("metadata", [
    {"name": "@openai/codex", "version": "0.220.0-beta.1"},
    {"name": "another-package", "version": "9.0.0"},
    {"version": "1.2.3"},
    [],
])
def test_invalid_release_metadata_cannot_replace_verified_version(codex_env, monkeypatch, metadata):
    with fake_api(body=json.dumps(metadata).encode(), content_type="application/json") as server:
        monkeypatch.setattr(versions, "CODEX_RELEASE_URL", server["url"] + "/latest")
        state = resolver()
        state.remember("0.210.0")
        assert state.choose(force=True) == "0.210.0"
        assert "published" not in state.cache


def test_bad_cache_read_only_and_cancel_behaviour(codex_env, monkeypatch):
    with fake_api(body=b'{"name":"@openai/codex","version":"0.230.0"}', content_type="application/json") as server:
        monkeypatch.setattr(versions, "CODEX_RELEASE_URL", server["url"] + "/latest")
        codex_env("0.220.0")
        state = resolver()
        state.path.parent.mkdir(parents=True, exist_ok=True)
        state.path.write_text("broken json")

        def readonly(*_):
            raise OSError("read only")

        monkeypatch.setattr(versions.os, "replace", readonly)
        assert resolver().choose() == "0.230.0"
        assert len(server["requests"]) == 1

        signal = threading.Event()
        signal.set()
        cancelled_state = versions.CodexCatalogVersion(resolve_model("openai-codex/test"), signal)
        cancelled_state.path.unlink()
        with pytest.raises(versions.VersionCancelled):
            cancelled_state.choose()
        assert not cancelled_state.path.exists()
        assert len(server["requests"]) == 1
