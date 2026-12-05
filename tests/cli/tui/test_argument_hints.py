"""Argument hints exercised through the assembled application."""
import json

import pytest
from rich.color import Color

from virgo.cli.tui.app import VirgoApp

from tests.support.tui import wait_for


def rendered(app):
    return app.editor.render_line(0).text


async def test_hint_keyboard_lifecycle(run_app):
    async with run_app() as (app, pilot):
        await pilot.press(*'/model', 'tab')
        assert app.editor.text == '/model '
        assert '[provider/id]' in rendered(app)
        await pilot.press('right', 'shift+right')
        assert app.editor.text == '/model '
        await pilot.press('x')
        assert '[provider/id]' not in rendered(app)
        await pilot.press('backspace')
        assert '[provider/id]' in rendered(app)
        await pilot.press('left')
        assert '[provider/id]' not in rendered(app)
        await pilot.press('end')
        assert '[provider/id]' in rendered(app)
        await pilot.press('shift+home')
        assert '[provider/id]' not in rendered(app)
        assert app.editor.selected_text == '/model '
        await pilot.press('end', 'ctrl+j')
        assert '[provider/id]' not in rendered(app)


async def test_hint_resolution_and_clipping(ui, make_session):
    session = make_session(ui=ui)
    session.templates['inspect'] = ('inspect', '$ARGUMENTS')
    session.templates['help'] = ('collision', '$ARGUMENTS')
    app = VirgoApp(session, ui)
    async with app.run_test(size=(80, 24)) as pilot:
        for command, hint in [('model', '[provider/id]'), ('inspect', '[arguments]'),
                              ('help', ''), ('unknown', '')]:
            app.editor.load_text('/' + command)
            app.editor.move_cursor(app.editor.document.end)
            await pilot.pause()
            assert ('[' in rendered(app)) == bool(hint)
            if hint:
                assert hint in rendered(app)
        app.editor.load_text('/model   ')
        app.editor.move_cursor(app.editor.document.end)
        await pilot.pause()
        assert '[provider/id]' in rendered(app)
        wide_width = app.editor.content_size.width
        height = app.editor.size.height
        await pilot.resize_terminal(16, 24)
        await wait_for(pilot, lambda: 0 < app.editor.content_size.width <= 16)
        assert app.editor.render_line(0).cell_length <= app.editor.content_size.width
        assert app.editor.size.height == height
        await pilot.resize_terminal(80, 24)
        await wait_for(pilot, lambda: app.editor.content_size.width == wide_width)
        assert '[provider/id]' in rendered(app)


async def test_feature_hints(run_app):
    async with run_app() as (app, pilot):
        for name in ('login', 'logout', 'shell', 'effort', 'compact', 'sessions',
                     'search', 'permissions'):
            app.editor.load_text('/' + name)
            app.editor.move_cursor(app.editor.document.end)
            await pilot.pause()
            assert '[' in rendered(app), name


async def test_real_extensions_copy_submit_history_and_focus(ui, make_session, project, monkeypatch):
    extensions = project / '.virgo' / 'extensions'
    extensions.mkdir(parents=True)
    (extensions / 'hints.py').write_text('''
def setup(api):
    def capture(session, args):
        session.services['captured'] = args
    api.register_command('old', capture, 'legacy', True)
    api.register_command('hintless', capture, 'no hint')
    api.register_command('capture', capture, argument_hint='[中文参数很长很长很长]')
''')
    session = make_session(ui=ui)
    session.templates['hintless'] = ('collision', '$ARGUMENTS')
    app = VirgoApp(session, ui)
    copied = []
    monkeypatch.setattr(app, 'copy_to_clipboard', copied.append)
    async with app.run_test() as pilot:
        for name in ('old', 'hintless'):
            app.editor.load_text('/' + name)
            app.editor.move_cursor(app.editor.document.end)
            await pilot.pause()
            assert '[' not in rendered(app)
        assert session.commands.get('old').concurrent
        app.editor.load_text('/capture')
        app.editor.move_cursor(app.editor.document.end)
        await pilot.pause()
        assert '[中文参数' in rendered(app)
        assert any(
            seg.style and seg.style.color == Color.parse("bright_black")
            for seg in app.editor.render_line(0)
        )
        app.set_focus(None)
        await pilot.pause()
        assert '[' not in rendered(app)
        app.editor.focus()
        await pilot.press('shift+home')
        app.editor.action_copy()
        assert copied == ['/capture']
        await pilot.press('end', 'enter')
        await wait_for(pilot, lambda: 'captured' in session.services)
        assert session.services['captured'] == ''
        assert app.history.entries[-1] == '/capture'
        assert '[中文' not in app.history.path.read_text()
        await pilot.press('up')
        assert app.editor.text == '/capture'
        assert '[中文参数' in rendered(app)
        assert not app.completion_names


async def test_workspace_switch_uses_current_command_metadata(run_app, project, tmp_path):
    from tests.cli.tui.test_session_switching import saved_session

    target = tmp_path / 'target'
    path = saved_session(target)
    (tmp_path / 'home' / 'private').mkdir(parents=True, exist_ok=True)
    (tmp_path / 'home' / 'private' / 'settings.json').write_text(json.dumps({
        'extensions': {'trustedProjects': [str(project.resolve()), str(target.resolve())]},
    }), encoding='utf-8')
    for root, hint in ((project, '[first]'), (target, '[second]')):
        directory = root / '.virgo' / 'extensions'
        directory.mkdir(parents=True)
        (directory / 'hint.py').write_text(
            'def setup(api):\n'
            f'    api.register_command("custom", lambda s,a: None, argument_hint="{hint}")\n'
        )
    async with run_app(trust_project_extensions=False) as (app, pilot):
        await pilot.press(*'/custom')
        assert '[first]' in rendered(app)
        await app.change_conversation(path)
        await wait_for(pilot, lambda: app.session.cwd == target and app.editor.text == '')
        await pilot.press(*'/custom')
        assert '[second]' in rendered(app)
        assert '[first]' not in rendered(app)


async def test_hint_undo_redo_and_soft_wrap(run_app):
    async with run_app() as (app, pilot):
        await pilot.press(*'/model ')
        app.editor.history.checkpoint()
        await pilot.press('x')
        assert '[' not in rendered(app)
        await pilot.press('ctrl+z')
        assert app.editor.text == '/model '
        assert '[' in rendered(app)
        await pilot.press('ctrl+y')
        assert app.editor.text == '/model x'
        assert '[' not in rendered(app)
        await pilot.press('backspace')
        await pilot.resize_terminal(7, 24)
        await wait_for(pilot, lambda: app.editor.wrapped_document.height > 1)
        assert '[' not in rendered(app)
        await pilot.resize_terminal(80, 24)
        await wait_for(pilot, lambda: app.editor.wrapped_document.height == 1)
        assert '[provider/id]' in rendered(app)


@pytest.mark.pty
def test_real_terminal_argument_hint(project, tmp_path):
    from tests.support.terminal import ENTER_SCREEN, HAS_PTY, PtyClient

    if not HAS_PTY:
        pytest.skip('requires POSIX PTY')
    with PtyClient(project, tmp_path / 'hint-home') as terminal:
        terminal.wait_for(lambda data: ENTER_SCREEN in data and b'No-Limit' in data)
        terminal.send_and_expect(b'/model ', '[provider/id]')
        terminal.resize(24, 24)
        terminal.pump(0.2)
        terminal.resize(80, 24)
        terminal.pump(0.2)
        terminal.send(b'\x03')
        terminal.exit_cleanly(b"/exit\r")
