"""Path completion behavior at the real fullscreen editor boundary."""

from __future__ import annotations

import os
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import OptionList

from virgo.cli.tui.path_completion import (
    SearchScope,
    display_path,
    matching_paths,
    mention_at,
    quote_path,
    scan_paths,
    search_scope,
)

from tests.support.tui import wait_for


def test_search_scope_and_quoted_mention(project):
    assert mention_at("user@example.com", 0, 16) is None
    mention = mention_at('review @"folder name/fi" now', 1, 23)
    assert mention is not None and mention.query == "folder name/fi"
    assert mention.row == 1
    assert search_scope(project, "sess")[0] == SearchScope(project, True)
    assert search_scope(project, "src/")[0] == SearchScope(project / "src")
    assert search_scope(project, "../")[0] == SearchScope(project.parent)
    assert display_path(project.parent, project, True) == project.parent.as_posix() + "/"


def test_workspace_search_respects_ignore_and_finds_empty_directories(project, tmp_path):
    (project / ".gitignore").write_text("ignored/\n*.log\n", encoding="utf-8")
    (project / "ignored").mkdir()
    (project / "ignored" / "hidden.py").touch()
    (project / "src").mkdir()
    (project / "src" / "empty").mkdir()
    (project / "src" / "session.py").touch()
    (project / "src" / "session.log").touch()
    (project / "session.py").touch()
    scope = SearchScope(project, True)
    result = scan_paths(scope, project, tmp_path / "private", Event())
    assert result.available
    paths = {entry.path.relative_to(project).as_posix() for entry in result.entries}
    assert {"src", "src/empty", "src/session.py", "session.py"} <= paths
    assert not {"ignored", "ignored/hidden.py", "src/session.log"} & paths
    assert matching_paths(result, scope, "session.py")[0].path == project / "session.py"
    assert matching_paths(result, scope, "ssn")[0].path == project / "session.py"


def test_external_directory_scan_is_shallow_and_excludes_private_paths(project, tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    child = external / "child"
    child.mkdir()
    (child / "nested.txt").touch()
    (external / "visible.txt").touch()
    user_dir = external
    private = user_dir / "private"
    private.mkdir()
    (private / "secret.txt").touch()
    scope = SearchScope(external)
    result = scan_paths(scope, project, user_dir, Event())
    assert {entry.path for entry in result.entries} == {child, external / "visible.txt"}
    assert matching_paths(result, scope, "")[0].path == external
    assert not scan_paths(SearchScope(private), project, user_dir, Event()).available


async def test_directory_navigation_empty_directory_and_parent_restore(run_app, project):
    (project / "empty").mkdir()
    (project / "other").mkdir()

    async with run_app(size=(100, 30)) as (app, pilot):
        await pilot.press("@")
        await wait_for(pilot, lambda: app.completion_names == ["./", "empty/", "other/"])
        options = app.query_one("#completions", OptionList)
        await pilot.press("down", "right")
        await wait_for(pilot, lambda: app.editor.text == "@empty/" and app.completion_names == ["empty/"])
        await pilot.press("left")
        await wait_for(pilot, lambda: app.completion_names == ["./", "empty/", "other/"])
        assert options.highlighted == 1
        await pilot.press("right")
        await wait_for(pilot, lambda: app.completion_names == ["empty/"])
        await pilot.press("enter")
        assert app.editor.text == "empty/ "
        assert not options.display
        assert not app.session.main.messages
        app.editor.load_text("@empty/")
        app.editor.move_cursor(app.editor.document.end)
        await wait_for(pilot, lambda: app.completion_names == ["empty/"])
        await pilot.press("tab")
        assert app.editor.text == "@empty/"
        assert options.display
        assert not app.session.main.messages
        await pilot.press("enter")
        assert app.editor.text == "empty/ "
        assert not options.display


async def test_tab_opens_directories_and_inserts_files(run_app, project):
    (project / "src").mkdir()
    (project / "src" / "nested").mkdir()
    (project / "src" / "nested" / "target.py").touch()

    async with run_app(size=(100, 30)) as (app, pilot):
        await pilot.press("@")
        await wait_for(pilot, lambda: app.completion_names == ["./", "src/"])
        options = app.query_one("#completions", OptionList)
        await pilot.press("tab")
        assert app.editor.text == "@"
        assert options.display
        await pilot.press("down", "tab")
        await wait_for(pilot, lambda: app.editor.text == "@src/"
                       and app.completion_names == ["src/", "src/nested/"])
        await pilot.press("down", "tab")
        await wait_for(pilot, lambda: app.editor.text == "@src/nested/"
                       and app.completion_names == ["src/nested/", "src/nested/target.py"])
        await pilot.press("down", "tab")
        assert app.editor.text == "src/nested/target.py "
        assert not options.display
        assert not app.session.main.messages


async def test_path_completion_replaces_only_active_mention_and_preserves_other_lines(run_app, project):
    (project / "session.py").touch()
    (project / "other file.py").touch()

    async with run_app(size=(100, 30)) as (app, pilot):
        app.editor.load_text("first line\ncompare @sess with @other")
        app.editor.move_cursor((1, len("compare @sess")))
        await wait_for(pilot, lambda: app.completion_names == ["session.py"])
        await pilot.press("tab")
        assert app.editor.text == "first line\ncompare session.py with @other"
        app.editor.move_cursor(app.editor.document.end)
        await wait_for(pilot, lambda: app.completion_names == ["other file.py"])
        await pilot.press("enter")
        assert app.editor.text == 'first line\ncompare session.py with "other file.py" '
        assert not app.session.main.messages


async def test_external_path_and_no_matches_do_not_submit(run_app, project, tmp_path):
    external = tmp_path / "outside"
    external.mkdir()
    (external / "target.txt").touch()

    async with run_app(size=(100, 30)) as (app, pilot):
        app.editor.load_text("@../outside/")
        app.editor.move_cursor(app.editor.document.end)
        expected = [external.as_posix() + "/", (external / "target.txt").as_posix()]
        await wait_for(pilot, lambda: app.completion_names == expected)
        await pilot.press("down", "right", "tab")
        path = (external / "target.txt").as_posix()
        assert app.editor.text == quote_path(path, force=path.startswith("/")) + " "
        app.editor.load_text("@no-such-file")
        app.editor.move_cursor(app.editor.document.end)
        await wait_for(pilot, lambda: app.state.path_completion is not None
                       and not app.state.path_completion.pending)
        await pilot.press("enter", "tab")
        assert app.editor.text == "@no-such-file"
        assert not app.session.main.messages
        await pilot.press("escape")
        assert not app.query_one("#completions", OptionList).display
        await pilot.press("left")
        assert app.editor.cursor_location == (0, len("@no-such-file") - 1)


async def test_reopening_picker_refreshes_files(run_app, project):
    old = project / "old.txt"
    old.touch()

    async with run_app(size=(100, 30)) as (app, pilot):
        await pilot.press("@")
        await wait_for(pilot, lambda: "old.txt" in app.completion_names)
        await pilot.press("escape", "backspace")
        old.unlink()
        (project / "new.txt").touch()
        await pilot.press("@")
        await wait_for(pilot, lambda: "new.txt" in app.completion_names)
        assert "old.txt" not in app.completion_names


async def test_recursive_search_reuses_unchanged_tree_and_refreshes_nested_changes(run_app, project, monkeypatch):
    folder = project / "src"
    folder.mkdir()
    old = folder / "target_old.py"
    old.touch()
    ignored = folder / ".gitignore"
    ignored.write_text("target_hidden.py\n", encoding="utf-8")
    (folder / "target_hidden.py").touch()

    async with run_app() as (app, pilot):
        async def search(query, expected):
            app.editor.load_text("@" + query)
            app.editor.move_cursor(app.editor.document.end)
            await wait_for(pilot, lambda: app.completion_names == expected)
            await pilot.press("escape")

        await search("old", ["src/target_old.py"])
        scanned = []
        scandir = os.scandir

        def count_scan(directory):
            scanned.append(directory)
            return scandir(directory)

        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", count_scan)
            await search("target", ["src/target_old.py"])
        assert folder not in scanned

        old.rename(folder / "target_new.py")
        await search("new", ["src/target_new.py"])
        ignored.write_text("target_new.py\n", encoding="utf-8")
        await search("target", ["src/target_hidden.py"])


def test_ranked_search_across_blocks(project, tmp_path):
    # More than one page of weaker matches must not hide an exact or prefix match.
    names = [f"extra_ab_{i:03}.txt" for i in range(150)]
    for relative in (*names, "ab", "d/AB", "abc", "ab-dir/file", "xab", "zab/file", "axb", "a/b"):
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    scope = SearchScope(project, True)
    result = scan_paths(scope, project, tmp_path / "private", Event())
    matches = [choice.relative for choice in matching_paths(result, scope, "aB")]
    assert matches == ["ab", "d/AB", "abc", "ab-dir", "ab-dir/file", "xab", "zab", *names[:93]]
    for relative in names:
        (project / relative).unlink()
    result = scan_paths(scope, project, tmp_path / "private", Event(), result)
    assert [choice.relative for choice in matching_paths(result, scope, "ab")] == [
        "ab", "d/AB", "abc", "ab-dir", "ab-dir/file", "xab", "zab", "zab/file", "axb", "a/b",
    ]


def test_refresh_git_excludes_private_roots_and_cancelled_scans(project, tmp_path):
    (project / "Straße.txt").touch()
    (project / "api.key").touch()
    private = tmp_path / "private"
    scope = SearchScope(project, True)
    result = scan_paths(scope, project, private, Event())
    assert [choice.relative for choice in matching_paths(result, scope, "STRASSE")] == ["Straße.txt"]
    git_info = project / ".git" / "info"
    git_info.mkdir(parents=True)
    result = scan_paths(scope, project, private, Event(), result)
    exclude = git_info / "exclude"
    exclude.write_text("api.key\n", encoding="utf-8")
    result = scan_paths(scope, project, private, Event(), result)
    assert not matching_paths(result, scope, "api")
    exclude.write_text("*.txt\n", encoding="utf-8")
    result = scan_paths(scope, project, private, Event(), result)
    assert [choice.relative for choice in matching_paths(result, scope, "api")] == ["api.key"]
    assert not matching_paths(result, scope, "strasse")
    (project / "private").mkdir()
    (project / "private" / "api.key").touch()
    result = scan_paths(scope, project, project, Event(), result)
    assert not any(c.relative == "private/api.key" for c in matching_paths(result, scope, "api"))
    cancel = Event()
    cancel.set()
    assert not scan_paths(scope, project, private, cancel, result).entries


@pytest.mark.parametrize("rules", [".git/info/exclude", ".gitignore"])
def test_new_ignore_file_refreshes_with_unchanged_parent_metadata(project, tmp_path, monkeypatch, rules):
    # Two changes can fall within the same observable directory timestamp on Windows.
    path = project / rules
    path.parent.mkdir(parents=True, exist_ok=True)
    (project / "api.key").touch()
    metadata = path.parent.lstat()
    lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda p: metadata if p == path.parent else lstat(p))
    scope = SearchScope(project, True)
    private = tmp_path / "private"
    previous = scan_paths(scope, project, private, Event())
    assert [p.relative for p in matching_paths(previous, scope, "api")] == ["api.key"]
    path.write_text("api.key\n", encoding="utf-8")

    refreshed = scan_paths(scope, project, private, Event(), previous)
    assert not matching_paths(refreshed, scope, "api")


def test_linked_ignore_rules_and_directory_replacement_refresh(project, tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "secret").touch()
    scope = SearchScope(project, True)
    folder = project / "public"
    folder.mkdir()
    (folder / "visible").touch()
    rules = project / "rules"
    rules.write_text("", encoding="utf-8")
    try:
        (project / ".gitignore").symlink_to(rules)
    except OSError as error:
        pytest.skip(f"Creating symbolic links is unavailable: {error}")
    result = scan_paths(scope, project, private, Event())
    assert matching_paths(result, scope, "visible")
    rules.write_text("visible\n", encoding="utf-8")
    result = scan_paths(scope, project, private, Event(), result)
    assert not matching_paths(result, scope, "visible")
    (project / ".gitignore").unlink()
    result = scan_paths(scope, project, private, Event(), result)
    assert matching_paths(result, scope, "visible")
    folder.rename(tmp_path / "moved")
    folder.symlink_to(private, target_is_directory=True)
    result = scan_paths(scope, project, private, Event(), result)
    assert not matching_paths(result, scope, "visible")
    assert not matching_paths(result, scope, "secret")


async def test_refining_same_choices_restores_first_visible_option(run_app, project):
    for name in ("session_a.py", "session_b.py"):
        (project / name).touch()
    async with run_app(size=(80, 24)) as (app, pilot):
        await pilot.press("@", "s")
        await wait_for(pilot, lambda: app.completion_names == ["session_a.py", "session_b.py"])
        await pilot.press("down", "e")
        options = app.query_one("#completions", OptionList)
        await wait_for(pilot, lambda: options.highlighted == 0 and app.editor.text == "@se")
        screen = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
        assert "session_a.py" in screen and "session_b.py" in screen
        await pilot.press("enter")
        assert app.editor.text == "session_a.py "
