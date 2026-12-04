"""Hashline anchors round-trip through Broker reads and atomic edits."""

import threading
import zlib

import pytest

from virgo.agent.types import ToolContext
from virgo.tools import EDIT, READ
from virgo.tools.fs import make_file_tool

from tests.support.execution import file_policy


def anchor(number, line):
    return f"{number}:{zlib.crc32(line.encode()) & 255:02x}"


def test_read_to_edit_wide_line(project):
    ctx = ToolContext("file", project, threading.Event())
    line = "界" * 60000
    path = project / "wide"
    path.write_text("first\n" + line)
    page = READ.execute({"path": "wide", "tail": True, "limit": 1}, ctx)
    key, shown = page.as_text().splitlines()[0].split("|")
    assert key == anchor(2, line)
    assert shown == line[:4000] + " ... [+56000 chars]"
    result = EDIT.execute({"path": "wide", "edits": [{"start": key, "content": "last"}]}, ctx)
    assert not result.is_error and path.read_text() == "first\nlast"


def test_snapshot_edits_preserve_bom_and_eol(project):
    ctx = ToolContext("file", project, threading.Event())
    path = project / "rows"
    path.write_bytes(b"\xef\xbb\xbfa\r\nb\r\nc\r\nd\r\n")
    keys = [row.partition("|")[0] for row in READ.execute({"path": "rows"}, ctx).as_text().splitlines()]
    result = EDIT.execute({"path": "rows", "edits": [
        {"after": "0", "content": "top"}, {"after": keys[3], "content": "end"},
        {"start": keys[0], "end": keys[1], "content": "left\nright"},
        {"start": keys[2], "content": ""},
    ]}, ctx)
    assert not result.is_error, result.as_text()
    assert path.read_bytes() == b"\xef\xbb\xbftop\r\nleft\r\nright\r\nd\r\nend\r\n"
    assert "+4/-3 lines" in result.as_text() and "-a" in result.details["diff"]


def test_empty_file_and_noop(project):
    path = project / "empty"
    path.touch()
    ctx = ToolContext("file", project, threading.Event())
    for content, error in [("", True), ("first", False)]:
        result = EDIT.execute({"path": path.name, "edits": [{"after": "0", "content": content}]}, ctx)
        assert result.is_error == error
    assert path.read_bytes() == b"first\n"


@pytest.mark.parametrize("first,second", [
    ({"after": "0"}, {"after": "0"}),
    ({"start": anchor(1, "a"), "end": anchor(2, "b")}, {"after": anchor(2, "b")}),
    ({"start": anchor(1, "a"), "end": anchor(2, "b")}, {"start": anchor(2, "b")}),
])
def test_overlaps_are_atomic(project, first, second):
    path = project / "rows"
    path.write_text("a\nb")
    edits = [{**item, "content": "new"} for item in (first, second)]
    result = EDIT.execute({"path": path.name, "edits": edits}, ToolContext("edit", project, threading.Event()))
    assert result.is_error and "overlap" in result.as_text().lower()
    assert path.read_text() == "a\nb"


@pytest.mark.parametrize("target,size", [(8, 16), (17, 16), (1, 0)])
def test_stale_anchor_returns_current_context(project, target, size):
    rows = [str(i) for i in range(1, size + 1)]
    path = project / "rows"
    path.write_text("\n".join(rows))
    key = f"{target}:ff"
    result = EDIT.execute({"path": path.name, "edits": [
        {"after": "0", "content": "top"}, {"start": key, "content": ""}]},
        ToolContext("edit", project, threading.Event()))
    message = result.as_text()
    assert result.is_error and "edits[1]" in message and key in message
    assert message.splitlines()[1:] == ([f"{anchor(i, str(i))}|{i}" for i in
                                         range(max(1, target - 5), min(size, target + 5) + 1)] or ["(empty file)"])
    assert path.read_text() == "\n".join(rows)


@pytest.mark.parametrize("name,data,valid", [
    ("img.png", b"\x89PNG", True), ("img.jpg", b"\xff\xd8", True),
    ("img.gif", b"GIF", True), ("img.webp", b"RIFFxxxxWEBP", True),
    ("img.webp", b"RIFFxxxxWAVE", False), ("img.png", b"GIF", False),
])
def test_image_magic_and_whole_file(project, name, data, valid):
    (project / name).write_bytes(data)
    ctx = ToolContext("read", project, threading.Event())
    result = READ.execute({"path": name}, ctx)
    assert result.is_error != valid
    if valid:
        assert any(block.type == "image" for block in result.content)
    assert READ.execute({"path": name, "tail": False}, ctx).is_error


def test_restricted_edit_denies_symlink_and_outside_write(project):
    external = project.parent / "external"
    external.write_text("original")
    try:
        (project / "link").symlink_to(external)
    except OSError:
        pytest.skip("Creating symlinks is unavailable")
    tool = make_file_tool(EDIT, lambda _: file_policy(project, write_paths=(project,)))
    ctx = ToolContext("edit", project, threading.Event())
    for path in ("link", str(external)):
        result = tool.execute({"path": path, "edits": [{"after": "0", "content": "changed"}]}, ctx)
        assert result.is_error and result.details["status"] == "resource_denied"
    assert external.read_text() == "original"


@pytest.mark.parametrize("value", ["0:ab", "-1:ab", "1:bb00", "1:zz", "1.0:ab"])
def test_anchor_syntax(value):
    from virgo.tools.fs._common import parse_anchor

    assert parse_anchor(" 42:A3 ") == (42, "a3")
    with pytest.raises(ValueError, match="anchor"):
        parse_anchor(value)


def test_read_rejects_directory_and_binary_head_in_tail_mode(project):
    ctx = ToolContext("file", project, threading.Event())
    (project / "binary").write_bytes(b"x" * 8191 + b"\0" + b"text\n" * 14000)
    for path, message in [(".", "directory"), ("binary", "binary")]:
        result = READ.execute({"path": path, "tail": True}, ctx)
        assert result.is_error and message in result.as_text()


@pytest.mark.parametrize("edit", [
    {"start": anchor(2, "b"), "end": anchor(1, "a")},
    {"after": "0", "end": anchor(1, "a")}, {}, {"start": anchor(1, "a"), "after": "0"},
])
def test_invalid_range_leaves_snapshot_intact(project, edit):
    path = project / "rows"
    path.write_bytes(b"a\nb\n")
    result = EDIT.execute({"path": path.name, "edits": [{**edit, "content": "x"}]},
                          ToolContext("edit", project, threading.Event()))
    assert result.is_error and path.read_bytes() == b"a\nb\n"
