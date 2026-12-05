"""Flat text edits, numbered reads, and image/symlink safety boundaries."""

import threading

import pytest

from virgo.agent.types import ToolContext
from virgo.ai.providers import faux
from virgo.tools import EDIT, READ, WRITE
from virgo.tools.fs import make_file_tool

from tests.support.execution import file_policy
from tests.support.harness import tool_results


def test_read_line_format_and_wide_line_edit(project):
    ctx = ToolContext("file", project, threading.Event())
    line = "界" * 60000
    path = project / "wide"
    path.write_text("first\n" + line, encoding="utf-8")
    page = READ.execute({"path": "wide", "tail": True, "limit": 1}, ctx)
    lineno, shown = page.as_text().splitlines()[0].split("|", 1)
    assert lineno == "2"
    assert shown == line[:4000] + " ... [+56000 chars]"
    result = EDIT.execute({"path": "wide", "old_string": "first", "new_string": "updated"}, ctx)
    assert not result.is_error and path.read_text(encoding="utf-8") == "updated\n" + line
    assert result.as_text() == "Edited wide (1 replacement, line 1)."


def test_edit_preserves_bom_crlf_and_mixed_eol(project):
    ctx = ToolContext("file", project, threading.Event())
    path = project / "rows"
    path.write_bytes(b"\xef\xbb\xbfa\r\nb\r\nc\r\nd\r\n")
    assert READ.execute({"path": "rows"}, ctx).as_text().splitlines() == ["1|a", "2|b", "3|c", "4|d"]

    first = EDIT.execute({"path": "rows", "old_string": "a\nb", "new_string": "left\nright"}, ctx)
    assert not first.is_error, first.as_text()
    assert path.read_bytes() == b"\xef\xbb\xbfleft\r\nright\r\nc\r\nd\r\n"
    assert "lines 1-2" in first.as_text() and "-a" in first.details["diff"]

    deleted = EDIT.execute({"path": "rows", "old_string": "c\n", "new_string": ""}, ctx)
    assert not deleted.is_error, deleted.as_text()
    assert path.read_bytes() == b"\xef\xbb\xbfleft\r\nright\r\nd\r\n"

    # Mixed LF and CRLF lines preserve untouched terminators and match the edited line's EOL.
    mixed = project / "mixed"
    mixed.write_bytes(b"lf-one\nlf-two\ncrlf-one\r\ncrlf-two\r\n")
    res = EDIT.execute({"path": "mixed", "old_string": "crlf-one", "new_string": "crlf-a\ncrlf-b"}, ctx)
    assert not res.is_error, res.as_text()
    assert mixed.read_bytes() == b"lf-one\nlf-two\ncrlf-a\r\ncrlf-b\r\ncrlf-two\r\n"


def test_edit_replace_all_and_uniqueness_enforcement(project):
    ctx = ToolContext("edit", project, threading.Event())
    path = project / "dup.txt"
    original = b"foo = 1\r\nbar = 2\r\nfoo = 3\r\nfoo = 4\r\n"
    path.write_bytes(original)

    ambiguous = EDIT.execute({"path": path.name, "old_string": "foo", "new_string": "baz"}, ctx)
    assert ambiguous.is_error
    assert "3 matches" in ambiguous.as_text() and "1, 3, 4" in ambiguous.as_text()
    assert "replace_all=true" in ambiguous.as_text()
    assert path.read_bytes() == original

    replaced = EDIT.execute({"path": path.name, "old_string": "foo", "new_string": "baz\nqux", "replace_all": True}, ctx)
    assert not replaced.is_error, replaced.as_text()
    assert replaced.as_text() == "Edited dup.txt (3 replacements)."
    assert replaced.details["replacements"] == 3
    assert path.read_bytes() == b"baz\r\nqux = 1\r\nbar = 2\r\nbaz\r\nqux = 3\r\nbaz\r\nqux = 4\r\n"

    # Overlapping matches are rejected when replace_all is false and replaced left-to-right when true.
    overlap = project / "overlap.txt"
    overlap.write_text("aaa")
    rej = EDIT.execute({"path": overlap.name, "old_string": "aa", "new_string": "b"}, ctx)
    assert rej.is_error and "overlapping" in rej.as_text().lower() and overlap.read_text() == "aaa"
    ok = EDIT.execute({"path": overlap.name, "old_string": "aa", "new_string": "b", "replace_all": True}, ctx)
    assert not ok.is_error and overlap.read_text() == "ba"


def test_edit_not_found_empty_missing_and_noop(project):
    ctx = ToolContext("edit", project, threading.Event())
    empty = project / "empty"
    empty.touch()
    missing_in_empty = EDIT.execute({"path": empty.name, "old_string": "x", "new_string": "y"}, ctx)
    assert missing_in_empty.is_error and "not found" in missing_in_empty.as_text() and empty.read_bytes() == b""

    target = project / "sample.txt"
    target.write_bytes(b"hello\r\nworld\r\n")
    before_ino = target.stat().st_ino
    for args in (
        {"path": target.name, "old_string": "absent", "new_string": "x"},
        {"path": target.name, "old_string": "hello", "new_string": "hello"},
        {"path": target.name, "old_string": "hello\r\n", "new_string": "hello\n"},
        {"path": target.name, "old_string": "", "new_string": "x"},
    ):
        result = EDIT.execute(args, ctx)
        assert result.is_error and target.stat().st_ino == before_ino and target.read_bytes() == b"hello\r\nworld\r\n"

    missing_file = EDIT.execute({"path": "does-not-exist.txt", "old_string": "a", "new_string": "b"}, ctx)
    assert missing_file.is_error and "not found" in missing_file.as_text().lower()
    assert not (project / "does-not-exist.txt").exists()

    directory = EDIT.execute({"path": ".", "old_string": "a", "new_string": "b"}, ctx)
    assert directory.is_error and "directory" in directory.as_text().lower()


def test_edit_and_write_report_directory_when_open_raises_permission_error(project, monkeypatch):
    import errno
    import os

    import virgo.file_access as file_access

    ctx = ToolContext("edit", project, threading.Event())
    subdir = project / "sub"
    subdir.mkdir()
    regular = project / "locked.txt"
    regular.write_text("hello", encoding="utf-8")
    real_open = os.open

    def windows_like_open(path, flags, *args, **kwargs):
        if str(path) in {str(subdir.resolve()), str(regular.resolve())}:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(file_access.os, "open", windows_like_open)

    edit_dir = EDIT.execute({"path": "sub", "old_string": "a", "new_string": "b"}, ctx)
    assert edit_dir.is_error and "directory" in edit_dir.as_text().lower()

    write_dir = WRITE.execute({"path": "sub", "content": "x"}, ctx)
    assert write_dir.is_error and "directory" in write_dir.as_text().lower()

    edit_file = EDIT.execute({"path": "locked.txt", "old_string": "hello", "new_string": "world"}, ctx)
    assert edit_file.is_error and "permission denied" in edit_file.as_text().lower()
    assert "directory" not in edit_file.as_text().lower()


def test_edit_edge_cases_eol_large_file_and_match_sample(project):
    ctx = ToolContext("edit", project, threading.Event())

    # Mixed LF/CRLF with replace_all preserves each match's local terminator.
    mixed = project / "mixed_all.txt"
    mixed.write_bytes(b"tag\nmid\ntag\r\nend\r\n")
    res = EDIT.execute({"path": mixed.name, "old_string": "tag", "new_string": "a\nb", "replace_all": True}, ctx)
    assert not res.is_error and mixed.read_bytes() == b"a\nb\nmid\na\r\nb\r\nend\r\n"

    # Trailing CRLF removal/addition and CRLF file without trailing newline.
    trail = project / "trail.txt"
    trail.write_bytes(b"one\r\ntwo\r\n")
    assert not EDIT.execute({"path": trail.name, "old_string": "two\n", "new_string": "two"}, ctx).is_error
    assert trail.read_bytes() == b"one\r\ntwo"
    assert not EDIT.execute({"path": trail.name, "old_string": "two", "new_string": "two\nthree"}, ctx).is_error
    assert trail.read_bytes() == b"one\r\ntwo\r\nthree"

    # Standalone CR inside a CRLF file stays intact while CRLF newlines normalize cleanly.
    cr = project / "cr.txt"
    cr.write_bytes(b"a\rb\r\nc\r\n")
    assert not EDIT.execute({"path": cr.name, "old_string": "b\nc", "new_string": "B\nC"}, ctx).is_error
    assert cr.read_bytes() == b"a\rB\r\nC\r\n"

    # Files larger than 256 KiB still edit accurately and omit oversized difflib output.
    large = project / "large.txt"
    large.write_text(("line content here\n" * 16000) + "UNIQUE_TARGET\n", encoding="utf-8")
    large_res = EDIT.execute({"path": large.name, "old_string": "UNIQUE_TARGET", "new_string": "REPLACED"}, ctx)
    assert not large_res.is_error and large_res.as_text() == "Edited large.txt (1 replacement, line 16001)."
    assert large_res.details["diff"] == "" and large.read_text(encoding="utf-8").endswith("REPLACED\n")

    # More than 5 ambiguous matches truncate the reported line list with ellipsis.
    many = project / "many.txt"
    many.write_text("\n".join(f"item {i}" for i in range(1, 9)) + "\n", encoding="utf-8")
    ambig = EDIT.execute({"path": many.name, "old_string": "item", "new_string": "x"}, ctx)
    assert ambig.is_error and "8 matches" in ambig.as_text() and "(lines 1, 2, 3, 4, 5, ...)" in ambig.as_text()


def test_same_turn_multiple_edits_on_same_file_serialize(make_session, project):
    path = project / "app.py"
    path.write_text("alpha = 1\nbeta = 2\ngamma = 3\n", encoding="utf-8")
    session = make_session()
    faux.script(
        "test",
        faux.reply(tools=[
            ("edit", {"path": "app.py", "old_string": "alpha = 1", "new_string": "alpha = 10"}),
            ("edit", {"path": "app.py", "old_string": "alpha = 10\nbeta = 2", "new_string": "alpha = 10\nbeta = 20"}),
            ("edit", {"path": "app.py", "old_string": "gamma = 3", "new_string": "gamma = 30"}),
        ]),
        faux.reply("done"),
    )
    session.prompt("Apply three sequential edits to app.py in one turn")
    results = tool_results(session)
    assert len(results) == 3 and all(not r.is_error for r in results), [r.text() for r in results]
    assert path.read_text(encoding="utf-8") == "alpha = 10\nbeta = 20\ngamma = 30\n"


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
        for new_string in ("changed", "original"):
            result = tool.execute({"path": path, "old_string": "original", "new_string": new_string}, ctx)
            assert result.is_error and result.details["status"] == "resource_denied"
    assert external.read_text() == "original"


def test_read_rejects_directory_and_binary_head_in_tail_mode(project):
    ctx = ToolContext("file", project, threading.Event())
    (project / "binary").write_bytes(b"x" * 8191 + b"\0" + b"text\n" * 14000)
    for path, message in [(".", "directory"), ("binary", "binary")]:
        result = READ.execute({"path": path, "tail": True}, ctx)
        assert result.is_error and message in result.as_text()


def test_edit_receipt_and_bounded_diff(project):
    path = project / "rows"
    path.write_text("before")
    ctx = ToolContext("edit", project, threading.Event())
    assert READ.execute({"path": path.name}, ctx).as_text() == "1|before"
    result = EDIT.execute({"path": path.name, "old_string": "before", "new_string": "x" * 24000}, ctx)
    assert result.as_text() == "Edited rows (1 replacement, line 1)."
    assert len(result.details["diff"]) == 20000 and "-before" in result.details["diff"]
    assert path.read_text() == "x" * 24000
