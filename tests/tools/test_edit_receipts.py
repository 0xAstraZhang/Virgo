"""Model-visible edit results and the bytes committed by file tools."""

import threading

import pytest

from virgo.agent.types import ToolContext
from virgo.tools import EDIT


def test_edit_receipt_identifies_a_missing_final_newline_in_a_tolerant_match(project):
    target = project / "config"
    target.write_bytes(b"value  \nvalue  ")
    args = {"path": target.name, "edits": [{"old_text": "value\n", "new_text": "new\n", "replace_all": True}]}
    result = EDIT.execute(args, ToolContext("edit", project, threading.Event()))
    assert not result.is_error and target.read_bytes() == b"new\nnew\n"
    notes = result.as_text().splitlines()
    assert any("2-2" in line and "final newline" in line for line in notes)
    assert all("final newline" not in line for line in notes if "1-1" in line)


def test_edit_receipt_identifies_a_missing_requested_blank_line_at_eof(project):
    path = project / "config"
    path.write_bytes(b"value  \n")
    args = {"path": path.name, "edits": [{"old_text": "value\n\n", "new_text": "new\n"}]}
    result = EDIT.execute(args, ToolContext("edit", project, threading.Event()))
    assert not result.is_error and path.read_bytes() == b"new\n"
    assert "final newline" in result.as_text()


@pytest.mark.parametrize(("original", "old_text"), [
    (b"first\r\n", "   "),
    ("a\u00a0b".encode(), " "),
])
def test_whitespace_only_edit_requires_a_literal_match(project, original, old_text):
    path = project / "example"
    path.write_bytes(original)
    edit = {"old_text": old_text, "new_text": "unexpected", "replace_all": True}
    result = EDIT.execute({"path": path.name, "edits": [edit]}, ToolContext("edit", project, threading.Event()))

    assert path.read_bytes() == original
    assert result.is_error


def test_whitespace_only_edit_can_replace_exact_spaces(project):
    path = project / "example"
    path.write_bytes(b"abc  def\r\n")
    edit = {"old_text": "  ", "new_text": "\t"}
    result = EDIT.execute({"path": path.name, "edits": [edit]}, ToolContext("edit", project, threading.Event()))

    assert not result.is_error
    assert path.read_bytes() == b"abc\tdef\r\n"


def test_edit_receipt_shows_changed_part_and_read_line_number(project):
    p = project / "rows"
    old = "a" * 100 + "OLD"
    new = "a" * 100 + "NEW"
    p.write_text("first\fsecond\n" + old, encoding="utf-8")
    result = EDIT.execute({"path": p.name, "edits": [{"old_text": old, "new_text": new}]},
                          ToolContext("edit", project, threading.Event()))
    assert "Line 3:" in result.as_text()
    assert "OLD" in result.as_text() and "NEW" in result.as_text()


@pytest.mark.parametrize("other_change", [False, True])
def test_edit_reports_unchanged_tolerant_replacements(project, other_change):
    path = project / "note"
    path.write_bytes(b"alpha\r\nalpha\r\nomega")
    edits = [{"old_text": "alpha   ", "new_text": "alpha", "replace_all": True}]
    if other_change:
        edits.append({"old_text": "omega", "new_text": "end"})
    args = {"path": path.name, "edits": edits}
    result = EDIT.execute(args, ToolContext("edit", project, threading.Event()))
    assert result.is_error != other_change
    receipt = result.as_text()
    assert "edits[0]" in receipt and "2 unchanged" in receipt and "whitespace" in receipt
    assert "identical to old_text" not in receipt
    if other_change:
        assert "1 replacement)" in receipt and path.read_bytes() == b"alpha\r\nalpha\r\nend"
    else:
        assert path.read_bytes() == b"alpha\r\nalpha\r\nomega"


def test_edit_rejects_overlapping_changed_and_unchanged_requests(project):
    path = project / "source"
    path.write_text("alpha")
    args = {"path": path.name, "edits": [
        {"old_text": "alpha", "new_text": "alpha"}, {"old_text": "pha", "new_text": "xyz"},
    ]}
    result = EDIT.execute(args, ToolContext("edit", project, threading.Event()))
    assert result.is_error and "overlap" in result.as_text().lower()
    assert path.read_text() == "alpha"


def test_file_tool_specs_explain_operation_paths_paging_and_tool_selection():
    from virgo.tools import GLOB, GREP, READ, WRITE

    assert "edit" in WRITE.description and "write" in EDIT.description
    assert "sub/**" in GLOB.spec().parameters["properties"]["pattern"]["description"]
    byte_limit = READ.spec().parameters["properties"]["byte_limit"]["description"]
    assert "50 KiB" in byte_limit and "2,000" in byte_limit
    assert "10,000" in GREP.spec().parameters["properties"]["limit"]["description"]
    assert "2 MiB" in GREP.description
