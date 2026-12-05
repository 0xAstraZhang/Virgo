"""The inline preference panels preview choices and only commit on confirmation."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from textual.widgets import OptionList, Static

from virgo.ai.catalog import CatalogCancelled, CatalogModel
from virgo.ai.providers import faux
from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.bridge import FullscreenUI
from virgo.cli.tui.preferences import PreferencePicker
from virgo.harness import preferences
from virgo.harness.preferences import PreferenceChoice

from tests.support.model_catalog import catalog_session, model_catalog
from tests.support.terminal import PtyClient, plain
from tests.support.tui import wait_for


async def open_preference(pilot, command):
    app = pilot.app
    app.controller.submit(command)
    panel = app.query_one(PreferencePicker)
    await wait_for(pilot, lambda: panel.display and app.active_input is not None)
    return panel


async def test_picker_escape_does_not_cancel_background_startup_refresh(ui, make_session, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    entered = threading.Event()
    read_empty = threading.Event()
    choices = preferences.model_choices

    def observe_snapshot(session):
        models = choices(session)
        if not models:
            read_empty.set()
        return models

    def stalled(_model, signal):
        entered.set()
        assert signal.wait(5)
        raise CatalogCancelled("Model discovery cancelled.")

    monkeypatch.setattr("virgo.harness.preferences.fetch_model_catalog", stalled)
    monkeypatch.setattr(preferences, "model_choices", observe_snapshot)

    session = make_session(ui=ui)
    session.set_model("deepseek-chat")
    session.small_model = session.model
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        app.controller.submit("/model")
        await wait_for(pilot, lambda: entered.is_set() and read_empty.is_set())
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.controller.busy, timeout=1)
        assert not app.query_one(PreferencePicker).display
        assert app.editor.display and app.active_input is None
        assert not app.session.models.refresh_done.is_set()
        app.session.shutdown()


async def test_effort_panel_previews_cancels_then_saves_default(run_app):
    async with run_app() as (app, pilot):
        session = app.session
        panel = await open_preference(pilot, "/effort")
        assert not app.editor.display
        assert len(app.screen_stack) == 1
        assert panel.request.kind == "effort"
        assert "Faster" in str(panel.query_one("#preference-effort", Static).content)
        await pilot.press("right", "right")
        assert panel.effort == "max"
        assert session.effort is None
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.controller.busy)
        assert session.effort is None
        assert not (session.paths.private / "settings.json").exists()
        assert await open_preference(pilot, "/effort") is panel
        await pilot.press("left", "left", "enter")
        await wait_for(pilot, lambda: not app.controller.busy)
        assert session.effort == "low"
        assert json.loads((session.paths.private / "settings.json").read_text())["effort"] == "low"
        assert not panel.display and app.focused is app.editor
        assert not session.main.messages and not faux.CALLS["test"]


async def test_model_panel_switches_custom_model_and_effort_for_session_only(ui, make_session):
    session = make_session(
        ui=ui,
        settings={
            "providers": {"local": {"api": "faux", "models": {"custom": {"contextWindow": 64000}}}}
        },
    )
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        panel = await open_preference(pilot, "/model")
        models = panel.query_one("#preference-models", OptionList)
        assert panel.providers[models.highlighted] == "Faux"
        custom = panel.providers.index("local")
        for _ in range(custom):
            await pilot.press("down")
        await pilot.press("enter")
        assert panel.provider == "local" and panel.visible_models[0].spec == "local/custom"
        await pilot.press("right")
        assert session.model.spec == "faux/test" and session.effort is None
        await pilot.press("s")
        await wait_for(pilot, lambda: not app.controller.busy)
        assert session.model.spec == session.main.model.spec == "local/custom"
        assert session.effort == "xhigh"
        assert not (session.paths.private / "settings.json").exists()
        assert not faux.CALLS["test"]
        assert app.editor.display and not panel.display
        await wait_for(pilot, lambda: str(app.query_one("#status", Static).content).endswith("  custom"))


async def test_provider_group_combines_api_and_account_models_and_back_keeps_selection(ui, make_session, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        "virgo.harness.preferences.fetch_model_catalog",
        lambda model, signal=None: [CatalogModel("configured-chat" if model.provider == "openai" else "gpt-6.1-terra")],
    )

    session = make_session(ui=ui, settings={"providers": {"openai": {"models": {"configured-chat": {}}}}})
    session.auth.set("openai-codex", {
        "type": "oauth", "access": "test-access", "expires": time.time() + 3600,
        "accountId": "test-account",
    })
    session.shutdown()
    session = make_session(ui=ui, settings={"providers": {"openai": {"models": {"configured-chat": {}}}}})
    assert await asyncio.to_thread(session.models.refresh_done.wait, 3)
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        panel = await open_preference(pilot, "/model")
        assert panel.providers.count("OpenAI") == 1
        options = panel.query_one("#preference-models", OptionList)
        options.highlighted = panel.providers.index("OpenAI")
        await pilot.press("enter")
        assert panel.provider == "OpenAI"
        assert {model.spec for model in panel.visible_models} == {
            "openai/configured-chat", "openai-codex/gpt-6.1-terra",
        }
        await pilot.press("backspace")
        assert panel.provider is None and panel.providers[options.highlighted] == "OpenAI"
        assert session.model.spec == "faux/test" and not (session.paths.private / "settings.json").exists()
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.controller.busy)


async def test_model_panel_saves_default_and_cancel_keeps_it(run_app):
    async with run_app(settings={"providers": {"faux": {"models": {"test": {}, "other": {}}}}}) as (app, pilot):
        session = app.session
        panel = await open_preference(pilot, "/model")
        assert panel.provider is None
        models = panel.query_one("#preference-models", OptionList)
        await wait_for(pilot, lambda: models.size.height == 1)
        assert models.option_count == 1
        await pilot.press("enter")
        for width, height in ((80, 24), (40, 16), (100, 30)):
            await pilot.resize_terminal(width, height)
            await pilot.pause()
            assert models.size.height == models.option_count == 2
            assert app.transcript.region.height > 0
        await pilot.click(models, offset=(4, 1))
        assert models.highlighted == 1
        assert panel.display and session.model.spec == "faux/test"
        assert not (session.paths.private / "settings.json").exists()
        await pilot.press("right")
        selected = panel.visible_models[panel.query_one(OptionList).highlighted].spec
        await pilot.press("enter")
        await wait_for(pilot, lambda: not app.controller.busy)
        saved = json.loads((session.paths.private / "settings.json").read_text())
        assert saved["model"] == selected and saved["effort"] == "xhigh"
        assert await open_preference(pilot, "/model") is panel
        await pilot.press("enter", "down", "left", "backspace")
        assert panel.provider is None
        assert panel.border_title == "Select provider"
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.controller.busy)
        assert session.model.spec == selected and session.effort == "xhigh"
        assert json.loads((session.paths.private / "settings.json").read_text()) == saved


async def test_picker_waits_for_active_run_and_stays_usable_when_resized(ui, make_session):
    entered, release = threading.Event(), threading.Event()

    def response(_):
        entered.set()
        assert release.wait(4)
        return faux.reply("done")

    session = make_session(response, ui=ui)
    app = VirgoApp(session, ui, initial="work")
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for(pilot, entered.is_set)
            app.controller.submit("/model")
            panel = app.query_one(PreferencePicker)
            assert not panel.display
            assert app.controller.pending == ["after this run: /model"]
            release.set()
            await wait_for(pilot, lambda: panel.display)
            for width, height in ((40, 16), (80, 24), (120, 40)):
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                assert panel.region.bottom + 1 == app.query_one("#status").region.y
                assert panel.region.height > 0 and panel.region.x == 0 and panel.region.right == width
                assert app.query_one("#status").region.bottom <= height
                await pilot.press("down", "right")
            await pilot.press("escape")
            await wait_for(pilot, lambda: not app.controller.busy)
            assert session.model.spec == "faux/test" and session.effort is None
            assert len(faux.CALLS["test"]) == 1
    finally:
        release.set()


async def test_closing_with_picker_open_releases_worker(ui, make_session):
    app = VirgoApp(make_session(ui=ui), ui)
    async with app.run_test(size=(80, 24)) as pilot:
        app.controller.submit("/effort")
        await wait_for(pilot, lambda: app.query_one(PreferencePicker).display)
        await pilot.press("ctrl+d")
        await wait_for(pilot, lambda: app.controller.closed)
        assert not ui.has_pending_requests


async def test_picker_keeps_status_visible_with_scrolled_history_and_queued_commands(run_app):
    async with run_app(settings={"providers": {"faux": {"models": {"test": {}, "other": {}}}}}) as (app, pilot):
        await pilot.pause()
        await app.transcript.add_notice("\n".join(f"old line {i}" for i in range(80)))
        await pilot.pause()
        app.transcript.action_scroll_home()
        await wait_for(pilot, lambda: app.query_one("#jump").display)
        panel = await open_preference(pilot, "/model")
        await pilot.press("enter", "down")
        models = panel.query_one("#preference-models", OptionList)
        selected = models.highlighted
        selected_name = panel.visible_models[selected].label
        for _ in range(3):
            app.controller.submit("/effort")
        for width, height in ((80, 24), (40, 16), (80, 24)):
            await pilot.resize_terminal(width, height)
            await pilot.pause()
            assert not app.query_one("#jump").display
            assert not app.editor.display and not app.query_one("#metrics").display
            assert not app.query_one("#hints").display and app.query_one("#status").display
            assert len(str(app.query_one("#pending", Static).content).splitlines()) == 3
            assert panel.region.bottom <= app.query_one("#status").region.y
            assert app.query_one("#status").region.bottom <= height
            assert panel.query_one("#preference-help").region.bottom <= panel.region.bottom
            assert models.highlighted == selected
            if width < 64:
                assert 1 <= models.size.height <= 3
                rows = [models.render_line(y).text for y in range(models.size.height)]
                assert any(selected_name in row for row in rows)
                assert all("context" not in row for row in rows)
        app.controller.request_close()
        await wait_for(pilot, lambda: app.controller.closed)


async def test_repeated_confirmation_and_stale_answer_cannot_commit_next_picker(run_app):
    async with run_app() as (app, pilot):
        session = app.session
        panel = await open_preference(pilot, "/effort")
        request = panel.request
        panel.action_effort(1)
        panel.action_choose(False)
        panel.action_choose(True)
        await wait_for(pilot, lambda: not app.controller.busy)
        assert session.effort == "xhigh"
        assert not (session.paths.private / "settings.json").exists()
        assert await open_preference(pilot, "/effort") is panel
        assert panel.request is not request
        panel.post_message(
            PreferencePicker.Answered(request, PreferenceChoice(request.model, "max", True))
        )
        await pilot.pause()
        assert panel.display and session.effort == "xhigh"
        assert not (session.paths.private / "settings.json").exists()
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.controller.busy)


@pytest.mark.pty
def test_pty_fast_arrow_and_confirm_selects_new_model_and_effort(project, tmp_path):
    home = tmp_path / "picker-home"
    home.mkdir()
    (home / "private").mkdir(parents=True, exist_ok=True)
    (home / "private" / "settings.json").write_text(json.dumps({"providers": {"faux": {"models": {"demo": {}, "other": {}}}}}))
    with PtyClient(project, home) as terminal:
        terminal.wait_for(lambda data: "demo" in plain(data))
        terminal.send_and_expect(b"/model\r", "Select provider")
        # Enter the provider, navigate and confirm in one terminal read.
        terminal.send(b"\r\x1b[B\x1b[C\r")
        terminal.wait_for(lambda _: json.loads((home / "private" / "settings.json").read_text()).get("model") == "faux/other")
        saved = json.loads((home / "private" / "settings.json").read_text())
        assert saved["model"] == "faux/other"
        assert saved["effort"] == "xhigh"
        terminal.exit_cleanly()


@pytest.mark.parametrize("kind", ["effort", "model"])
async def test_deepseek_picker_uses_high_and_only_catalog_levels(ui, make_session, monkeypatch, kind):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(preferences, "fetch_model_catalog", lambda *_: [
        CatalogModel("deepseek-flash"), CatalogModel("another", {"supported_reasoning_levels": ["low"]}),
    ])

    session = make_session(ui=ui)
    session.set_model("deepseek/deepseek-flash")
    app = VirgoApp(session, ui)
    async with app.run_test(size=(40, 16)) as pilot:
        panel = await open_preference(pilot, f"/{kind}")
        if kind == "model":
            await pilot.press("enter")
        else:
            slider = panel.query_one("#preference-effort", Static)
            assert str(slider.content).splitlines()[-1].split() == ["low", "high", "max"]
        assert panel.effort == "high"
        with pytest.raises(ValueError):
            ui.resolve_input(app.active_input, PreferenceChoice(session.model.spec, "medium", True))
        await pilot.press("left")
        assert panel.effort == "low"
        await pilot.press("right", "right")
        assert panel.effort == "max"
        if kind == "model":
            await pilot.press("down", "right")
            assert panel.effort == "low"
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.controller.busy)
        assert session.effort == "high"
        assert not (session.paths.private / "settings.json").exists()


@pytest.mark.parametrize("adjust", [False, True], ids=["keep-model-default", "set-explicit-level"])
async def test_confirming_model_preserves_automatic_effort_until_adjusted(ui, make_session, monkeypatch, adjust):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(preferences, "fetch_model_catalog", lambda *_: [
        CatalogModel("deepseek-flash", {"default_reasoning_level": "low"}),
    ])

    session = make_session(ui=ui)
    session.set_model("deepseek/deepseek-reasoner")
    assert session.effort == "high"
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        panel = await open_preference(pilot, "/model")
        await pilot.press("enter")
        assert panel.effort == "low"
        if adjust:
            await pilot.press("right", "left")
        await pilot.press("enter")
        await wait_for(pilot, lambda: not app.controller.busy)
        saved = json.loads((session.paths.private / "settings.json").read_text())
        assert saved["model"] == "deepseek/deepseek-flash"
        session.remember_model_metadata(session.model, [CatalogModel("deepseek-flash", {"default_reasoning_level": "max"})])
        if adjust:
            assert saved["effort"] == session.effort == "low"
        else:
            assert "effort" not in saved
            assert session.effort == "max"


@pytest.mark.parametrize("available", [True, False], ids=["live", "unavailable"])
async def test_startup_refresh_reaches_picker(tmp_path, monkeypatch, available):
    with model_catalog(monkeypatch) as catalog:
        if not available:
            catalog["status"] = 503

        ui = FullscreenUI()
        with catalog_session(tmp_path, catalog, ui) as session:
            app = VirgoApp(session, ui)
            async with app.run_test(size=(80, 24)) as pilot:
                assert not session.models.refresh_done.is_set(), "Startup must not wait for a slow directory."
                assert session.model.context_window == 500000
                app.controller.submit("/model")
                await wait_for(pilot, lambda: len(catalog["requests"]) == 2)
                panel = app.query_one(PreferencePicker)
                assert app.controller.busy and not panel.display
                catalog["gate"].set()
                await wait_for(pilot, session.models.refresh_done.is_set)
                if available:
                    await wait_for(pilot, lambda: panel.display)
                    assert "local/grok-4.7" in {model.spec for model in panel.request.models}
                    await pilot.press("escape")
                await wait_for(pilot, lambda: not app.controller.busy)
                assert not panel.display and app.editor.display
                assert session.model.context_window == (600000 if available else 500000)
                for _ in range(2):
                    app.controller.submit("/model")
                    await wait_for(pilot, lambda: not app.controller.busy or panel.display)
                    await pilot.press("escape")
                    await wait_for(pilot, lambda: not app.controller.busy)
                assert len(catalog["requests"]) == 2, "/model must never fetch."

        if not available:
            return
        catalog["status"] = 503
        catalog["gate"].clear()
        restarted_ui = FullscreenUI()
        with catalog_session(tmp_path, catalog, restarted_ui) as restarted:
            reopened = VirgoApp(restarted, restarted_ui)
            async with reopened.run_test(size=(80, 24)) as pilot:
                assert not restarted.models.refresh_done.is_set()
                assert "/600.0k" in str(reopened.query_one("#metrics", Static).content)
                reopened.controller.submit("/model")
                panel = reopened.query_one(PreferencePicker)
                await wait_for(pilot, lambda: panel.display)
                assert "local/grok-4.7" in {model.spec for model in panel.request.models}
                assert not catalog["gate"].is_set(), "Cached choices must not wait for the network."
                await pilot.press("escape")
                await wait_for(pilot, lambda: not reopened.controller.busy)
                catalog["gate"].set()
                await wait_for(pilot, restarted.models.refresh_done.is_set)
                assert restarted.model.context_window == 600000
                assert len(catalog["requests"]) == 4
