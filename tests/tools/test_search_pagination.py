"""Model-visible glob results and grep continuation in all output modes."""

import re
import threading
from pathlib import Path

import pytest

from virgo.agent.types import ToolContext
from virgo.tools import GLOB, GREP
from virgo.tools.output import MAX_BYTES

from tests.support.harness import calls, run_tool


def test_grep_reports_explicit_binary_target_and_skips_in_directory(project):
    (project / "opaque").write_bytes(b"needle\x00tail")
    (project / "notes").write_text("needle")
    ctx = ToolContext("search", project, threading.Event())
    direct = GREP.execute({"path": "opaque", "pattern": "needle"}, ctx)
    assert direct.is_error and "binary" in direct.as_text().lower() and "opaque" in direct.as_text()
    mixed = GREP.execute({"pattern": "needle"}, ctx)
    assert not mixed.is_error and "notes:1:needle" in mixed.as_text()
    assert "binary" in mixed.as_text().lower() and mixed.details["skipped_binary"] == 1


def test_grep_reports_explicit_oversize_target_as_unsearched(project):
    with (project / "large.txt").open("wb") as f:
        f.truncate(5 * 1024 * 1024 + 1)
    res = GREP.execute({"path": "large.txt", "pattern": "needle"}, ToolContext("grep", project, threading.Event()))
    assert res.is_error and "large.txt" in res.as_text() and "5 MiB" in res.as_text()


@pytest.mark.parametrize("pattern", ["**", "**/**", "./**"])
def test_recursive_glob_includes_all_levels(project, pattern):
    (project / "sub" / "nested").mkdir(parents=True)
    files = [Path("root.txt"), Path("sub/child.txt"), Path("sub/nested/deep.txt")]
    for name in files:
        (project / name).touch()
    ctx = ToolContext("glob", project, threading.Event())
    result = GLOB.execute({"pattern": pattern, "type": "all"}, ctx)
    assert not result.is_error
    directories = [Path("sub"), Path("sub/nested")]
    assert set(result.as_text().splitlines()) == {str(path) for path in files} | {f"{path}/" for path in directories}


def test_multiline_content_pages_use_distinct_matching_lines(project):
    (project / "rows").write_text("hit hit hit\nhit fourth\n")
    ctx = ToolContext("search", project, threading.Event())
    args = {"path": "rows", "pattern": "hit", "multiline": True, "limit": 1}
    first = GREP.execute(args, ctx)
    assert "rows:1:hit hit hit" in first.as_text().splitlines()
    second = GREP.execute({**args, "offset": 1}, ctx)
    assert second.as_text().splitlines() == ["rows:2:hit fourth"]


@pytest.mark.parametrize("source, pattern, lines", [
    ("alpha", "$", ["rows:1:alpha"]),
    ("alpha\nbeta", "$", ["rows:1:alpha", "rows:2:beta"]),
    ("alpha\nbeta\n", "$", ["rows:1:alpha", "rows:2:beta"]),
    ("alpha\nbeta", r"\Z", ["rows:2:beta"]),
    ("alpha\nbeta\n", r"\Z", ["rows:2:beta"]),
    ("\n", r"\Z", ["rows:1:"]),
])
def test_multiline_zero_width_end_matches_last_real_line(project, source, pattern, lines):
    (project / "rows").write_bytes(source.encode())
    ctx = ToolContext("search", project, threading.Event())
    args = {"path": "rows", "pattern": pattern, "multiline": True}
    assert GREP.execute(args, ctx).as_text().splitlines() == lines


@pytest.mark.parametrize("mode", ["content", "count", "files"])
def test_multiline_zero_width_has_no_source_line_in_empty_file(project, mode):
    (project / "empty").touch()
    ctx = ToolContext("search", project, threading.Event())
    args = {"path": "empty", "pattern": "$", "multiline": True, "mode": mode}
    assert GREP.execute(args, ctx).as_text() == "(no matches)"


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_multiline_grep_keeps_match_visible_on_wide_line(project, newline):
    (project / "wide").write_bytes(b"q" * 610 + b"TARGET" + newline + b"END_OF_MATCH" + newline)
    ctx = ToolContext("search", project, threading.Event())
    result = GREP.execute({"path": "wide", "pattern": r"TARGET\r?\nEND_OF_MATCH", "multiline": True}, ctx)
    first, second = result.as_text().splitlines()
    assert first.startswith("wide:1:…") and first.endswith("TARGET")
    assert second == "wide:2:END_OF_MATCH"


def test_multiline_context_preserves_adjacent_hits_across_mixed_line_endings(project):
    (project / "rows").write_bytes("before\rhit one\rhit two\u2028after\n".encode())
    ctx = ToolContext("search", project, threading.Event())
    args = {"path": "rows", "pattern": "hit", "context": 1, "multiline": True}
    assert GREP.execute(args, ctx).as_text().splitlines() == [
        "rows-1-before", "rows:2:hit one", "rows:3:hit two", "rows-4-after",
    ]
    page = GREP.execute({**args, "limit": 1}, ctx).as_text().splitlines()
    assert [line for line in page if line.startswith("rows")] == ["rows-1-before", "rows:2:hit one"]
    assert "offset=1" in page[0]
    assert GREP.execute({**args, "offset": 1}, ctx).as_text().splitlines() == ["rows:3:hit two", "rows-4-after"]


def test_single_multiline_match_resumes_after_output_byte_limit(project):
    source = ["BEGIN", *(["x" * 490] * 5000), "END"]
    (project / "large").write_text("\n".join(source))
    ctx = ToolContext("search", project, threading.Event())
    args = {"path": "large", "pattern": "BEGIN.*END", "multiline": True, "limit": 10_000}
    first = GREP.execute(args, ctx).as_text()
    assert len(first.encode()) <= 2 * 1024 * 1024 + 256
    first_rows = [line for line in first.splitlines() if line.startswith("large:")]
    assert 0 < len(first_rows) < len(source)
    # Use only the continuation visible to the model in the tool output.
    continuation = re.search(r"\boffset=(\d+)\b", first)
    assert continuation, first.splitlines()[-1]
    second = GREP.execute({**args, "offset": int(continuation[1])}, ctx)
    assert not second.is_error
    expected = [f"large:{n}:{line}" for n, line in enumerate(source, 1)]
    assert first_rows + second.as_text().splitlines() == expected


@pytest.mark.parametrize("mode", ["content", "files", "count"])
@pytest.mark.parametrize("multiline", [False, True], ids=["singleline", "multiline"])
@pytest.mark.parametrize("fixed_strings", [False, True], ids=["regex", "literal"])
def test_grep_uses_model_visible_offsets_until_exact_last_page(project, mode, multiline, fixed_strings):
    if multiline:
        pattern = "hit one\nhit two" if fixed_strings else r"hit (?:one)\r?\nhit two"
    else:
        pattern = "hit" if fixed_strings else r"h[io]t"
    source = ["hit one", "hit two", "outside", "hit three", "hit one", "hit two"]
    expected = []
    for path in ("a", "b", "c"):
        (project / path).write_bytes("\n".join(source).encode("utf-8"))
        if mode == "content":
            indexes = (1, 2, 5, 6) if multiline else (1, 2, 4, 5, 6)
            expected.extend(f"{path}:{i}:{source[i - 1]}" for i in indexes)
        elif mode == "count":
            expected.append(f"{path}:{2 if multiline else 5}")
        else:
            expected.append(path)
    (project / "other").write_text("outside", encoding="utf-8")
    ctx = ToolContext("grep", project, threading.Event())
    args = {"pattern": pattern, "mode": mode, "multiline": multiline, "fixed_strings": fixed_strings, "limit": 2}

    for start in (0, 1):
        offset = start
        delivered = []
        for _ in range(len(expected)):
            result = GREP.execute({**args, "offset": offset}, ctx)
            assert not result.is_error
            lines = result.as_text().splitlines()
            cursor = re.search(r"\boffset=(\d+)\b", lines[0])
            rows = lines[1:] if cursor else lines
            assert rows and rows == expected[offset:offset + 2]
            assert result.details["matches" if mode == "content" else "files"] == len(rows)
            if mode == "count":
                assert result.details["matches"] == sum(int(row.rsplit(":", 1)[1]) for row in rows)
            delivered.extend(rows)
            offset += len(rows)
            assert bool(cursor) is (offset < len(expected))
            if cursor:
                assert int(cursor[1]) == result.details["next_offset"] == offset
            else:
                assert "next_offset" not in result.details
                break
        assert delivered == expected[start:]


def test_budget_does_not_count_a_rejected_content_row(project, monkeypatch):
    monkeypatch.setattr("virgo.tools.fs.search._MAX_GREP_OUTPUT_BYTES", 24)
    (project / "rows").write_text("hit 1234\nhit 5678\n", encoding="utf-8")
    ctx = ToolContext("grep", project, threading.Event())
    args = {"pattern": "hit", "path": "rows"}
    first = GREP.execute(args, ctx)
    assert first.details["matches"] == 1
    heading, row = first.as_text().splitlines()
    assert row == "rows:1:hit 1234"
    cursor = re.search(r"\boffset=(\d+)\b", heading)
    assert cursor
    second = GREP.execute({**args, "offset": int(cursor[1])}, ctx)
    assert second.as_text() == "rows:2:hit 5678"


@pytest.mark.parametrize("multiline", [False, True], ids=["singleline", "multiline"])
@pytest.mark.parametrize(
    "source,budget,context,expected",
    [
        ("before\n" * 100 + "hit one\n", 40, 100, ["rows:101:hit one"]),
        ("hit one\nafter long context\n", 24, 1, ["rows:1:hit one"]),
        ("hit one\nafter\nquiet\nbefore\nhit two\n", 56, 1, ["rows:1:hit one", "rows:5:hit two"]),
    ],
    ids=["first-match-survives-before-context", "no-cursor-for-after-context", "separator-and-context-exhaustion"],
)
def test_context_and_separators_never_consume_match_offsets(
    project, monkeypatch, multiline, source, budget, context, expected,
):
    monkeypatch.setattr("virgo.tools.fs.search._MAX_GREP_OUTPUT_BYTES", budget)
    (project / "rows").write_text(source, encoding="utf-8")
    ctx = ToolContext("grep", project, threading.Event())
    args = {"pattern": "hit", "path": "rows", "context": context, "multiline": multiline}
    offset = 0
    for want in expected:
        result = GREP.execute({**args, "offset": offset}, ctx)
        lines = result.as_text().splitlines()
        actual = [line for line in lines if line.startswith("rows:")]
        assert result.details["matches"] == 1
        assert actual == [want]
        assert len("\n".join(line for line in lines if line.startswith(("rows", "--"))).encode()) <= budget
        assert lines[-1] != "--"
        offset += 1
        cursor = re.search(r"\boffset=(\d+)\b", lines[0])
        assert bool(cursor) is (offset < len(expected))
        if cursor:
            assert int(cursor[1]) == offset


@pytest.mark.parametrize("mode", ["files", "count"])
def test_long_file_rows_page_under_production_byte_budget(project, mode):
    directory = project / ("界" * 60)
    directory.mkdir()
    expected = []
    for n in range(6000):
        file = directory / (f"{n:04}" + "界" * 60)
        file.write_bytes(b"hit\n")
        row = str(file.relative_to(project))
        expected.append(f"{row}:1" if mode == "count" else row)
    ctx = ToolContext("grep", project, threading.Event())
    args = {"pattern": "hit", "mode": mode, "limit": 6000}
    first = GREP.execute(args, ctx)
    assert not first.is_error
    assert len(first.as_text().encode()) <= 2 * 1024 * 1024 + 256
    heading, *rows = first.as_text().splitlines()
    assert len("\n".join(rows).encode()) <= 2 * 1024 * 1024
    cursor = re.search(r"\boffset=(\d+)\b", heading)
    assert cursor and int(cursor[1]) == len(rows) < len(expected)
    second = GREP.execute({**args, "offset": int(cursor[1])}, ctx)
    assert rows + second.as_text().splitlines() == expected


def test_grep_provider_sees_match_cursor_even_when_page_is_saved(make_session, project):
    source = [f"hit {n:03} " + "x" * 400 for n in range(141)]
    (project / "rows").write_text("\n".join(source), encoding="utf-8")
    session = make_session(extensions=False, refresh_models=False)
    args = {"pattern": "hit", "path": "rows", "limit": 140}

    def visible(tool, arguments):
        result = run_tool(session, "collect grep matches", tool, arguments)
        assert not result.is_error
        return [block["text"] for block in calls()[-1]["messages"][-1]["content"]]

    inline, = visible("grep", args)
    assert len(inline.encode()) <= MAX_BYTES
    match_cursor = re.search(r"\boffset=(\d+)\b", inline.splitlines()[0])
    output_id = re.search(r"Full output ID: (out_\w+)", inline)
    assert match_cursor and output_id

    byte_offset, saved_chunks = 0, []
    for _ in range(3):
        heading, body = visible("read_output", {"output_id": output_id[1], "byte_offset": byte_offset})
        byte_cursor = re.search(r"\bnext_offset=(\d+|null)\b", heading)
        assert byte_cursor
        saved_chunks.append(body)
        if byte_cursor[1] == "null":
            break
        assert int(byte_cursor[1]) > byte_offset
        byte_offset = int(byte_cursor[1])
    else:
        pytest.fail("saved grep page did not end")
    saved_rows = "".join(saved_chunks).splitlines()[1:]
    last_page, = visible("grep", {**args, "offset": int(match_cursor[1])})
    assert saved_rows + last_page.splitlines() == [f"rows:{i}:{line}" for i, line in enumerate(source, 1)]


@pytest.mark.parametrize(("tool", "pattern"), [("grep", "needle"), ("glob", "*.txt")])
def test_directory_enumeration_failure_reports_partial_search(make_session, project, monkeypatch, tool, pattern):
    import os

    locked = project / "locked"
    locked.mkdir()
    (locked / "missing.txt").write_text("needle")
    session = make_session()
    scandir = os.scandir

    def scan(path):
        if path == locked:
            raise PermissionError("unreadable directory")
        return scandir(path)

    with monkeypatch.context() as patched:
        patched.setattr(os, "scandir", scan)
        result = run_tool(session, "search", tool, {"pattern": pattern})
        assert "incomplete" in result.text().lower() and "1" in result.text()
        (project / "found.txt").write_text("needle")
        partial = run_tool(session, "search", tool, {"pattern": pattern})
        assert "found.txt" in partial.text() and "incomplete" in partial.text().lower()
    complete = run_tool(session, "search", tool, {"pattern": pattern})
    assert "missing.txt" in complete.text() and "incomplete" not in complete.text().lower()


@pytest.mark.parametrize("mode", ["content", "count", "files"])
def test_grep_continuation_avoids_rereading_completed_files(make_session, project, monkeypatch, mode):
    session = make_session()
    for n in range(100):
        (project / f"{n:03}.txt").write_text("hit\n")
    context_type = type(session.main.execution_context)
    original = context_type.open_read
    reads = []

    def counted(self, path, **kw):
        if path.suffix == ".txt":
            reads.append(path.name)
        return original(self, path, **kw)

    monkeypatch.setattr(context_type, "open_read", counted)

    def collect(limit):
        args = {"pattern": "hit", "mode": mode, "limit": limit}
        rows = []
        for _ in range(11):
            page = run_tool(session, "search", "grep", args)
            assert not page.is_error, page.text()
            lines = page.text().splitlines()
            if not lines[0].startswith("["):
                return rows + lines
            rows.extend(lines[1:])
            # Use the fast cursor when supplied, otherwise reproduce the original offset-only behavior.
            cursor = re.search(r"cursor=([\w:]+)", lines[0])
            if cursor:
                args["cursor"] = cursor[1]
            else:
                args["offset"] = int(re.search(r"offset=(\d+)", lines[0])[1])
        pytest.fail("pagination did not end")

    expected = collect(100)
    assert len(expected) == len(reads) == 100
    reads.clear()
    assert collect(10) == expected
    assert len(reads) <= 109, f"{len(reads)} file reads"

def test_grep_cursor_checks_query_and_boundary_and_keeps_skip_local(project):
    a, b = project / "a", project / "b"
    a.write_text("hit 1\nhit 2\n")
    b.write_text("hit 3\n")
    args = {"pattern": "hit", "limit": 1}
    ctx = ToolContext("grep", project, threading.Event())
    first = GREP.execute(args, ctx)
    cursor = first.details["next_cursor"]
    assert GREP.execute({**args, "cursor": cursor, "pattern": "other"}, ctx).is_error
    assert GREP.execute({**args, "cursor": cursor, "offset": 1}, ctx).is_error
    page = GREP.execute({**args, "cursor": cursor, "offset": 0}, ctx)
    assert not page.is_error and page.as_text().splitlines()[-1] == "a:2:hit 2"
    a.write_text("changed")
    assert GREP.execute({**args, "cursor": cursor}, ctx).as_text() == "b:1:hit 3"
    a.unlink()
    assert "restart" in GREP.execute({**args, "cursor": cursor}, ctx).as_text().lower()


@pytest.mark.parametrize("tail_row", [b"irrelevant\n", b"xxxxxxxxxx"], ids=["short-rows", "long-row"])
def test_single_line_grep_stops_reading_after_page_lookahead(project, tail_row):
    from contextlib import contextmanager

    from virgo.execution import HostContext

    data = b"prefix\nhit one\nhit two\n" + tail_row * 200_000
    (project / "rows").write_bytes(data)
    host = HostContext(project)
    positions = []

    class Access:
        policy = host.policy
        check_read = host.check_read

        @contextmanager
        def open_read(self, *args, **kwargs):
            with host.open_read(*args, **kwargs) as (stream, size):
                yield stream, size
                positions.append(stream.tell())

    result = GREP.execute({"path": "rows", "pattern": "hit", "limit": 1},
                          ToolContext("grep", project, threading.Event()), access=Access())
    assert "hit one" in result.as_text() and result.details["next_cursor"]
    assert max(positions) < len(data) // 2


@pytest.mark.parametrize("mode", ["content", "count", "files"])
def test_sparse_grep_reads_blocks_and_keeps_unicode_line_numbers(project, mode):
    from contextlib import contextmanager
    from io import BytesIO

    from virgo.execution import HostContext

    # Both CRLF and Unicode separators occur before a Unicode case-folded match.
    data = ("ok\r\nok\u2028" * 32_000 + "before\nKey\nafter").encode()
    (project / "rows").touch()
    reads = 0

    class ObservedFile(BytesIO):
        def read(self, size=-1):
            nonlocal reads
            reads += 1
            return super().read(size)

        def readline(self, size=-1):
            nonlocal reads
            reads += 1
            return super().readline(size)

    class Access(HostContext):
        @contextmanager
        def open_read(self, *args, **kwargs):
            with ObservedFile(data) as stream:
                yield stream, len(data)

    args = {"path": "rows", "pattern": "key", "ignore_case": True, "mode": mode}
    if mode == "content":
        args["context"] = 1
    result = GREP.execute(args, ToolContext("grep", project, threading.Event()), access=Access(project))
    assert result.as_text().splitlines() == {
        "files": ["rows"],
        "count": ["rows:1"],
        "content": ["rows-64001-before", "rows:64002:Key", "rows-64003-after"],
    }[mode]
    assert reads < 100, f"{reads} reads for {len(data)} bytes"


def test_sparse_grep_keeps_context_and_cursors_across_unmatched_blocks(project):
    mixed = b"plain\r\nsecond\xe2\x80\xa8" * 20_000
    (project / "rows").write_bytes(b"hit 1\n" + mixed + b"hit 2\nlast")
    ctx = ToolContext("grep", project, threading.Event())
    args = {"path": "rows", "pattern": "hit", "context": 2}
    expected = [
        "rows:1:hit 1", "rows-2-plain", "rows-3-second", "--", "rows-40000-plain",
        "rows-40001-second", "rows:40002:hit 2", "rows-40003-last",
    ]
    assert GREP.execute(args, ctx).as_text().splitlines() == expected
    page = GREP.execute({**args, "limit": 1}, ctx)
    assert page.as_text().splitlines()[1:] == expected[:3]
    resumed = GREP.execute({**args, "limit": 1, "cursor": page.details["next_cursor"]}, ctx)
    assert resumed.as_text().splitlines() == expected[4:]
