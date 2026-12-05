"""Directory search backends return interchangeable path:line:text results."""

import os
import shutil
import subprocess
import sys
import threading
from pathlib import PureWindowsPath

import pytest

from virgo.agent.types import ToolContext
from virgo.execution import HostContext
from virgo.tools import EDIT, GLOB, GREP
from virgo.tools.fs import search

from tests.support.execution import file_policy

RG = shutil.which("rg")


def require_rg(reason: str) -> str:
    if RG:
        return RG
    if os.environ.get("VIRGO_REQUIRE_RG_TESTS") == "1":
        pytest.fail(f"VIRGO_REQUIRE_RG_TESTS=1 but ripgrep (rg) is not on PATH ({reason})")
    pytest.skip(reason)


@pytest.fixture
def tree(project):
    (project / "src").mkdir()
    (project / "src" / "a.py").write_bytes("first\r\nα HIT[x]\r\nlast\r\nextra\r\nHIT[x]\r\n".encode())
    (project / "b.txt").write_text("first\nhit[x]\nlast")
    return ToolContext("search", project, threading.Event())


@pytest.mark.parametrize("options", [
    {}, {"mode": "files"}, {"mode": "count"}, {"context": 1}, {"context": 1, "offset": 1, "limit": 1},
    {"fixed_strings": True}, {"ignore_case": True, "mode": "count"}, {"glob": "**/*.{py,md}"},
    {"offset": 1, "limit": 1}, {"mode": "files", "offset": 1, "limit": 1},
    {"pattern": r"first\r?\n.*HIT", "multiline": True, "context": 1},
])
def test_rg_and_python_agree(tree, monkeypatch, options):
    require_rg("ripgrep required for backend comparison")
    cmd = []
    original = subprocess.Popen

    def spawn(argv, **kwargs):
        cmd.append(argv)
        return original(argv, **kwargs)

    monkeypatch.setattr(search.subprocess, "Popen", spawn)
    args = {"pattern": "HIT[x]" if options.get("fixed_strings") else "hit", "ignore_case": True, **options}
    with monkeypatch.context() as fast_path:
        fast_path.setattr(HostContext, "walk_files", lambda *a, **kw: pytest.fail("unexpected fallback"))
        fast = GREP.execute(args, tree)
    assert len(cmd) == 1 and "--no-follow" in cmd[0] and "--max-filesize" in cmd[0]
    monkeypatch.setattr(search.shutil, "which", lambda _: None)
    slow = GREP.execute(args, tree)
    assert not fast.is_error and not slow.is_error
    assert fast.as_text() == slow.as_text() and fast.details == slow.details


def test_grep_excerpt_bounds_wide_line_and_edits_substring(tree):
    line = "界" * 4100 + "needle"
    (tree.cwd / "long").write_text(line)
    result = GREP.execute({"path": "long", "pattern": "needle"}, tree)
    path_name, lineno, excerpt = result.as_text().split(":", 2)
    assert (path_name, lineno) == ("long", "1")
    assert len(excerpt) < 510 and excerpt.endswith("needle")
    edited = EDIT.execute({"path": "long", "old_string": "needle", "new_string": "ok"}, tree)
    assert not edited.is_error and (tree.cwd / "long").read_text() == "界" * 4100 + "ok"


@pytest.mark.parametrize("tool,pattern", [(GLOB, "*"), (GREP, "private")])
def test_descendant_deny_bypasses_rg(tree, monkeypatch, tool, pattern):
    secret = tree.cwd / "private-dir"
    secret.mkdir()
    (secret / "secret.txt").write_text("private contents")
    access = file_policy(tree.cwd, private_paths=(secret,))
    monkeypatch.setattr(search.shutil, "which", lambda _: "rg")
    monkeypatch.setattr(search.subprocess, "Popen", lambda *a, **k: pytest.fail("protected tree sent to rg"))
    result = tool.execute({"pattern": pattern}, tree, access=access)
    assert not result.is_error and "secret" not in result.as_text() and "private" not in result.as_text()


@pytest.mark.parametrize("use_rg", [False, True])
def test_directory_search_skips_external_symlinks(tree, monkeypatch, use_rg):
    if use_rg:
        require_rg("requires ripgrep")
        monkeypatch.setattr(HostContext, "walk_files", lambda *a, **kw: pytest.fail("unexpected fallback"))
    else:
        monkeypatch.setattr(search.shutil, "which", lambda _: None)
    outside = tree.cwd.parent / "external"
    outside.mkdir()
    (outside / "secret").write_text("outside")
    try:
        (tree.cwd / "file-link").symlink_to(outside / "secret")
        (tree.cwd / "dir-link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symlinks is unavailable")
    assert GREP.execute({"pattern": "outside"}, tree).as_text() == "(no matches)"
    assert "link" not in GLOB.execute({"pattern": "*"}, tree).as_text()


def test_rg_regex_error_retries_python(tree, monkeypatch):
    require_rg("requires real ripgrep syntax error")
    path = tree.cwd / "b.txt"
    visited = []
    original = HostContext.read_bytes

    def read(access, p, **options):
        visited.append(p)
        return original(access, p, **options)

    monkeypatch.setattr(HostContext, "read_bytes", read)
    result = GREP.execute({"pattern": "hit(?=\\[)"}, tree)
    assert result.as_text() == "b.txt:2:hit[x]" and path in visited


@pytest.mark.parametrize("backend", ["rg", "python"])
def test_cancellation_interrupts_search(tree, monkeypatch, backend):
    started = threading.Event()
    if backend == "rg":
        original = subprocess.Popen
        monkeypatch.setattr(search.shutil, "which", lambda _: "rg")

        def stall(argv, **kw):
            process = original([sys.executable, "-c", "import time; time.sleep(30)"], **kw)
            started.set()
            return process

        monkeypatch.setattr(search.subprocess, "Popen", stall)
    else:
        monkeypatch.setattr(search.shutil, "which", lambda _: None)
        original = HostContext.read_bytes

        def read(access, path, **kw):
            started.set()
            assert tree.signal.wait(2)
            return original(access, path, **kw)

        monkeypatch.setattr(HostContext, "read_bytes", read)
    results = []
    thread = threading.Thread(target=lambda: results.append(GREP.execute({"pattern": "hit"}, tree)))
    thread.start()
    assert started.wait(2)
    tree.signal.set()
    thread.join(2)
    assert not thread.is_alive() and results[0].is_error and results[0].details["cancelled"]


def test_glob_directory_types_use_broker_walk(tree, monkeypatch):
    require_rg("requires ripgrep")
    calls = []
    original = HostContext.walk_files

    def walk(access, *args, **kwargs):
        calls.append(args[0])
        yield from original(access, *args, **kwargs)

    monkeypatch.setattr(HostContext, "walk_files", walk)
    assert "a.py" in GLOB.execute({"pattern": "**/*.{py,txt}"}, tree).as_text()
    assert not calls
    for kind in ("directories", "all"):
        assert "src/" in GLOB.execute({"pattern": "*", "type": kind}, tree).as_text().splitlines()
    assert len(calls) == 2


@pytest.mark.parametrize("use_rg", [False, True])
def test_search_includes_dotfiles_but_skips_git_and_ignored(tree, monkeypatch, use_rg):
    if use_rg:
        require_rg("requires ripgrep")
    else:
        monkeypatch.setattr(search.shutil, "which", lambda _: None)
    (tree.cwd / ".github" / "workflows").mkdir(parents=True)
    (tree.cwd / ".github" / "workflows" / "ci.yml").write_text("name: CI-DOTFILE\n")
    (tree.cwd / ".git").mkdir()
    (tree.cwd / ".git" / "config").write_text("CI-DOTFILE\n")
    (tree.cwd / ".venv").mkdir()
    (tree.cwd / ".venv" / "pkg.py").write_text("CI-DOTFILE\n")
    assert GLOB.execute({"pattern": "*.yml"}, tree).as_text().splitlines() == [".github/workflows/ci.yml"]
    assert GLOB.execute({"pattern": ".github/*", "type": "directories"}, tree).as_text().splitlines() == [
        ".github/workflows/"
    ]
    assert GREP.execute({"pattern": "CI-DOTFILE"}, tree).as_text().splitlines() == [
        ".github/workflows/ci.yml:1:name: CI-DOTFILE"
    ]


def test_display_path_uses_posix_relative_and_native_external():
    from virgo.tools.fs._common import display_path

    cwd = PureWindowsPath(r"C:\repo")
    assert display_path(PureWindowsPath(r"C:\repo\.github\workflows\ci.yml"), cwd) == ".github/workflows/ci.yml"
    assert display_path(PureWindowsPath(r"C:\outside\file.txt"), cwd) == r"C:\outside\file.txt"


def test_glob_keeps_large_files(tree):
    require_rg("requires ripgrep")
    path = tree.cwd / "large"
    with path.open("wb") as stream:
        stream.truncate(6 * 1024 * 1024)
    assert GLOB.execute({"pattern": "large"}, tree).as_text() == "large"


def test_rg_launch_failure_uses_broker_walk(tree, monkeypatch):
    monkeypatch.setattr(search.shutil, "which", lambda _: "rg")

    def unavailable(*args, **kwargs):
        raise OSError("executable disappeared")

    monkeypatch.setattr(search.subprocess, "Popen", unavailable)
    assert GREP.execute({"pattern": "hit"}, tree).as_text() == "b.txt:2:hit[x]"
    assert GLOB.execute({"pattern": "./*.txt"}, tree).as_text() == "b.txt"


def test_rg_stops_when_page_is_full(tree, monkeypatch):
    import json

    event = {"type": "match", "data": {"path": {"text": "./b.txt"}, "line_number": 2,
                                       "lines": {"text": "hit[x]\n"}, "submatches": [{"start": 0, "end": 3}]}}
    script = f"import time; print({json.dumps(event)!r}, flush=True); time.sleep(30)"
    original = subprocess.Popen
    process = []

    def spawn(argv, **kwargs):
        process.append(original([sys.executable, "-c", script], **kwargs))
        return process[-1]

    monkeypatch.setattr(search.shutil, "which", lambda _: "rg")
    monkeypatch.setattr(search.subprocess, "Popen", spawn)
    results = []
    thread = threading.Thread(target=lambda: results.append(GREP.execute({"pattern": "hit", "limit": 1}, tree)))
    thread.start()
    try:
        thread.join(3)
        assert not thread.is_alive() and process[0].poll() is not None
        assert results[0].as_text() == "b.txt:2:hit[x]"
    finally:
        tree.signal.set()
        thread.join(2)


def test_grep_rg_json_stream_formats_context_without_dot_slash_prefix(tree, monkeypatch):
    import json

    events = [
        {"type": "context", "data": {"path": {"text": "./b.txt"}, "line_number": 1,
                                     "lines": {"text": "first\n"}, "submatches": []}},
        {"type": "match", "data": {"path": {"text": "./b.txt"}, "line_number": 2,
                                   "lines": {"text": "hit[x]\n"}, "submatches": [{"start": 0, "end": 3}]}},
        {"type": "context", "data": {"path": {"text": "./b.txt"}, "line_number": 3,
                                     "lines": {"text": "last\n"}, "submatches": []}},
        {"type": "end", "data": {"path": {"text": "./b.txt"}}},
    ]
    payload = "\n".join(json.dumps(event) for event in events) + "\n"
    original = subprocess.Popen

    def spawn_json(argv, **kwargs):
        return original([sys.executable, "-c", f"import sys; sys.stdout.write({payload!r})"], **kwargs)

    monkeypatch.setattr(search.shutil, "which", lambda _: "rg")
    monkeypatch.setattr(search.subprocess, "Popen", spawn_json)
    result = GREP.execute({"pattern": "hit", "context": 1}, tree)
    assert not result.is_error
    assert result.as_text().splitlines() == ["b.txt-1-first", "b.txt:2:hit[x]", "b.txt-3-last"]
