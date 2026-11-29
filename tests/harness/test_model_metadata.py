"""Startup metadata, cache invalidation and offline choices through real HTTP."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from virgo.harness.preferences import model_choices

from tests.support.harness import PickerUI, wait_until
from tests.support.model_catalog import catalog_session, model_catalog


@pytest.mark.parametrize("mode", ["live", "override", "missing", "unavailable", "corrupt", "endpoint", "invalid", "empty"])
def test_startup_catalog_cache_and_restart(tmp_path, monkeypatch, mode):
    with model_catalog(monkeypatch) as catalog:
        if mode == "unavailable":
            catalog["status"] = 503
        if mode == "missing":
            catalog["models"][0] = {"id": "grok-4.7", "created": 300}
        if mode == "override":
            catalog["providers"]["local"]["models"] = {"grok-4.7": {"contextWindow": 250000}}
        expected = 250000 if mode == "override" else 500000 if mode in {"missing", "unavailable"} else 600000
        ui = PickerUI()
        session = catalog_session(tmp_path, catalog, ui)
        try:
            assert not session.models.refresh_done.is_set(), "Startup must not wait for a slow directory."
            assert session.model.context_window == (250000 if mode == "override" else 500000)
            wait_until(lambda: len(catalog["requests"]) == 2)
            catalog["gate"].set()
            assert session.models.refresh_done.wait(3)
            assert session.model.context_window == expected
            assert sorted(catalog["requests"]) == ["/other/models", "/v1/models"]
            session.prompt("/model")
            session.prompt("/model")
            if mode != "unavailable":
                assert len(ui.requests) == 2
                assert "local/grok-4.7" in {model.spec for model in ui.requests[-1].models}
            else:
                assert not ui.requests
            assert len(catalog["requests"]) == 2, "/model must never fetch."
        finally:
            catalog["gate"].set()
            session.shutdown()

        cached = list((session.paths.user / "model-metadata").glob("*.json"))
        assert len(cached) == (0 if mode == "unavailable" else 2)
        if mode == "corrupt":
            for path in cached:
                path.write_text("{broken")
        if mode == "invalid":
            for path in cached:
                data = json.loads(path.read_text())
                data["models"]["grok-4.7"]["context_window"] = "bad"
                path.write_text(json.dumps(data))
        if mode == "endpoint":
            catalog["providers"]["local"]["baseUrl"] += "/different"
        catalog["status"] = 200 if mode == "empty" else 503
        if mode == "empty":
            catalog["models"] = []
        catalog["gate"].clear()
        restarted = catalog_session(tmp_path, catalog, PickerUI())
        try:
            value = 500000 if mode in {"corrupt", "invalid", "endpoint"} else expected
            assert restarted.model.context_window == value
            catalog["gate"].set()
            assert restarted.models.refresh_done.wait(3)
            if mode == "empty":
                assert not model_choices(restarted)
                assert restarted.model.context_window == 500000
            else:
                assert restarted.model.context_window == value
                if mode not in {"corrupt", "endpoint", "unavailable"}:
                    offered = [m for m in model_choices(restarted) if m.spec.startswith("local/")]
                    assert [m.label for m in offered] == ["grok-4.7", "old"]
                    assert offered[0].released_at == 300
            restarted.prompt("/model")
            assert len(catalog["requests"]) == 4
            if mode == "endpoint":
                assert catalog["requests"].count("/v1/different/models") == 1
        finally:
            catalog["gate"].set()
            restarted.shutdown()


def test_status_shows_available_capacity_while_directory_is_pending(tmp_path, monkeypatch):
    with model_catalog(monkeypatch) as catalog:
        ui = PickerUI()
        session = catalog_session(tmp_path, catalog, ui)
        try:
            wait_until(lambda: "/v1/models" in catalog["requests"])
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    pool.submit(session.prompt, "/status").result(timeout=2)
                    assert "500,000" in ui.lines[-1]
                finally:
                    catalog["gate"].set()
            assert session.models.refresh_done.wait(3)
            session.prompt("/status")
            assert "600,000" in ui.lines[-1]
        finally:
            catalog["gate"].set()
            session.shutdown()


def test_abort_while_waiting_for_directory_sends_no_prompt(tmp_path, monkeypatch):
    with model_catalog(monkeypatch) as catalog:
        session = catalog_session(tmp_path, catalog, PickerUI())
        admitted = threading.Event()
        waiting = threading.Event()
        wait_for_catalog = session.models.wait_for_catalog

        def wait(model):
            waiting.set()
            return wait_for_catalog(model)

        monkeypatch.setattr(session.models, "wait_for_catalog", wait)
        monkeypatch.setattr(session.main.agent, "prompt", lambda prompts: admitted.set())
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                run = pool.submit(session.prompt, "cancel me")
                try:
                    assert waiting.wait(2)
                    session.abort()
                    run.result(timeout=2)
                    assert not admitted.is_set()
                finally:
                    catalog["gate"].set()
            session.prompt("next prompt")
            assert admitted.is_set()
        finally:
            session.shutdown()
