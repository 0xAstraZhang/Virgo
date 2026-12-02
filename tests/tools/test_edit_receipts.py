"""Model-visible edit results and the bytes committed by file tools."""

import threading

import pytest

from virgo.agent.types import ToolContext
from virgo.ai.validate import validate
from virgo.tools import EDIT
from virgo.tools.file_changes import FILE_CHANGES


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


@pytest.mark.parametrize(("change", "valid"), [
    ({"op": "create", "path": "file"}, False),
    ({"op": "delete", "path": "file", "content": "unused"}, False),
    ({"op": "create", "path": "file", "content": ""}, True),
    ({"op": "move", "path": "file", "destination": "elsewhere"}, True),
    ({"op": "edit", "path": "file", "edits": [{"old_text": "x", "new_text": "y"}]}, True),
    ({"op": "delete", "path": "file"}, True),
])
def test_file_changes_schema_accepts_only_the_fields_for_the_operation(change, valid):
    _, errors = validate({"changes": [change]}, FILE_CHANGES.parameters)
    assert (not errors) == valid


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


@pytest.mark.parametrize("fail_after_edit", [False, True])
def test_file_changes_reports_matching_evidence_for_committed_edits(project, fail_after_edit):
    path = project / "quotes"
    path.write_bytes("first\r\n“quoted”\r\nend\r\n".encode())
    edit = {"op": "edit", "path": path.name, "edits": [{"old_text": '"quoted"', "new_text": "replacement"}]}
    exact_path = project / "exact"
    exact_path.write_bytes(b"one one")
    exact_edit = {"old_text": "one", "new_text": "two", "replace_all": True}
    changes = [{"op": "edit", "path": exact_path.name, "edits": [exact_edit]}, edit]
    if fail_after_edit:
        changes.append({"op": "create", "path": path.name, "content": "should not overwrite"})
    result = FILE_CHANGES.execute({"changes": changes}, ToolContext("batch", project, threading.Event()))

    assert result.is_error == fail_after_edit
    assert path.read_bytes() == b"first\r\nreplacement\r\nend\r\n"
    assert exact_path.read_bytes() == b"two two"
    assert [change["path"] for change in result.details["applied"]] == [exact_path.name, path.name]
    assert "Edited exact (2 replacements)" in result.as_text()
    assert path.name in result.as_text()
    assert "normalized" in result.as_text()
    assert "2-2" in result.as_text()
