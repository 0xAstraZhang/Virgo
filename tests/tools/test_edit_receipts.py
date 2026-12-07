"""Model-visible file edit receipts and tool schemas."""

import threading

from virgo.agent.types import ToolContext
from virgo.tools import EDIT, GLOB, GREP, READ, WRITE


def test_edit_receipt_and_bounded_diff(project):
    path = project / "rows"
    path.write_text("before")
    ctx = ToolContext("edit", project, threading.Event())
    assert READ.execute({"path": path.name}, ctx).as_text() == "1|before\n[End of file (1 lines).]"
    result = EDIT.execute({"path": path.name, "old_string": "before", "new_string": "x" * 24000}, ctx)
    assert result.as_text() == "Edited rows (1 replacement, line 1)."
    assert len(result.details["diff"]) == 20000 and "-before" in result.details["diff"]
    assert path.read_text() == "x" * 24000


def test_file_tool_specs_explain_operation_paths_paging_and_tool_selection():
    assert "edit" in WRITE.description and "write" in EDIT.description
    assert "sub/**" in GLOB.spec().parameters["properties"]["pattern"]["description"]
    assert "50 KiB" in READ.description
    assert "1000" in GREP.spec().parameters["properties"]["limit"]["description"]
    assert "path:line:text" in GREP.description
