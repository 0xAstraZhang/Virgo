"""Recover saved tool text from compacted receipts in a reopened session."""

import json
import re
import sys

import pytest

from virgo.agent import AgentTool, ToolResult
from virgo.ai.types import ImageContent, TextContent
from virgo.harness.compaction import PRUNE_PREFIX, prune_tool_results
from virgo.tools.output import MAX_BYTES, MAX_LINES, save_output

from tests.support import SUPPORT
from tests.support.harness import read_all_output, run_tool, run_turn, tool_results, wait_until

_OUTPUT_ID = r"\bout_[0-9a-f]+\b"


def _prune_and_reopen(session, make_session):
    assert prune_tool_results(session.main, model=session.model, aggressive=True)
    path = session.store.path
    session.shutdown()
    return make_session(session=path)


def _stub(session, name):
    [result] = [result for result in tool_results(session) if result.tool_name == name]
    text = result.text()
    assert text.startswith(PRUNE_PREFIX)
    return text


def test_recover_foreground_child_answer_from_pruned_result(make_session):
    session = make_session(persist=True)
    answer = "First report. " * 5000
    run_turn(session, "Delegate", ("agent", {"prompt": "Inspect", "description": "Review"}), answer, "Acknowledged")
    result, = tool_results(session)
    identifier = result.details["output_path"]
    assert identifier in result.text() and result.text().endswith("[agent_id: subagent-1]")
    session = _prune_and_reopen(session, make_session)
    assert identifier in _stub(session, "agent")
    assert read_all_output(session, identifier) == answer


def test_recover_oversized_grep_after_l1_and_reopen(make_session, broker_session, project):
    lines = [f"needle {n:03} {'界' * 52}" for n in range(1, 701)]
    (project / "matches.txt").write_text("\n".join(lines), encoding="utf-8")
    session = make_session(persist=True)
    result = run_tool(session, "Find every match", "grep", {"pattern": "needle", "limit": 700})
    assert not result.is_error, result.text()
    saved_path = result.details["output_path"]
    assert saved_path in result.text()
    session = _prune_and_reopen(session, make_session)

    stub = _stub(session, "grep")
    assert f"output_path={saved_path}" in stub
    assert read_all_output(session, saved_path) == "\n".join(f"matches.txt:{n}:{line}" for n, line in enumerate(lines, 1))

    foreign = broker_session(approval="never")
    foreign_read = run_tool(foreign, "Read another session's output", "read", {"path": saved_path, "limit": 1})
    assert not foreign_read.is_error and "needle 001" in foreign_read.text()
    assert run_tool(foreign, "Write another session's output", "write", {"path": saved_path, "content": "x"}).is_error


def test_recover_mcp_blocks_and_resource_after_l1_and_reopen(make_session, project):
    secret = "integration-output-secret-317"
    config = project / ".virgo" / "mcp.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"mcpServers": {
        "echo": {"command": sys.executable, "args": [str(SUPPORT / "mcp_stdio_peer.py"), "report"],
                 "env": {"MCP_TOKEN": secret}},
        "schemas": {"command": sys.executable, "args": [str(SUPPORT / "mcp_resource_peer.py"), "payload"]},
    }}), encoding="utf-8")
    first = f"first block {secret}\n" + "evidence\n" * MAX_LINES
    second = "second block " + "界" * MAX_BYTES
    image = ImageContent("AQ==", "image/png")
    (project / "response.json").write_text(json.dumps({"content": [
        {"type": "text", "text": first}, {"type": "image", "data": image.data, "mimeType": image.mime_type},
        {"type": "text", "text": second},
    ], "isError": True}), encoding="utf-8")
    session = make_session(persist=True)
    name = "mcp__echo__report"
    wait_until(lambda: session.tool(name) and session.tool("read_mcp_resource"))
    receipt = run_tool(session, "Fetch mixed evidence", name, {})
    assert receipt.is_error and receipt.details["boundary"]["provider"] == "host"
    assert receipt.details["mcp"] and receipt.details["tool"] == name and receipt.details["server"] == "echo"
    assert receipt.content[1] == image
    assert secret not in receipt.text()
    first_path, second_path = receipt.details["output_paths"]

    uri = "schema://local/large"
    resource = run_tool(session, "Read the large resource", "read_mcp_resource", {"server": "schemas", "uri": uri})
    assert not resource.is_error, resource.text()
    resource_path = resource.details["output_path"]
    records = session.main.execution_context.outputs.directory
    assert {str(path) for path in records.glob("*.log")} == {first_path, second_path, resource_path}
    assert (project / "dispatches").read_text().splitlines() == ["report"]
    session = _prune_and_reopen(session, make_session)

    stub = _stub(session, name)
    assert f"output_path={first_path}" in stub and second_path not in stub
    assert f"output_path={resource_path}" in _stub(session, "read_mcp_resource")
    assert receipt.details["output_paths"] == [first_path, second_path]
    full_resource = json.loads(read_all_output(session, resource_path))
    assert full_resource["contents"] == [{"uri": uri, "text": "payload" * 40_000}]
    assert read_all_output(session, first_path) == first.replace(secret, "[redacted]")
    assert read_all_output(session, second_path) == second


@pytest.mark.parametrize(("text", "spills"), [
    ("short", False), ("x" * MAX_BYTES, False), ("x" * (MAX_BYTES + 1), True),
    ("x\n" * MAX_LINES, False), ("x\n" * (MAX_LINES + 1), True),
], ids=["short", "exact-bytes", "above-bytes", "exact-lines", "above-lines"])
def test_session_output_budget_records_exactly_the_cut_blocks(make_session, text, spills):
    session = make_session()
    session.register_tool(AgentTool("show_text", "Return text.", {"type": "object"},
                                    lambda *_: ToolResult.text(text)), roles=("main",))
    result = run_tool(session, "Read text", "show_text", {})
    assert not result.is_error, result.text()
    assert len(result.text().encode()) <= MAX_BYTES and len(result.text().splitlines()) <= MAX_LINES
    paths = list(session.main.execution_context.outputs.directory.glob("*.log"))
    if spills:
        [record] = paths
        assert result.details["output_path"] == str(record) and "output_paths" not in result.details
        assert record.read_bytes() == text.encode()
    else:
        assert result.text() == text and not paths and "output_path" not in result.details


def test_session_output_budget_preserves_primary_id_and_opaque_success_details(make_session):
    session = make_session()
    store = session.main.execution_context.outputs
    primary = save_output("primary output", session.cwd, "primary", execution_context=session.main.execution_context)
    oversized = "extra data\n" * (MAX_LINES + 1)
    image = ImageContent("AQ==", "image/png")

    def execute(args, _):
        details = ["opaque", 1] if args["opaque"] else {"output_path": str(primary), "custom": "keep"}
        return ToolResult([TextContent(oversized), image, TextContent(oversized + "second")], details=details)

    session.register_tool(AgentTool("show_text", "Return text.", {"type": "object"}, execute), roles=("main",))
    result = run_tool(session, "Read text", "show_text", {"opaque": False})
    assert not result.is_error and result.content[1] == image
    assert result.details["custom"] == "keep" and result.details["output_path"] == str(primary)
    assert len(result.details["output_paths"]) == 3 and result.details["output_paths"][0] == str(primary)
    assert {str(p) for p in store.directory.glob("*.log")} == set(result.details["output_paths"])

    opaque = run_tool(session, "Read opaque result", "show_text", {"opaque": True})
    assert not opaque.is_error and opaque.details == ["opaque", 1]
    assert all(re.search(_OUTPUT_ID, opaque.content[index].text) for index in (0, 2))


@pytest.mark.parametrize("keep_first", [False, True])
def test_failed_spill_reports_actual_execution_without_retry(make_session, monkeypatch, keep_first):
    session = make_session()
    runs = []
    first = "first\n" * (MAX_LINES + 1)
    store = session.main.execution_context.outputs
    create = store.create
    spill_attempts = []

    def execute(*_):
        runs.append("executed")
        blocks = [TextContent(first)] if keep_first else []
        return ToolResult([*blocks, TextContent("private payload" * MAX_BYTES)])

    def fail(prefix):
        spill_attempts.append(prefix)
        if keep_first and len(spill_attempts) == 1:
            return create(prefix)
        raise OSError("disk full")

    session.register_tool(AgentTool("show_text", "Return text.", {"type": "object"}, execute), roles=("main",))
    monkeypatch.setattr(store, "create", fail)
    result = run_tool(session, "Read text", "show_text", {})
    assert result.is_error and runs == ["executed"]
    assert result.details["execution"]["started"] and result.details["execution"]["outcome"] == "returned_success"
    assert "already ran" in result.text().lower() and "private payload" not in result.text()
    assert result.details["error"]["message"] == "disk full"
    assert len(spill_attempts) == 1 + keep_first
    records = list(store.directory.glob("*.log"))
    if keep_first:
        [record] = records
        assert result.details["output_path"] == str(record)
        assert read_all_output(session, str(record)) == first
    else:
        assert not records


def test_many_small_text_blocks_share_one_recoverable_preview(make_session):
    session = make_session()
    blocks = [f"{idx:02} " + "x" * 4093 for idx in range(32)]
    blocks.insert(4, "")  # Preserve empty text boundaries in the saved full result.
    session.register_tool(AgentTool("many_blocks", "Emit blocks", {"type": "object"},
                                   lambda *_: ToolResult([TextContent(text) for text in blocks])))
    result = run_tool(session, "read", "many_blocks", {})
    assert not result.is_error
    assert len(result.text().encode()) <= MAX_BYTES
    assert read_all_output(session, result.details["output_path"]) == "\n".join(blocks)
