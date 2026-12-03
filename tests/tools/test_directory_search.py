"""Directory searches through the session's Broker file tools."""

import os
import re
import shutil
import subprocess

import pytest

from tests.support.harness import run_tool


def file_symlink(link, target):
    try:
        link.symlink_to(target)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("Creating a file symlink requires Windows symlink privileges")
        raise


@pytest.mark.parametrize("entry", ["fifo", "external-link"])
@pytest.mark.parametrize("mode", ["content", "files", "count"])
def test_grep_pages_past_unreadable_entry(project, tmp_path, broker_session, entry, mode):
    for name in ("a", "z"):
        (project / name).write_text("hit")
    if entry == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("Named filesystem FIFOs require POSIX")
        os.mkfifo(project / entry)
    else:
        target = tmp_path / "outside.txt"
        target.write_text("hit outside the workspace")
        file_symlink(project / entry, target)

    session = broker_session()
    args = {"pattern": "hit", "mode": mode, "limit": 1}
    first = run_tool(session, "search", "grep", args)
    assert not first.is_error, first.text()
    assert first.details["unreadable_files"] == 1
    assert f"Skipped (unreadable): {entry}" in first.text().splitlines()
    assert "outside" not in first.text()
    suffix = {"content": ":1:hit", "files": "", "count": ":1"}[mode]
    assert first.text().splitlines()[-1] == "a" + suffix
    cursor = re.search(r"\bcursor=([\w:]+)", first.text())
    assert cursor and first.details["next_offset"] == 1
    last = run_tool(session, "continue", "grep", {**args, "cursor": cursor[1]})
    assert not last.is_error and last.text() == "z" + suffix
    assert not session.ui.questions


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Named filesystem FIFOs require POSIX")
def test_grep_explicit_fifo_reports_unsupported_type(project, broker_session):
    os.mkfifo(project / "pipe")
    result = run_tool(broker_session(), "search pipe", "grep", {"pattern": "hit", "path": "pipe"})
    assert result.is_error, result.text()
    assert "regular file" in result.text() and "pipe" in result.text()
    assert result.details.get("status") != "resource_denied"


def test_grep_explicit_external_link_requires_approval(project, tmp_path, broker_session):
    target = tmp_path / "outside.txt"
    target.write_text("hit outside the workspace")
    file_symlink(project / "link", target)
    session = broker_session()
    result = run_tool(session, "search link", "grep", {"pattern": "hit", "path": "link"})
    assert result.is_error and result.details["status"] == "resource_denied"
    assert result.details["boundary"]["dimension"] == "read_paths"
    assert len(session.ui.questions) == 1 and str(target.resolve()) in session.ui.questions[0]
    assert "hit outside the workspace" not in result.text()


@pytest.mark.parametrize("include_ignored", [False, True])
@pytest.mark.parametrize(("tool", "pattern"), [("glob", "*"), ("grep", "gitdir:")])
def test_search_skips_linked_worktree_gitfile(
    project, tmp_path, make_session, monkeypatch, include_ignored, tool, pattern,
):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is unavailable on this host")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    subprocess.run([git, "init", "-q", repo], check=True)
    subprocess.run([git, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "--allow-empty", "-qm", "initial"], cwd=repo, check=True)
    subprocess.run([git, "worktree", "add", "-q", "--detach", project], cwd=repo, check=True)
    assert (project / ".git").read_bytes().startswith(b"gitdir:")
    (project / "build").write_text("gitdir: documentation example")
    result = run_tool(make_session(), "search worktree", tool, {"pattern": pattern, "include_ignored": include_ignored})
    expected = "build" if tool == "glob" else "build:1:gitdir: documentation example"
    assert not result.is_error and result.text() == expected
