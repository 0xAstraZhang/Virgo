"""Recover saved tool text from compacted receipts in a reopened session."""

import json
import re
import sys

import pytest

from virgo.agent import AgentTool, ToolResult
from virgo.ai.types import ImageContent, TextContent, ToolResultMessage
from virgo.harness.compaction import PRUNE_PREFIX, prune_tool_results
from virgo.tools.output import MAX_BYTES, MAX_LINES, save_output

from tests.support import SUPPORT
from tests.support.harness import read_all_output, run_tool, run_turn, tool_results, wait_until

_OUTPUT_ID = r"\bout_[0-9a-f]+\b"


def _lookup(session, name, query):
    result = run_tool(session, "Find the saved receipt", "history_search", {"query": query, "tool_name": name})
    assert not result.is_error, result.text()
    [hit] = json.loads(result.text())["matches"]
    return hit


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


def test_recover_truncated_child_answers_from_pruned_wait(make_session):
    session = make_session(persist=True)
    answers = ["First report. " * 2700, "Second report. " * 2600, "Complete short report."]
    jobs = []
    for i, answer in enumerate(answers):
        run_turn(session, "Delegate", ("agent", {"prompt": f"Inspect item {i}", "description": "Review"}),
                 answer, "Acknowledged")
        jobs.append(tool_results(session)[-1].details["job_id"])
    full = run_tool(session, "Collect reports", "agent_wait", {"job_ids": jobs})
    items = json.loads(full.text())["jobs"]
    assert [item.get("truncated", False) for item in items] == [True, True, False]
    first, second = [item["output_id"] for item in items if item.get("truncated")]
    assert items[-1]["result"] == answers[-1]
    session = _prune_and_reopen(session, make_session)

    stub = _stub(session, "agent_wait")
    match = re.search(r"read_output\(output_id='(out_[0-9a-f]+)'\)", stub)
    assert match and match[1] == first and "1 additional" in stub
    assert full.details["output_id"] == first and full.details["output_ids"] == [first, second]
    assert read_all_output(session, match[1]) == answers[0]
    hit = _lookup(session, "agent_wait", "wait_ended")
    assert hit["output_id"] == first and hit["output_ids"] == [first, second]
    assert read_all_output(session, hit["output_ids"][1]) == answers[1]


def test_recover_oversized_grep_after_l1_and_reopen(make_session, project):
    lines = [f"needle {n:03} {'界' * 52}" for n in range(1, 701)]
    (project / "matches.txt").write_text("\n".join(lines), encoding="utf-8")
    session = make_session(persist=True)
    result = run_tool(session, "Find every match", "grep", {"pattern": "needle", "limit": 700})
    assert not result.is_error, result.text()
    [identifier] = re.findall(_OUTPUT_ID, result.text())
    session = _prune_and_reopen(session, make_session)

    stub = _stub(session, "grep")
    assert f"read_output(output_id={identifier!r})" in stub
    hit = _lookup(session, "grep", "needle 001")
    assert hit["output_id"] == identifier and "output_ids" not in hit
    assert read_all_output(session, identifier) == "\n".join(f"matches.txt:{n}:{line}" for n, line in enumerate(lines, 1))

    foreign = make_session()
    assert run_tool(foreign, "Try another session's output", "read_output", {"output_id": identifier}).is_error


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
    first_id, second_id = re.findall(_OUTPUT_ID, receipt.content[0].text + receipt.content[2].text)

    uri = "schema://local/large"
    resource = run_tool(session, "Read the large resource", "read_mcp_resource", {"server": "schemas", "uri": uri})
    assert not resource.is_error, resource.text()
    [resource_id] = re.findall(_OUTPUT_ID, resource.text())
    records = session.main.execution_context.outputs.directory
    assert {path.stem for path in records.glob("*.log")} == {first_id, second_id, resource_id}
    assert (project / "dispatches").read_text().splitlines() == ["report"]
    session = _prune_and_reopen(session, make_session)

    stub = _stub(session, name)
    assert f"output_id={first_id}" in stub and second_id not in stub and "1 additional" in stub
    assert f"output_id={resource_id}" in _stub(session, "read_mcp_resource")
    tool_hit = _lookup(session, name, "first block")
    assert tool_hit["output_id"] == first_id and tool_hit["output_ids"] == [first_id, second_id]
    history = run_tool(session, "Read the receipt", "history_read", {"id": tool_hit["id"]})
    assert json.loads(history.text())["output_ids"] == [first_id, second_id]
    resource_hit = _lookup(session, "read_mcp_resource", uri)
    assert resource_hit["output_id"] == resource_id and "output_ids" not in resource_hit

    full_resource = json.loads(read_all_output(session, resource_hit["output_id"]))
    assert full_resource["contents"] == [{"uri": uri, "text": "payload" * 40_000}]
    assert read_all_output(session, first_id) == first.replace(secret, "[redacted]")
    assert read_all_output(session, second_id) == second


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
        assert result.details["output_id"] == record.stem and "output_ids" not in result.details
        assert record.read_bytes() == text.encode()
    else:
        assert result.text() == text and not paths and "output_id" not in result.details


def test_session_output_budget_preserves_primary_id_and_opaque_success_details(make_session):
    session = make_session()
    store = session.main.execution_context.outputs
    primary = save_output("primary output", session.cwd, "primary", execution_context=session.main.execution_context)
    oversized = "extra data\n" * (MAX_LINES + 1)
    image = ImageContent("AQ==", "image/png")

    def execute(args, _):
        details = ["opaque", 1] if args["opaque"] else {"output_id": primary.id, "custom": "keep"}
        return ToolResult([TextContent(oversized), image, TextContent(oversized + "second")], details=details)

    session.register_tool(AgentTool("show_text", "Return text.", {"type": "object"}, execute), roles=("main",))
    result = run_tool(session, "Read text", "show_text", {"opaque": False})
    assert not result.is_error and result.content[1] == image
    first, second = re.findall(_OUTPUT_ID, result.content[0].text + result.content[2].text)
    assert result.details["custom"] == "keep" and result.details["output_id"] == primary.id
    assert result.details["output_ids"] == [primary.id, first, second]
    assert {p.stem for p in store.directory.glob("*.log")} == {primary.id, first, second}

    opaque = run_tool(session, "Read opaque result", "show_text", {"opaque": True})
    assert not opaque.is_error and opaque.details == ["opaque", 1]
    assert all(re.search(_OUTPUT_ID, opaque.content[index].text) for index in (0, 2))


def test_oversized_history_index_stays_recoverable_through_read_output(make_session):
    session = make_session(persist=True)
    identifiers = [f"out_{number:012x}" for number in range(3000)]
    name = "mcp__fixtures__many_blocks"
    entry_id = session.store.append_message(ToolResultMessage(
        "fixture", name, [TextContent("large index")], details={"output_id": identifiers[0], "output_ids": identifiers},
    ))

    search = run_tool(session, "Search the large index", "history_search", {"tool_name": name, "query": "large index"})
    receipt = run_tool(session, "Read the large index", "history_read", {"id": entry_id})
    for result, is_search in ((search, True), (receipt, False)):
        assert not result.is_error and len(result.text().encode()) <= MAX_BYTES
        pointer = re.search(f"Full output ID: ({_OUTPUT_ID})", result.text())
        assert pointer, "The original history JSON needs a readable pointer."
        original = json.loads(read_all_output(session, pointer[1]))
        assert (original["matches"][0] if is_search else original)["output_ids"] == identifiers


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
        assert result.details["output_id"] == record.stem
        assert read_all_output(session, record.stem) == first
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
    [record] = re.findall(_OUTPUT_ID, result.text())
    assert read_all_output(session, record) == "\n".join(blocks)
