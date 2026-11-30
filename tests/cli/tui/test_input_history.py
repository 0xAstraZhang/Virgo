"""Navigate input history through the full app's keyboard and completion handling."""


import pytest


@pytest.mark.parametrize("previous,next_", [("up", "down"), ("ctrl+p", "ctrl+n")])
async def test_history_boundaries_and_editing_recalled_command(make_app, previous, next_):
    app = make_app()
    app.history.add("/login")
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press(previous, previous)
        assert app.editor.text == "/login"
        assert not app.query_one("#completions").display
        await pilot.press(next_, next_)
        assert app.editor.text == ""
        await pilot.press(previous, "backspace")
        assert app.editor.text == "/logi"
        assert app.query_one("#completions").display
        await pilot.press("tab")
        assert app.editor.text == "/login "
