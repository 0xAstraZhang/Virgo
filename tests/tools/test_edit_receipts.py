"""Model-visible Hashline receipts and tool schemas."""

import threading

from virgo.agent.types import ToolContext
from virgo.tools import EDIT, GLOB, GREP, READ, WRITE


def test_edit_receipt_and_bounded_diff(project):
    path = project / "rows"
    path.write_text("before")
    ctx = ToolContext("edit", project, threading.Event())
    key = READ.execute({"path": path.name}, ctx).as_text().partition("|")[0]
    result = EDIT.execute({"path": path.name, "edits": [{"start": key, "content": "x" * 24000}]}, ctx)
    assert result.as_text() == "Edited rows (1 edit(s), +1/-1 lines)."
    assert len(result.details["diff"]) == 20000 and "-before" in result.details["diff"]
    assert path.read_text() == "x" * 24000


def test_file_tool_specs_explain_operation_paths_paging_and_tool_selection():
    assert "edit" in WRITE.description and "write" in EDIT.description
    assert "sub/**" in GLOB.spec().parameters["properties"]["pattern"]["description"]
    assert "50 KiB" in READ.description
    assert "1000" in GREP.spec().parameters["properties"]["limit"]["description"]
    assert "line:hh" in GREP.description
