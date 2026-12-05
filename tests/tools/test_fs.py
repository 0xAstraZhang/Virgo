"""File tools: read paging, write, edit matching, glob and grep."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path, PurePosixPath

import pytest

from virgo.agent.types import ToolContext
from virgo.execution import HostContext
from virgo.tools import EDIT, GLOB, GREP, READ, WRITE
from virgo.tools.fs import glob_match, make_file_tool
from virgo.tools.output import MAX_LINES

from tests.support import REPO_ROOT
from tests.support.execution import file_policy


def ctx(cwd: Path) -> ToolContext:
    return ToolContext("c1", cwd, threading.Event())


def test_grep_distinguishes_missing_target_from_no_matches(project):
    (project / "empty").touch()
    missing = GREP.execute({"path": "typo", "pattern": "absent"}, ctx(project))
    empty = GREP.execute({"path": "empty", "pattern": "absent"}, ctx(project))
    assert missing.is_error and "typo" in missing.as_text()
    assert not empty.is_error and "no matches" in empty.as_text()


def test_grep_keeps_matching_text_when_adjacent_hits_share_context(project):
    (project / "wide").write_text("before\nFOUND1\n" + "界" * 800 + "FOUND2\nafter")
    result = GREP.execute({"path": "wide", "pattern": "FOUND.", "context": 1}, ctx(project))
    lines = result.as_text().splitlines()
    assert len(lines) == 4
    assert lines[2].startswith("wide:3:…") and lines[2].endswith("FOUND2")
    assert len(lines[2]) < 520


def test_search_emits_each_context_row_once(project):
    (project / "rows").write_text("before\nhit A\nshared\nhit B\nafter\nomitted\nnear\nhit C")
    result = GREP.execute({"pattern": "hit", "context": 1, "path": "rows"}, ctx(project))
    assert result.as_text().splitlines() == ["rows-1-before", "rows:2:hit A", "rows-3-shared",
                                            "rows:4:hit B", "rows-5-after", "--", "rows-7-near", "rows:8:hit C"]


def test_read_pages_large_files(project):
    f = project / "big.txt"
    f.write_text("".join(f"line {i}\n" for i in range(1, MAX_LINES + 501)), newline="\n")
    r = READ.execute({"path": "big.txt"}, ctx(project))
    assert r.as_text().startswith("1|line 1\n2|line 2\n")
    assert f"Use offset={MAX_LINES}" in r.as_text()
    r2 = READ.execute({"path": "big.txt", "offset": MAX_LINES + 1, "limit": 3}, ctx(project))
    assert r2.as_text().startswith(f"{MAX_LINES + 1}|")
    assert READ.execute({"path": "missing.txt"}, ctx(project)).is_error


def test_read_early_pages_stop_before_the_rest_of_the_file(project, monkeypatch):
    from contextlib import contextmanager

    path = project / "large.log"
    path.write_bytes(b"x\n" * (2 * 1024 * 1024))
    positions = []
    fdopen = os.fdopen

    @contextmanager
    def measured_open(*args, **kwargs):
        with fdopen(*args, **kwargs) as stream:
            yield stream
            positions.append(stream.tell())

    monkeypatch.setattr(os, "fdopen", measured_open)
    for offset in (1, 2):
        page = READ.execute({"path": path.name, "offset": offset, "limit": 1}, ctx(project))
        assert page.as_text().startswith(f"{offset}|x\n")
        assert f"Use offset={offset + 1}" in page.as_text()
        assert page.details["total"] is None and page.details["total_bytes"] == 4 * 1024 * 1024
    assert len(positions) == 2 and max(positions) < 256 * 1024


def test_read_line_numbered_output_stays_within_byte_budget(project):
    from virgo.tools.output import MAX_BYTES

    f = project / "wide.txt"
    f.write_text("".join(f"{'x' * 120}\n" for _ in range(600)), newline="\n")
    result = READ.execute({"path": "wide.txt"}, ctx(project))
    assert not result.is_error
    assert len(result.as_text().encode("utf-8")) <= MAX_BYTES
    assert result.as_text().startswith("1|")
    assert "Use offset=" in result.as_text()


def test_read_late_unicode_page_bounds_decoded_memory(project):
    import tracemalloc

    path = project / "late.txt"
    path.write_bytes("行🚀\r\n".encode() * 180_000 + b"last")
    tracemalloc.start()
    try:
        result = READ.execute({"path": "late.txt", "offset": 180_000}, ctx(project))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.as_text() == "180000|行🚀\n180001|last"
    assert result.details["total"] == 180_001
    assert peak < 8 * 1024 * 1024


def test_read_first_line_near_budget_with_following_lines_never_exceeds_max_bytes(project):
    from virgo.tools.output import MAX_BYTES

    f = project / "near_limit.txt"
    f.write_text(("a" * (MAX_BYTES - 4)) + "\nsecond line\n", newline="\n")
    result = READ.execute({"path": "near_limit.txt"}, ctx(project))
    assert len(result.as_text().encode("utf-8")) <= MAX_BYTES
    assert not result.is_error and "[+" in result.as_text()


@pytest.mark.parametrize("tool,arguments", [
    (READ, {"path": "secret.txt"}),
    (GREP, {"path": ".", "pattern": "private"}),
    (GLOB, {"path": ".", "pattern": "*"}),
])
def test_file_tools_enforce_read_scope(project, tool, arguments):
    outside = project.parent / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("private-value")
    arguments = {**arguments, "path": str(outside / arguments["path"])}
    policy = file_policy(project)
    wrapped = make_file_tool(tool, lambda _ctx: policy)
    denied = wrapped.execute(arguments, ctx(project))
    assert denied.is_error and denied.details["boundary"]["dimension"] == "read_paths"
    assert "private-value" not in denied.as_text()
    full_read = file_policy(project, read_paths=(project.parent,))
    allowed = make_file_tool(tool, lambda _ctx: full_read).execute(arguments, ctx(project))
    assert not allowed.is_error, allowed.as_text()


@pytest.mark.parametrize("tool", [READ, GREP])
def test_scoped_read_cannot_follow_external_symlink(project, tool):
    outside = project.parent / "secret.txt"
    outside.write_text("private-value")
    link = project / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Creating file symlinks is unavailable")
    policy = file_policy(project)
    arguments = {"path": "link.txt", **({"pattern": "private"} if tool is GREP else {})}
    result = make_file_tool(tool, lambda _ctx: policy).execute(arguments, ctx(project))
    assert result.is_error and "private-value" not in result.as_text()


def test_file_tools_keep_private_storage_hidden_and_full_scope_writes_explicit(project):
    private = project.parent / "home"
    secret = private / "secret.txt"
    secret.write_text("private-value")
    policy = file_policy(project, read_paths=(project.parent,), write_paths=(project.parent,), private_paths=(private,))
    read = make_file_tool(READ, lambda _ctx: policy)
    denied = read.execute({"path": str(secret)}, ctx(project))
    assert denied.is_error and denied.details["boundary"]["dimension"] == "protected_path"
    target = project.parent / "outside.txt"
    write = make_file_tool(WRITE, lambda _ctx: policy)
    result = write.execute({"path": str(target), "content": "allowed"}, ctx(project))
    assert not result.is_error and target.read_text() == "allowed", result.as_text()
    readonly = file_policy(project, read_paths=(project.parent,))
    denied = make_file_tool(WRITE, lambda _ctx: readonly).execute(
        {"path": str(target), "content": "denied"}, ctx(project))
    assert denied.is_error and target.read_text() == "allowed"


def test_write_creates_parents(project):
    r = WRITE.execute({"path": "a/b/c.txt", "content": "hi"}, ctx(project))
    assert not r.is_error and (project / "a/b/c.txt").read_text() == "hi"


@pytest.mark.skipif(os.name != "posix", reason="POSIX creation modes")
@pytest.mark.parametrize("mask,parent_mode,expected", [
    (0o022, 0o755, "0644"),
    (0o077, 0o755, "0600"),
    (0o027, 0o777, "0640"),
    (0o000, 0o700, "0600"),
    (0o000, 0o777, "0664"),
], ids=["usual", "strict", "group-read", "private-parent", "world-writable-parent"])
def test_write_new_file_mode_follows_workspace_visibility(project, mask, parent_mode, expected):
    parent = project / "files"
    parent.mkdir()
    parent.chmod(parent_mode)
    script = textwrap.dedent("""
        import sys
        from tests.support.execution import profile_session, sandbox_config
        from tests.support.harness import run_tool

        with profile_session(sys.argv[1], settings=sandbox_config(), approval_policy="never") as session:
            result = run_tool(session, "create file", "write", {"path": "files/write", "content": "payload"})
            assert not result.is_error, result.text()
    """)
    subprocess.run([sys.executable, "-c", script, str(project)], cwd=REPO_ROOT,
                   umask=mask, check=True, timeout=30)
    modes = {path.name: f"{stat.S_IMODE(path.stat().st_mode):04o}" for path in parent.iterdir()}
    assert modes == {"write": expected}
    assert all(path.read_bytes() == b"payload" for path in parent.iterdir())


def test_write_preserves_existing_file_mode(project):
    if os.name == "nt":
        pytest.skip("POSIX file modes are not available on Windows")
    target = project / "script.sh"
    target.write_text("#!/bin/sh\n")
    target.chmod(0o755)
    assert not WRITE.execute({"path": "script.sh", "content": "echo ok\n"}, ctx(project)).is_error
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


@pytest.mark.parametrize("tool,options", [
    (GLOB, {}), (GREP, {"mode": "content"}), (GREP, {"mode": "files"}), (GREP, {"mode": "count"}),
], ids=["glob", "grep-content", "grep-files", "grep-count"])
def test_directory_search_reports_incomplete_scan_only_with_unvisited_files(project, monkeypatch, tool, options):
    monkeypatch.setattr("virgo.tools.fs.search.shutil.which", lambda _: None)
    monkeypatch.setattr("virgo.tools.fs.MAX_WALK_FILES", 2)
    for name in ("a", "b"):
        (project / name).write_text(name)

    def search(pattern):
        result = tool.execute({"pattern": pattern, **options}, ctx(project))
        assert not result.is_error
        return result.as_text()

    (project / "node_modules").mkdir()
    (project / "node_modules" / "z").write_text("z")
    assert search("z") == "(no matches)"
    (project / "z").write_text("z")
    for pattern in ("a", "z"):
        result = search(pattern)
        assert "incomplete" in result.lower() and "path" in result.lower()
        rows = result.splitlines()
        if pattern == "z":
            assert "(no matches)" in rows
        else:
            assert any(row == "a" or row.startswith("a:") for row in rows)


def test_glob_and_grep(project):
    (project / "src").mkdir()
    (project / "src" / "a.py").write_text("def hello():\n    return 1\n")
    (project / "b.txt").write_text("hello world\n")
    (project / "node_modules").mkdir()
    (project / "node_modules" / "skip.py").write_text("hello")
    g = GLOB.execute({"pattern": "**/*.py"}, ctx(project)).as_text()
    assert "src/a.py" in g and "skip.py" not in g
    out = GREP.execute({"pattern": "hello", "glob": "*.py"}, ctx(project)).as_text()
    assert out == "src/a.py:1:def hello():"
    assert (
        "b.txt:1:hello world"
        in GREP.execute({"pattern": "HELLO", "ignore_case": True}, ctx(project)).as_text()
    )


def test_grep_context_crosses_chunk_and_crlf_boundaries(project):
    data = b"pad\n" * 4095 + b"pre\r\n" + b"needle\r\nnext\xff\r\n"
    (project / "mixed").write_bytes(data)
    result = GREP.execute({"pattern": "needle", "path": "mixed", "context": 1}, ctx(project))
    assert result.as_text().splitlines() == ["mixed-4096-pre", "mixed:4097:needle", "mixed-4098-next�"]


@pytest.mark.parametrize("raw,pattern,options,expected", [
    ("K".encode(), "k", {"ignore_case": True}, 1),
    ("中文".encode(), r"^\w+$", {"multiline": True}, 1),
    (b"a\nb", r"a\nb", {}, 0),
    (b"a\r\nb", "a\r\nb", {"fixed_strings": True}, 0),
    (b"\xff", "�", {"fixed_strings": True}, 1),
    (b"", "", {"fixed_strings": True}, 0),
])
def test_grep_modes_agree_on_text_matches(project, raw, pattern, options, expected):
    path = project / "sample.txt"
    path.write_bytes(raw)
    for mode in ("content", "count", "files"):
        args = {"path": path.name, "pattern": pattern, "mode": mode, **options}
        result = GREP.execute(args, ctx(project))
        assert not result.is_error, result.as_text()
        key = "files" if mode == "files" else "matches"
        assert result.details[key] == expected, mode


def test_multiline_grep_limit_bounds_match_memory(project):
    import tracemalloc

    from virgo.tools.fs import MAX_GREP_FILE_BYTES

    path = project / "dense.txt"
    path.write_bytes(b"x" * (128 * 1024))
    tracemalloc.start()
    try:
        result = GREP.execute({"path": path.name, "pattern": ".", "multiline": True, "limit": 1}, ctx(project))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert not result.is_error and result.details["matches"] == 1
    # Include the Broker's bounded read buffer in the whole-call measurement.
    assert peak < MAX_GREP_FILE_BYTES + 2 * 1024 * 1024


def test_glob_patterns_respect_path_segments(project):
    for name in ("main.py", "src/top.py", "src/pkg/a.py", "src/pkg/sub/c.py", "src/pkg/notes.md", "docs/a.py"):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("value = 1\n")

    def found(pattern, **kw):
        out = GLOB.execute({"pattern": pattern, **kw}, ctx(project)).as_text()
        return set() if out == "(no matches)" else {Path(line).as_posix() for line in out.splitlines()}

    nested = {"src/top.py", "src/pkg/a.py", "src/pkg/sub/c.py"}
    assert found("src/**/*.py") == nested  # `**/` also matches no directory at all
    assert found("src/*.py") == {"src/top.py"}  # `*` does not cross a directory boundary
    assert found("src/*/*.py") == {"src/pkg/a.py"}
    assert found("**/*.py") == found("*.py") == nested | {"main.py", "docs/a.py"}
    assert found("**/pkg/*.py") == {"src/pkg/a.py"}
    assert found("src/**") == nested | {"src/pkg/notes.md"}
    assert found("**/*.py", path="src/pkg") == {"src/pkg/a.py", "src/pkg/sub/c.py"}
    assert found("src/*.md") == set()

    def searched(glob):
        out = GREP.execute({"pattern": "value", "glob": glob}, ctx(project)).as_text()
        return {Path(line.split(":", 1)[0]).as_posix() for line in out.splitlines()}

    assert searched("**/*.py") == nested | {"main.py", "docs/a.py"}  # root-level files were skipped
    assert searched("src/**/*.py") == nested
    assert searched("src/*.py") == {"src/top.py"}
    assert searched("*.md") == {"src/pkg/notes.md"}


@pytest.mark.parametrize("tool", [GLOB, GREP], ids=["glob", "grep"])
def test_glob_and_grep_respect_gitignore_and_include_ignored(project, tool):
    visible = {"keep.py", "important.log", "sub/root_only.txt", "sub/local_keep.py"}
    ignored = {"debug.log", "root_only.txt", "sub/local_skip.py", "generated/out.py",
               "docs/a.tmp", "docs/nested/b.tmp", "excluded.txt", "dist/bundle.js"}
    rules = {
        ".git/info/exclude": "excluded.txt\n",
        ".gitignore": "# comment\n*.log\n!important.log\n/root_only.txt\ngenerated/\ndocs/**/*.tmp\n",
        "sub/.gitignore": "local_skip.py\n",
    }
    for rel in sorted(visible | ignored | rules.keys() | {".git/config"}):
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rules.get(rel, "needle\n"))

    def paths(**options):
        args = {"pattern": "**/*"} if tool is GLOB else {"pattern": "needle", "mode": "files"}
        result = tool.execute({**args, **options}, ctx(project))
        assert not result.is_error
        return {Path(line).as_posix() for line in result.as_text().splitlines()}

    defaults = paths()
    assert visible <= defaults and ignored.isdisjoint(defaults) and ".git/config" not in defaults
    if tool is GREP:
        assert defaults == visible
        direct = GREP.execute({"pattern": "needle", "path": "debug.log"}, ctx(project))
        assert direct.as_text() == "debug.log:1:needle"
    sub = paths(path="sub")
    assert {"sub/root_only.txt", "sub/local_keep.py"} <= sub and "sub/local_skip.py" not in sub
    expanded = paths(include_ignored=True)
    assert ignored <= expanded and ".git/config" not in expanded


@pytest.mark.parametrize("mode", ["content", "files", "count"])
@pytest.mark.parametrize("pattern", ["present", "absent"])
def test_grep_skips_files_above_size_limit(project, mode, pattern):
    (project / "small.txt").write_text("present")
    with (project / "large.log").open("wb") as stream:
        stream.write(b"present\n" * (5 * 1024 * 1024 // 8 + 1))
    result = GREP.execute({"pattern": pattern, "mode": mode}, ctx(project))
    assert not result.is_error
    assert "large.log" not in result.as_text()
    direct = GREP.execute({"path": "large.log", "pattern": pattern, "mode": mode}, ctx(project))
    assert direct.is_error and "5 MiB" in direct.as_text()
    assert ("small.txt" if pattern == "present" else "(no matches)") in result.as_text()


def test_grep_modes_and_fixed_strings(project):
    (project / "a.py").write_text("foo(bar[0])\nfoo(bar[0]) + 1\nother\n")
    (project / "b.py").write_text("foo(bar[0])\n")
    (project / "c.py").write_text("foo_regex_only\n")

    # fixed_strings=True matches regex metacharacters literally.
    lit = GREP.execute({"pattern": "foo(bar[0])", "fixed_strings": True, "mode": "files"}, ctx(project))
    assert not lit.is_error
    assert [Path(p).as_posix() for p in lit.as_text().splitlines()] == ["a.py", "b.py"]
    assert lit.details == {"files": 2, "mode": "files"}

    # mode="count" reports per-file match line counts and total in details.
    counted = GREP.execute({"pattern": "foo(bar[0])", "fixed_strings": True, "mode": "count"}, ctx(project))
    assert not counted.is_error
    assert counted.as_text().splitlines() == ["a.py:2", "b.py:1"]
    assert counted.details == {"files": 2, "matches": 3, "mode": "count"}

    # limit in files/count mode caps files and puts the continuation first.
    limited = GREP.execute({"pattern": "foo", "mode": "files", "limit": 2}, ctx(project))
    lines = limited.as_text().splitlines()
    assert lines == ["a.py", "b.py"]

    # Invalid mode returns a clear error.
    bad = GREP.execute({"pattern": "foo", "mode": "bogus"}, ctx(project))
    assert bad.is_error and "Invalid grep mode" in bad.as_text()


def test_gitignore_rule_edge_cases():
    from virgo._gitignore import matches_scopes, parse_gitignore

    base = Path("/repo")
    rules = parse_gitignore(
        "\\#literal-hash\n"
        "\\!literal-bang\n"
        "trailing\\ \n"
        "a/**/b\n"
        "cache/**\n"
        "*.[oa]\n"
        "![z].o\n"
    )
    scopes = [(base, rules)]
    assert matches_scopes(base / "#literal-hash", False, scopes)
    assert matches_scopes(base / "!literal-bang", False, scopes)
    assert matches_scopes(base / "trailing ", False, scopes)
    assert not matches_scopes(base / "trailing", False, scopes)
    assert matches_scopes(base / "a/b", False, scopes)
    assert matches_scopes(base / "a/x/y/b", False, scopes)
    assert matches_scopes(base / "cache/item.bin", False, scopes)
    assert not matches_scopes(base / "cache", True, scopes)
    assert matches_scopes(base / "x.o", False, scopes)
    assert matches_scopes(base / "x.a", False, scopes)
    assert not matches_scopes(base / "z.o", False, scopes)


def test_gitignore_anchored_wildcards_bom_and_posix_classes():
    from virgo._gitignore import matches_scopes, parse_gitignore

    base = Path("/repo")

    # Root-anchored wildcard must not cross directory separators.
    anchored_log = [(base, parse_gitignore("/*.log\n"))]
    assert matches_scopes(base / "app.log", False, anchored_log)
    assert not matches_scopes(base / "sub/app.log", False, anchored_log)

    # Canonical whitelist pattern: ignore root entries except /src.
    whitelist = [(base, parse_gitignore("/*\n!/src\n"))]
    assert matches_scopes(base / "secret.txt", False, whitelist)
    assert matches_scopes(base / "other", True, whitelist)
    assert not matches_scopes(base / "src", True, whitelist)
    assert not matches_scopes(base / "src/main.py", False, whitelist)

    # Single-level wildcard directory segment must not match deeper paths.
    one_level = [(base, parse_gitignore("*/foo.txt\n"))]
    assert matches_scopes(base / "a/foo.txt", False, one_level)
    assert not matches_scopes(base / "a/b/foo.txt", False, one_level)

    # Root-anchored negation un-ignores only root matches, not nested files.
    neg_root = [(base, parse_gitignore("*.log\n!/*.log\n"))]
    assert not matches_scopes(base / "root.log", False, neg_root)
    assert matches_scopes(base / "sub/nested.log", False, neg_root)

    # Leading UTF-8 BOM must not corrupt rule 1.
    bom_rules = [(base, parse_gitignore("\ufeff*.log\n"))]
    assert matches_scopes(base / "debug.log", False, bom_rules)

    # POSIX character classes must parse accurately.
    posix_class = [(base, parse_gitignore("[[:digit:]].txt\n"))]
    assert matches_scopes(base / "7.txt", False, posix_class)
    assert not matches_scopes(base / "a.txt", False, posix_class)

    # Nested .gitignore negation overrides an ancestor ignore rule.
    nested_scopes = [
        (base, parse_gitignore("*.log\n")),
        (base / "sub", parse_gitignore("!keep.log\n")),
    ]
    assert not matches_scopes(base / "sub/keep.log", False, nested_scopes)
    assert matches_scopes(base / "sub/drop.log", False, nested_scopes)


@pytest.mark.parametrize(("pattern", "ignored", "visible"), [
    ("[[:cntrl:]].txt", ("\x1f.txt", "\x7f.txt"), ("7.txt", "x.txt")),
    ("[[:space:]].txt", (" .txt", "\t.txt", "\n.txt"), ("t.txt", "r.txt")),
    ("[[:punct:][:digit:]].txt", ("].txt", "[.txt", "\\.txt", "-.txt", "7.txt"), ("x.txt",)),
    (r"/[\][:digit:]][[:blank:]].txt", ("] .txt", "7\t.txt"), ("]t.txt", "a .txt")),
    ("/a[[:graph:]]b", ("a!b", "a7b"), ("a/b", "a b")),
    ("/a[![:digit:]]b", ("axb",), ("a/b", "a7b")),
])
def test_gitignore_posix_classes_match_only_filename_characters(pattern, ignored, visible):
    from virgo._gitignore import matches_scopes, parse_gitignore

    base = PurePosixPath("/repo")
    scopes = [(base, parse_gitignore(pattern))]
    assert [name for name in (*ignored, *visible) if matches_scopes(base / name, False, scopes)] == list(ignored)


def test_gitignore_matches_git_for_nested_scopes_info_exclude_and_parent_pruning(tmp_path):
    """Differential check against ``git check-ignore`` and ``git status`` across scopes."""
    import shutil

    from virgo._gitignore import load_ancestor_scopes, matches_scopes
    from virgo.execution_policy import HOST_MODE
    from virgo.file_access import walk_files

    git = shutil.which("git")
    if git is None:
        pytest.skip("git is unavailable on this host")

    git_env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    subprocess.run([git, "init", "-q"], cwd=tmp_path, env=git_env, check=True)
    # .git/info/exclude is lower precedence than .gitignore in both directions.
    (tmp_path / ".git" / "info" / "exclude").write_text(
        "from_exclude.txt\n!negated_in_exclude.txt\n*.trace\n",
        encoding="utf-8",
    )
    (tmp_path / ".gitignore").write_text(
        "!from_exclude.txt\n"
        "negated_in_exclude.txt\n"
        "/*.log\n"
        "*/foo.txt\n"
        "[[:alpha:]].alp\n"
        "[[:punct:]].pun\n"
        "*.tmp\n"
        "!included/\n"
        "/q[!0-9]r\n"
        "tabbed\t\n"
        "excluded_dir/\n"
        "!excluded_dir/child.txt\n"
        "cache/**\n"
        "!cache/keep.txt\n",
        encoding="utf-8",
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".gitignore").write_text("!keep.tmp\nlocal.dat\n", encoding="utf-8")

    files = [
        "from_exclude.txt",
        "negated_in_exclude.txt",
        "root.log",
        "sub/nested.log",
        "a/foo.txt",
        "a/b/foo.txt",
        "a.alp",
        "7.alp",
        "!.pun",
        "a.pun",
        "sub/keep.tmp",
        "sub/drop.tmp",
        "sub/local.dat",
        "included/app.trace",
        "q/r",
        "q-r",
        "tabbed",
        "local.dat",
        "excluded_dir/child.txt",
        "cache/drop.txt",
        "cache/keep.txt",
    ]
    if os.name == "posix":
        files.append("tabbed\t")
    for rel in files:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")

    def reader(path: Path) -> bytes | None:
        return path.read_bytes() if path.is_file() else None

    # Compare file-level matches against git check-ignore (excluding child under pruned parent).
    for rel in files:
        if rel == "excluded_dir/child.txt":
            continue
        target = tmp_path / rel
        git_ignored = (
            subprocess.run(
                [git, "check-ignore", "-q", "--no-index", "--", rel],
                cwd=tmp_path,
                env=git_env,
            ).returncode
            == 0
        )
        scopes = load_ancestor_scopes(target.parent, reader, stop_root=tmp_path)
        assert matches_scopes(target, False, scopes) == git_ignored, rel

    # Compare full tree traversal (including parent-dir pruning preventing child re-include)
    # against ``git status --ignored --porcelain -uall``.
    status = subprocess.run(
        [git, "-c", "core.quotepath=false", "status", "--ignored", "--porcelain", "-z", "-uall"],
        cwd=tmp_path,
        env=git_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    git_visible = {
        line[3:]
        for line in status.split("\0")
        if line.startswith("?? ") and not line[3:].endswith(".gitignore")
    }
    walked = {
        path.relative_to(tmp_path).as_posix()
        for path, _ in walk_files(tmp_path, HOST_MODE.policy, {".git"}, respect_gitignore=True)
        if path.name != ".gitignore"
    }
    assert walked == git_visible
    assert "excluded_dir/child.txt" not in walked
    assert "cache/keep.txt" in walked
    assert "from_exclude.txt" in walked
    assert "negated_in_exclude.txt" not in walked


def test_glob_match_no_exponential_backtracking_and_walk_limit(tmp_path):
    """Consecutive ** segments finish instantly and walk_files enforces max_files."""
    from virgo.execution_policy import HOST_MODE
    from virgo.file_access import walk_files

    deep_path = "/".join(["a"] * 25) + "/x.txt"
    evil_pattern = "/".join(["**"] * 20) + "/y.txt"
    started = time.monotonic()
    assert glob_match(deep_path, evil_pattern) is False
    assert time.monotonic() - started < 0.2
    assert glob_match("a/b/c/test.py", "**/**/**/*.py") is True

    for i in range(15):
        (tmp_path / f"f{i}.txt").write_text("x")
    found = list(walk_files(tmp_path, HOST_MODE.policy, set(), max_files=5))
    assert len(found) == 5


def test_grep_reports_files_that_could_not_be_read(project, monkeypatch):
    (project / "gone").write_text("needle")
    access = HostContext(project)

    def disappeared(*args, **kwargs):
        raise FileNotFoundError("vanished after listing")

    monkeypatch.setattr("virgo.tools.fs.search.shutil.which", lambda _: None)
    monkeypatch.setattr(type(access), "read_bytes", disappeared)
    result = GREP.execute({"pattern": "needle"}, ctx(project), access=access)
    assert "no matches" in result.as_text()
    assert "could not be read: 1" in result.as_text()


def test_glob_brace_expansion_root_only_depth_limit_type_and_cancel(project):
    for rel in ("root.py", "root.md", "src/a.ts", "src/b.tsx", "src/deep/c.py", "empty_dir/"):
        p = project / rel
        if rel.endswith("/"):
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n")

    assert glob_match("src/a.ts", "**/*.{ts,tsx}")
    assert glob_match("src/b.tsx", "**/*.{ts,tsx}")
    assert glob_match("root.py", "./*.py")
    assert not glob_match("src/deep/c.py", "./*.py")
    assert glob_match("src/a.ts", "./src/*.ts")
    assert glob_match("src/a.ts", "src\\*.ts")

    def found(**kwargs):
        res = GLOB.execute(kwargs, ctx(project))
        assert not res.is_error, res.as_text()
        return [Path(line).as_posix() for line in res.as_text().splitlines() if not line.startswith("...")]

    assert set(found(pattern="**/*.{ts,tsx}")) == {"src/a.ts", "src/b.tsx"}
    assert set(found(pattern="./*.py")) == {"root.py"}
    assert set(found(pattern="*", max_depth=1)) == {"root.py", "root.md"}
    limited = GLOB.execute({"pattern": "**/*", "limit": 2}, ctx(project))
    assert not limited.is_error and len(limited.as_text().splitlines()) == 3 and "more" in limited.as_text()

    dirs_res = GLOB.execute({"pattern": "**/*", "type": "directories"}, ctx(project))
    assert not dirs_res.is_error
    dirs = set(dirs_res.as_text().splitlines())
    assert "empty_dir/" in dirs and "src/" in dirs and "root.py" not in dirs

    cancelled_ctx = ctx(project)
    cancelled_ctx.signal.set()
    cancelled = GLOB.execute({"pattern": "**/*"}, cancelled_ctx)
    assert cancelled.is_error and cancelled.details.get("cancelled") is True


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_grep_multiline_glob_offset_separators_byte_budget_and_cancel(project, newline):
    (project / "app.py").write_text("def foo(\n    x,\n    y,\n):\n    return x\n\nline7\nline8\nline9\ndef bar():\n    return 0\n", newline=newline)
    (project / "app_test.py").write_text("def foo(\n    x,\n):\n    return x\n")
    (project / "notes.md").write_text("def foo(\n    doc,\n):\n    pass\n")

    ml = GREP.execute({"pattern": r"def foo\(\r?\n\s+x,", "multiline": True, "glob": "app.py"}, ctx(project))
    assert not ml.is_error, ml.as_text()
    assert "app.py:1:" in ml.as_text() and "app_test.py" not in ml.as_text()

    # Brace glob
    scoped = GREP.execute({"pattern": "def foo", "glob": "{app.py,notes.md}", "mode": "files"}, ctx(project))
    assert not scoped.is_error
    assert set(scoped.as_text().splitlines()) == {"app.py", "notes.md"}

    # Context separator between disjoint hunks in same file
    sep = GREP.execute({"pattern": "return", "path": "app.py", "context": 1}, ctx(project))
    assert not sep.is_error and "--" in sep.as_text().splitlines()

    # Pagination offset
    (project / "paged.txt").write_text("hit 1\nhit 2\nhit 3\nhit 4\n")
    page2 = GREP.execute({"pattern": "hit", "path": "paged.txt", "offset": 2, "limit": 2}, ctx(project))
    assert not page2.is_error
    assert page2.as_text().splitlines() == ["paged.txt:3:hit 3", "paged.txt:4:hit 4"]

    # Cancellation
    cancelled_ctx = ctx(project)
    cancelled_ctx.signal.set()
    cancelled = GREP.execute({"pattern": "def"}, cancelled_ctx)
    assert cancelled.is_error and cancelled.details.get("cancelled") is True


def test_edit_rejects_invalid_utf8(project):
    (project / "bad").write_bytes(b"caf\xe9")
    result = EDIT.execute({"path": "bad", "old_string": "caf", "new_string": "first"}, ctx(project))
    assert result.is_error and "utf-8" in result.as_text().lower()


def test_read_tail_counts_same_text_lines_as_forward_read(project):
    path = project / "record.txt"
    path.write_bytes((b"value\r\nnote\n" * 7000) + b"final\n")
    tail = READ.execute({"path": path.name, "tail": True, "limit": 1}, ctx(project))
    assert tail.as_text().startswith("14001|final\n")
    forward = READ.execute({"path": path.name, "offset": 14001}, ctx(project))
    assert forward.as_text() == "14001|final"


def test_native_read_pages_reconstruct_model_visible_rows(make_session, project):
    from virgo.ai.providers.openai import convert_messages

    from tests.support.harness import run_tool

    rows = [f"row-{i}界" for i in range(5000)]
    (project / "rows").write_text("\n".join(rows))
    session = make_session()
    collected = []
    while len(collected) < len(rows):
        result = run_tool(session, "read page", "read", {"path": "rows", "offset": len(collected) + 1})
        text = convert_messages("", [result])[0]["content"]
        body, _, footer = text.partition("\n[Showing ")
        collected.extend(line.split("|", 1)[1] for line in body.splitlines())
        if footer:
            assert f"offset={len(collected) + 1}" in footer
    assert collected == rows


@pytest.mark.parametrize(("tool", "extra"), [
    ("read", {}), ("edit", {"old_string": "ok", "new_string": "new"}), ("glob", {"pattern": "*"}),
])
def test_file_component_used_as_directory_is_an_ordinary_path_error(broker_session, tool, extra):
    from tests.support.harness import run_tool

    session = broker_session(approval="never")
    path = session.cwd / "regular.txt"
    path.write_text("ok")
    result = run_tool(session, "use a file as a directory", tool, {"path": "regular.txt/child", **extra})
    assert result.is_error and "regular.txt" in result.text()
    assert result.details.get("status") != "resource_denied" and "error" not in result.details
    if os.name == "posix":
        assert "directory" in result.text().lower()
    assert path.read_text() == "ok" and not session.ui.questions


@pytest.mark.parametrize(("tool", "extra", "syscall"), [
    ("read", {}, "open"), ("edit", {"old_string": "ok", "new_string": "new"}, "replace"),
    ("glob", {"pattern": "*"}, "stat"),
])
def test_filesystem_access_errors_are_reported_inline(broker_session, monkeypatch, tool, extra, syscall):
    from tests.support.harness import run_tool

    session = broker_session(approval="never")
    target = session.cwd / "target"
    if tool == "glob":
        target.mkdir()
    else:
        target.write_text("ok")
    original = getattr(os, syscall)

    def denied(*args, **kwargs):
        if args[1 if syscall == "replace" else 0] == target:
            raise PermissionError(errno.EACCES, "Filesystem permission denied", str(target))
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, syscall, denied)
        result = run_tool(session, "try the file tool", tool, {"path": target.name, **extra})
    assert result.is_error and "Filesystem permission denied" in result.text()
    assert result.details.get("status") != "resource_denied" and "error" not in result.details
    assert not session.ui.questions
    if target.is_file():
        assert target.read_text() == "ok"


@pytest.mark.parametrize("exception", [OSError(errno.ENAMETOOLONG, "Cannot resolve file path"), RuntimeError("Symlink loop")])
def test_unresolvable_file_path_stops_before_dispatch(broker_session, monkeypatch, exception):
    from tests.support.harness import run_tool

    session = broker_session(approval="never")
    target = session.cwd / "note"
    target.write_text("ok")
    original = Path.resolve

    def fail_on_note(path, *args, **kwargs):
        if path == target:
            raise exception
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fail_on_note)
    result = run_tool(session, "read", "read", {"path": target.name})
    assert result.is_error and result.details["execution"]["started"] is False
    assert result.details.get("status") != "resource_denied" and "error" not in result.details
    assert str(exception) in result.text() and not session.ui.questions


@pytest.mark.parametrize("paging", [{"offset": 1}, {"limit": 2}, {"tail": True}, {"tail": False}])
def test_read_requires_whole_image_arguments(project, pixel_png, paging):
    page = READ.execute({"path": "pixel.png", **paging}, ctx(project))
    assert page.is_error and "image" in page.as_text().lower() and "path" in page.as_text().lower()
    assert len(page.content) == 1
    assert not READ.execute({"path": "pixel.png"}, ctx(project)).is_error


def test_read_reports_an_unresolvable_link_as_a_file_error(broker_session, monkeypatch):
    from tests.support.harness import run_tool

    session = broker_session(approval="never")
    target = session.cwd / "note"
    target.write_text("ok")
    original = os.open

    def loop(path, *args, **kwargs):
        if path == target:
            raise OSError(errno.ELOOP, "Too many symbolic links", str(target))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", loop)
    result = run_tool(session, "read", "read", {"path": target.name})
    assert result.is_error and "Too many symbolic links" in result.text()
    assert "error" not in result.details and result.details.get("status") != "resource_denied"


def _file_symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("Creating a file symlink requires Windows symlink privileges")
        raise


@pytest.mark.parametrize("entry", ["fifo", "external-link"])
@pytest.mark.parametrize("mode", ["content", "files", "count"])
def test_grep_pages_past_unreadable_entry(project, tmp_path, broker_session, entry, mode):
    from tests.support.harness import run_tool

    for name in ("a", "z"):
        (project / name).write_text("hit")
    if entry == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("Named filesystem FIFOs require POSIX")
        os.mkfifo(project / entry)
    else:
        target = tmp_path / "outside.txt"
        target.write_text("hit outside the workspace")
        _file_symlink(project / entry, target)

    session = broker_session()
    args = {"pattern": "hit", "mode": mode, "limit": 1}
    first = run_tool(session, "search", "grep", args)
    assert not first.is_error, first.text()
    suffix = {"content": ":1:hit", "files": "", "count": ":1"}[mode]
    assert first.text() == "a" + suffix
    last = run_tool(session, "continue", "grep", {**args, "offset": 1})
    assert not last.is_error and last.text() == "z" + suffix
    assert not session.ui.questions


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Named filesystem FIFOs require POSIX")
def test_grep_explicit_fifo_reports_unsupported_type(project, broker_session):
    from tests.support.harness import run_tool

    os.mkfifo(project / "pipe")
    result = run_tool(broker_session(), "search pipe", "grep", {"pattern": "hit", "path": "pipe"})
    assert result.is_error, result.text()
    assert "regular file" in result.text() and "pipe" in result.text()
    assert result.details.get("status") != "resource_denied"


def test_grep_explicit_external_link_requires_approval(project, tmp_path, broker_session):
    from tests.support.harness import run_tool

    target = tmp_path / "outside.txt"
    target.write_text("hit outside the workspace")
    _file_symlink(project / "link", target)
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
    import shutil

    from tests.support.harness import run_tool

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
