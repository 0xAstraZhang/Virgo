"""Model-visible glob results and continuation of multiline content searches."""

import re
import threading
from pathlib import Path

import pytest

from virgo.agent.types import ToolContext
from virgo.tools import GLOB, GREP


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
