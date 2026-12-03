"""File tools: read paging, write, edit matching, glob and grep."""

from __future__ import annotations

import errno
import os
import re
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
from virgo.output_store import OutputStore
from virgo.tools import EDIT, GLOB, GREP, READ, WRITE
from virgo.tools.fs import _prepare_edit, glob_match, make_file_tool
from virgo.tools.output import MAX_LINES, make_read_output_tool, save_output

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


@pytest.mark.parametrize("source", ["file", "saved"])
@pytest.mark.parametrize("context,limit,expected", [
    (0, 3, ["2:hit A", "4:hit B", "8:hit C"]),
    (1, 3, ["1-before", "2:hit A", "3-shared", "4:hit B", "5-after", "7-near", "8:hit C"]),
    (1, 1, ["1-before", "2:hit A", "3-shared"]),
], ids=["matches-only", "overlapping-and-disjoint", "match-limit"])
def test_search_emits_each_context_row_once(project, source, context, limit, expected):
    payload = "before\nhit A\nshared\nhit B\nafter\nomitted\nnear\nhit C"
    args = {"pattern": "hit", "context": context}
    if source == "file":
        (project / "rows").write_text(payload, encoding="utf-8")
        result = GREP.execute({**args, "path": "rows", "limit": limit}, ctx(project))
        rows = [line[5:] for line in result.as_text().splitlines() if line.startswith(("rows:", "rows-"))]
    else:
        access = HostContext.unrestricted(project, outputs=OutputStore(project / "records"))
        record = save_output(payload, project, "search", execution_context=access)
        read = make_read_output_tool(lambda _: access)
        result = read.execute({**args, "output_id": record.id, "max_matches": limit}, ctx(project))
        lines = result.as_text().splitlines()
        rows = [line for line in lines if line[:1].isdigit()]
        assert lines.count("--") == int(context > 0 and limit > 1)
        assert result.details["next_line_offset"] == (4 if limit == 1 else None)
    assert not result.is_error and result.details["matches"] == limit
    assert rows == expected


def test_edit_identifies_fallback_span_in_original_file(project):
    (project / "file").write_text('before\n“one”\ntwo\nafter\n')
    result = edit(project, "file", ("before", "first\nsecond"), ('"one"\ntwo', "changed"))
    assert (project / "file").read_text() == "first\nsecond\nchanged\nafter\n"
    assert "normalized" in result.as_text() and "2-3" in result.as_text()


def edit(cwd, path, *pairs):
    args = _prepare_edit({"path": path, "edits": [{"old_text": o, "new_text": n} for o, n in pairs]})
    return EDIT.execute(args, ctx(cwd))


def test_read_pages_large_files(project):
    f = project / "big.txt"
    f.write_text("".join(f"line {i}\n" for i in range(1, MAX_LINES + 501)), newline="\n")
    r = READ.execute({"path": "big.txt"}, ctx(project))
    assert r.as_text().startswith("1|line 1\n2|line 2\n")
    assert f"Use offset={MAX_LINES + 1}" in r.as_text()
    r2 = READ.execute({"path": "big.txt", "offset": MAX_LINES + 1, "limit": 3}, ctx(project))
    assert r2.as_text().startswith(f"{MAX_LINES + 1}|line {MAX_LINES + 1}\n")
    assert READ.execute({"path": "missing.txt"}, ctx(project)).is_error


def test_read_early_pages_stop_before_the_rest_of_the_file(project, monkeypatch):
    from contextlib import contextmanager

    path = project / "large.log"
    path.write_bytes(b"x\n" * (4 * 1024 * 1024))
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
    assert result.as_text() == "180000|行🚀\r\n180001|last"
    assert result.details["total"] == 180_001
    assert peak < 8 * 1024 * 1024


def test_read_first_line_near_budget_with_following_lines_never_exceeds_max_bytes(project):
    from virgo.tools.output import MAX_BYTES

    f = project / "near_limit.txt"
    f.write_text(("a" * (MAX_BYTES - 4)) + "\nsecond line\n", newline="\n")
    result = READ.execute({"path": "near_limit.txt"}, ctx(project))
    assert len(result.as_text().encode("utf-8")) <= MAX_BYTES
    assert result.is_error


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
            for tool in ("write", "file_changes"):
                args = {"path": f"files/{tool}", "content": "payload"}
                if tool == "file_changes":
                    args = {"changes": [{"op": "create", **args}]}
                result = run_tool(session, "create file", tool, args)
                assert not result.is_error, result.text()
    """)
    subprocess.run([sys.executable, "-c", script, str(project)], cwd=REPO_ROOT,
                   umask=mask, check=True, timeout=30)
    modes = {path.name: f"{stat.S_IMODE(path.stat().st_mode):04o}" for path in parent.iterdir()}
    assert modes == {"write": expected, "file_changes": expected}
    assert all(path.read_bytes() == b"payload" for path in parent.iterdir())


def test_write_preserves_existing_file_mode(project):
    if os.name == "nt":
        pytest.skip("POSIX file modes are not available on Windows")
    target = project / "script.sh"
    target.write_text("#!/bin/sh\n")
    target.chmod(0o755)
    assert not WRITE.execute({"path": "script.sh", "content": "echo ok\n"}, ctx(project)).is_error
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_edit_unique_multi_and_errors(project):
    f = project / "m.py"
    f.write_text("a = 1\nb = 2\nc = 3\na = 1\n")
    assert "2 places" in edit(project, "m.py", ("a = 1", "a = 9")).as_text()
    r = edit(project, "m.py", ("b = 2", "b = 3"), ("c = 3\na = 1", "c = 4\na = 1"))
    assert not r.is_error, r.as_text()
    assert f.read_text() == "a = 1\nb = 3\nc = 4\na = 1\n"
    assert "not found" in edit(project, "m.py", ("zzz", "y")).as_text()
    assert "overlap" in edit(project, "m.py", ("b = 3\nc", "x"), ("c = 4", "y")).as_text()


def test_edit_tolerates_quotes_whitespace_and_keeps_crlf(project):
    f = project / "q.txt"
    f.write_bytes("say “hello”   \r\nnext\r\n".encode())
    r = edit(project, "q.txt", ('say "hello"\nnext', "say hi\nnext"))
    assert not r.is_error, r.as_text()
    assert f.read_bytes() == b"say hi\r\nnext\r\n"


def test_edit_whitespace_match_consumes_the_newline_old_text_ends_with(project):
    f = project / "geo.py"
    f.write_text("import os\n\ndef area(w, h):   \n    return w * h\n\ndef main():\n    pass\n")
    # The model dropped the trailing spaces, so only the whitespace-tolerant match applies.
    r = edit(project, "geo.py", ("def area(w, h):\n    return w * h\n", "def rect_area(w, h):\n    return w * h\n"))
    assert not r.is_error, r.as_text()
    assert f.read_text() == "import os\n\ndef rect_area(w, h):\n    return w * h\n\ndef main():\n    pass\n"
    # Without a trailing newline in old_text the line ending is left alone, also at the end of a file.
    assert not edit(project, "geo.py", ("def main():\n    pass  ", "def main():\n    return 0")).is_error
    assert f.read_text().endswith("\ndef main():\n    return 0\n")
    f.write_text("a = 1  \nb = 2")
    assert not edit(project, "geo.py", ("a = 1\nb = 2\n", "a = 3\n")).is_error
    assert f.read_text() == "a = 3\n"


def test_edit_accepts_legacy_argument_shape(project):
    (project / "x.txt").write_text("foo\n")
    args = _prepare_edit({"path": "x.txt", "oldText": "foo", "newText": "bar"})
    assert not EDIT.execute(args, ctx(project)).is_error
    assert (project / "x.txt").read_text() == "bar\n"


def test_edit_preserves_unmatched_bytes_in_mixed_newlines(project):
    path = project / "mixed"
    path.write_bytes("\ufeffstart\r\nkeep\n“old”\r\nLF\nend".encode())
    result = edit(project, path.name, ("LF", "one\ntwo"), ('"old"', "a\nb"))
    assert not result.is_error, result.as_text()
    assert path.read_bytes() == "\ufeffstart\r\nkeep\na\r\nb\r\none\ntwo\nend".encode()


@pytest.mark.parametrize("tool,options", [
    (GLOB, {}), (GREP, {"mode": "content"}), (GREP, {"mode": "files"}), (GREP, {"mode": "count"}),
], ids=["glob", "grep-content", "grep-files", "grep-count"])
def test_directory_search_reports_incomplete_scan_only_with_unvisited_files(project, monkeypatch, tool, options):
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
    assert str(Path("src/a.py")) in g and "skip.py" not in g
    out = GREP.execute({"pattern": "hello", "glob": "*.py"}, ctx(project)).as_text()
    assert out == f"{Path('src/a.py')}:1:def hello():"
    assert (
        "b.txt:1:hello world"
        in GREP.execute({"pattern": "HELLO", "ignore_case": True}, ctx(project)).as_text()
    )


def test_grep_context_crosses_chunk_and_unicode_line_boundaries(project):
    data = b"pad\n" * 4095 + b"pre\r\n" + "needle\u2028next".encode() + b"\xff\r\n"
    (project / "mixed").write_bytes(data)
    result = GREP.execute({"pattern": "needle", "path": "mixed", "context": 1}, ctx(project))
    assert result.as_text().splitlines() == ["mixed-4096-pre", "mixed:4097:needle", "mixed-4098-next�"]


@pytest.mark.parametrize("raw,pattern,options,expected", [
    ("K".encode(), "k", {"ignore_case": True}, 1),
    ("中文".encode(), r"^\w+$", {"multiline": True}, 1),
    (b"a\nb", r"a\nb", {}, 0),
    ("a\u2028b".encode(), "a\u2028b", {"fixed_strings": True}, 0),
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
def test_grep_discloses_large_files_skipped(project, mode, pattern):
    (project / "small.txt").write_text("present")
    with (project / "large.log").open("wb") as stream:
        stream.truncate(5 * 1024 * 1024 + 1)
    result = GREP.execute({"pattern": pattern, "mode": mode}, ctx(project))
    assert not result.is_error
    assert "Files skipped for size (over 5 MiB): 1" in result.as_text()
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
    assert "offset=2" in lines[0] and lines[1:] == ["a.py", "b.py"]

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

    monkeypatch.setattr(type(access), "open_read", disappeared)
    result = GREP.execute({"pattern": "needle"}, ctx(project), access=access)
    assert "no matches" in result.as_text()
    assert "could not be read: 1" in result.as_text()


def test_ambiguous_edit_reports_candidate_lines_and_preserves_file(project):
    path = project / "choices.txt"
    content = "heading\ntarget\nother\ntarget\n"
    path.write_text(content)
    result = EDIT.execute({"path": path.name, "edits": [{"old_text": "target", "new_text": "replacement"}]}, ctx(project))
    assert result.is_error and "lines: 2, 4" in result.as_text()
    assert path.read_text() == content


def test_ordered_file_changes_and_partial_receipt(project):
    from virgo.tools.file_changes import FILE_CHANGES

    (project / "old").write_bytes(b"hello\r\n")
    changes = [{"op": "move", "path": "old", "destination": "new"},
               {"op": "edit", "path": "new", "edits": [{"old_text": "hello", "new_text": "world"}]},
               {"op": "create", "path": "obsolete", "content": "delete me"},
               {"op": "delete", "path": "obsolete"},
               {"op": "create", "path": "new", "content": "must not overwrite"}]
    res = FILE_CHANGES.execute({"changes": changes}, ctx(project))
    assert res.is_error and [x["op"] for x in res.details["applied"]] == ["move", "edit", "create", "delete"]
    assert (project / "new").read_bytes() == b"world\r\n"
    assert not (project / "old").exists() and not (project / "obsolete").exists()


def test_file_changes_denied_destination_prevents_earlier_create(project):
    from virgo.tools.file_changes import FILE_CHANGES

    policy = file_policy(project, write_paths=[project])
    tool = make_file_tool(FILE_CHANGES, lambda _: policy)
    res = tool.execute({"changes": [{"op": "create", "path": "local", "content": "example"},
                                    {"op": "move", "path": "local", "destination": "../outside"}]}, ctx(project))
    assert res.is_error and res.details["status"] == "resource_denied"
    assert not (project / "local").exists()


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
def test_grep_multiline_exclude_offset_separators_byte_budget_and_cancel(project, newline):
    (project / "app.py").write_text("def foo(\n    x,\n    y,\n):\n    return x\n\nline7\nline8\nline9\ndef bar():\n    return 0\n", newline=newline)
    (project / "app_test.py").write_text("def foo(\n    x,\n):\n    return x\n")
    (project / "notes.md").write_text("def foo(\n    doc,\n):\n    pass\n")

    ml = GREP.execute({"pattern": r"def foo\(\r?\n\s+x,", "multiline": True, "exclude_glob": "*_test.py"}, ctx(project))
    assert not ml.is_error, ml.as_text()
    assert "app.py:1:" in ml.as_text() and "app_test.py" not in ml.as_text()

    # Brace glob + exclude_glob
    scoped = GREP.execute({"pattern": "def foo", "glob": "*.{py,md}", "exclude_glob": "*_test.py", "mode": "files"}, ctx(project))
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


def test_edit_replace_all_and_invalid_utf8(project):
    p = project / "multi.py"
    p.write_text("x = old_name\ny = old_name + old_name\n")
    res = EDIT.execute(
        {"path": p.name, "edits": [{"old_text": "old_name", "new_text": "new_name", "replace_all": True}]},
        ctx(project),
    )
    assert not res.is_error, res.as_text()
    assert p.read_text() == "x = new_name\ny = new_name + new_name\n"

    bad = project / "latin1.txt"
    bad.write_bytes(b"caf\xe9\n")
    err = EDIT.execute(
        {"path": bad.name, "edits": [{"old_text": "caf", "new_text": "tea"}]},
        ctx(project),
    )
    assert err.is_error and "utf-8" in err.as_text().lower()


def test_read_tail_counts_same_text_lines_as_forward_read(project):
    path = project / "record.txt"
    path.write_bytes(("value\rnote\u2028" * 7000 + "final\n").encode())
    tail = READ.execute({"path": path.name, "tail": True, "limit": 1}, ctx(project))
    assert tail.as_text().startswith("14001|final\n")
    forward = READ.execute({"path": path.name, "offset": 14001}, ctx(project))
    assert forward.as_text() == "14001|final\n"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_read_tail_and_byte_slice_for_long_lines(project, newline):
    from virgo.tools import PRESENT_FILE
    from virgo.tools.output import MAX_BYTES

    assert PRESENT_FILE.name == "present_file"

    f = project / "log.txt"
    f.write_text("".join(f"line {i}\n" for i in range(1, 501)), encoding="utf-8", newline=newline)
    tailed = READ.execute({"path": f.name, "tail": True, "limit": 3}, ctx(project))
    assert not tailed.is_error, tailed.as_text()
    assert tailed.as_text().startswith(f"498|line 498{newline}499|line 499{newline}500|line 500{newline}")
    assert READ.execute({"path": f.name, "tail": True, "offset": 10}, ctx(project)).is_error

    wide = project / "minified.json"
    payload = "界" * 30_000
    wide.write_text(payload, encoding="utf-8")
    assert len(payload.encode("utf-8")) > MAX_BYTES
    first = READ.execute({"path": wide.name, "byte_offset": 0, "byte_limit": 100}, ctx(project))
    assert not first.is_error, first.as_text()
    assert first.details["next_byte_offset"] is not None
    second = READ.execute({"path": wide.name, "byte_offset": first.details["next_byte_offset"], "byte_limit": 100}, ctx(project))
    assert not second.is_error
    assert first.details["byte_range"][1] == second.details["byte_range"][0]
    assert READ.execute({"path": wide.name, "byte_offset": 0, "offset": 1}, ctx(project)).is_error


@pytest.mark.parametrize("mode", [{}, {"tail": True}])
def test_long_line_error_gives_a_usable_native_read(project, mode):
    path = project / "wide log.txt"
    data = b"x" * 60_000 + b"END"
    path.write_bytes(data)
    failed = READ.execute({"path": path.name, **mode}, ctx(project))
    assert failed.is_error
    hint = failed.as_text()
    assert "read" in hint and path.name in hint
    page = re.search(r"byte_offset=(\d+).*?byte_limit=(\d+)", hint)
    assert page, hint
    start, size = map(int, page.groups())
    recovered = READ.execute({"path": path.name, "byte_offset": start, "byte_limit": size}, ctx(project))
    assert not recovered.is_error and recovered.as_text().startswith(data[start:start + size].decode())
    if mode:
        assert "END" in recovered.as_text()


@pytest.mark.parametrize("prefix", [
    b"A" * 30_000 + b"\n",
    "界".encode() * 30_000 + b"\r\n",
    b"a" * 8191 + b"\r\n",
    b"bad\xe2\x80" + "\u2028".encode(),
], ids=["lf", "utf8-crlf", "split-crlf", "malformed-prefix-unicode-break"])
def test_long_line_recovery_starts_at_requested_line(project, prefix):
    import re

    path = project / "wide.txt"
    path.write_bytes(prefix + b"line two:" + b"B" * 66_000)
    failed = READ.execute({"path": path.name, "offset": 2}, ctx(project))
    assert failed.is_error
    page = re.search(r"byte_offset=(\d+).*?byte_limit=(\d+)", failed.as_text())
    assert page, failed.as_text()
    start, limit = map(int, page.groups())
    assert start == len(prefix)
    recovered = READ.execute({"path": path.name, "byte_offset": start, "byte_limit": limit}, ctx(project))
    assert recovered.as_text().startswith("line two:")


@pytest.mark.parametrize("mode", ["lines", "bytes"])
def test_native_read_pages_reconstruct_model_visible_rows(make_session, project, mode):
    from virgo.ai.providers.openai import convert_messages

    from tests.support.harness import run_tool

    path = project / "rows.txt"
    source = "".join(f"row-{i}界\n" for i in range(5000))
    path.write_bytes(source.encode())
    session = make_session(extensions=False, refresh_models=False)
    args = {"path": path.name}
    if mode == "bytes":
        args["byte_offset"] = 0
    pages = []
    for _ in range(8):
        result = run_tool(session, "read file page", "read", args)
        text = convert_messages("", [result])[0]["content"]
        body, _, footer = text.partition("\n[Showing ")
        pages.append(body if mode == "bytes" else "".join(row.split("|", 1)[1] for row in body.splitlines(keepends=True)))
        if not footer:
            break
        match = re.search(r"Use (byte_offset|offset)=(\d+)", footer)
        assert match, footer
        args[match[1]] = int(match[2])
    assert "".join(pages) == source


@pytest.mark.parametrize("byte_limit", [1, 2, 3])
def test_small_byte_pages_preserve_complete_utf8(project, byte_limit):
    path = project / "text.txt"
    text = "é中😀a"
    path.write_bytes(text.encode())
    offset = 0
    pages = []
    while offset is not None:
        result = READ.execute({"path": path.name, "byte_offset": offset, "byte_limit": byte_limit}, ctx(project))
        assert not result.is_error
        page = result.as_text().splitlines()[0]
        end = offset + len(page.encode())
        assert result.details["byte_range"] == [offset, end] and end > offset
        offset = result.details["next_byte_offset"]
        assert offset == (end if end < len(text.encode()) else None)
        pages.append(page)
    assert "".join(pages) == text


@pytest.mark.parametrize(("tool", "extra"), [
    ("read", {}), ("edit", {"old_text": "ok", "new_text": "new"}), ("glob", {"pattern": "*"}),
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
    ("read", {}, "open"), ("edit", {"old_text": "ok", "new_text": "new"}, "replace"),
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


@pytest.mark.parametrize("paging", [{"offset": 1}, {"limit": 2}, {"tail": True}, {"byte_offset": 0}, {"byte_limit": 4}])
def test_read_requires_whole_image_arguments(project, pixel_png, paging):
    page = READ.execute({"path": "pixel.png", **paging}, ctx(project))
    assert page.is_error and "image" in page.as_text().lower() and "path" in page.as_text().lower()
    assert len(page.content) == 1
    assert not READ.execute({"path": "pixel.png", "tail": False}, ctx(project)).is_error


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
