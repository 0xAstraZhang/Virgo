"""Tool instructions and receipts at model request boundaries."""

import json
import os
import re
import sys
import threading
from pathlib import Path

import pytest

from virgo import ai
from virgo.agent import AgentTool, ToolResult
from virgo.ai.providers import faux
from virgo.ai.types import Context, Model, StreamOptions, TextContent, UserMessage
from virgo.tools.output import MAX_BYTES, save_output

from tests.support.harness import run_tool, run_turn, tool_results, wait_until


def undocumented(schema, path):
    for name, child in schema.get("properties", {}).items():
        field = f"{path}.{name}"
        if not child.get("description"):
            yield field
        yield from undocumented(child, field)
    for branch in schema.get("anyOf", []):
        yield from undocumented(branch, path)
    if "items" in schema:
        yield from undocumented(schema["items"], path + "[]")


def test_every_builtin_parameter_explains_its_use(make_session):
    support = Path(__file__).resolve().parents[2] / "support"
    session = make_session(refresh_models=False, settings={
        "mcpServers": {
            "files": {"command": sys.executable, "args": [str(support / "mcp_resource_peer.py"), "catalog"]},
            "echo": {"command": sys.executable, "args": [str(support / "mcp_echo_server.py")]},
        },
        "extensions": {"mcp": {"deferTools": True}},
    })
    wait_until(lambda: session.tool("read_mcp_resource") and session.tool("tool_search"))
    # Remote input schemas are supplied by the server. Cover every Virgo-owned tool.
    declared = {t.name: t.spec() for role in ("main", "subagent") for t in session.tools_for(role)
                if not t.name.startswith("mcp__")}
    missing = sorted(field for name, spec in declared.items() for field in undocumented(spec.parameters, name))
    assert not missing, ", ".join(missing)


PROVIDER_APIS = ["openai", "openai-responses", "openai-codex", "anthropic"]


def capture_request(server, api, context):
    server.update(status=400, body=b'{"error":{"message":"request captured"}}')
    model = Model(api, "fixture", api, base_url=server["url"],
                  options={"apiKey": "test-key", "authMetadata": {"accountId": "fixture"}})
    ai.stream(model, context, StreamOptions()).result()
    return server["requests"][0]["json"]


def wire_receipts(wire, api):
    if api == "anthropic":
        return [" ".join(item["text"] for item in block["content"])
                for message in wire["messages"] if isinstance(message["content"], list)
                for block in message["content"] if block["type"] == "tool_result"]
    if api == "openai":
        return [message["content"] for message in wire["messages"] if message["role"] == "tool"]
    return [item["output"] for item in wire["input"] if item.get("type") == "function_call_output"]


@pytest.mark.parametrize("api", PROVIDER_APIS)
def test_evidence_for_counting_and_history_retrieval_on_wire(api, make_session, project, server):
    session = make_session(refresh_models=False, extensions=False)
    session.store.append_message(UserMessage("ß" * 9000 + "Straße" + "." * 460 + "release code KITE-731"))
    (project / "notes").write_bytes(b"tag tag\ntag\n")
    (project / "opaque").write_bytes(b"tag\x00end")
    args = {"query": "STRASSE", "ignore_case": True}
    hit, = json.loads(run_tool(session, "Retrieve the marker", "history_search", args).text())["matches"]
    run_tool(session, "Read around it", "history_read", {"id": hit["id"], "offset": hit["read_offset"]})
    run_tool(session, "Count hits", "grep", {"pattern": "tag", "mode": "count"})
    run_tool(session, "Inspect this file", "grep", {"path": "opaque", "pattern": "tag"})
    record = save_output("ready", project, "log", execution_context=session.main.execution_context)
    run_tool(session, "Check offset", "read_output", {"output_id": record.id, "byte_offset": 100})

    wire = capture_request(server, api, session.main.request_context(session.main.messages[:-1]))
    specs = {s["name"]: s for item in wire["tools"] for s in [item.get("function", item)]}
    grep = specs["grep"].get("parameters", specs["grep"].get("input_schema"))
    assert "matching lines" in grep["properties"]["mode"]["description"]
    assert "occurrences" in grep["properties"]["mode"]["description"]
    assert "read_offset" in specs["history_search"]["description"]
    search, read, count, binary, past_end = wire_receipts(wire, api)
    assert json.loads(search)["matches"] == [hit] and "Straße" in hit["excerpt"] and "KITE" not in hit["excerpt"]
    assert "release code KITE-731" in json.loads(read)["text"]
    assert "notes:2" in count and "Binary files skipped: 1" in count
    assert "binary" in binary.lower() and "opaque" in binary and "(no matches)" not in binary
    assert "100" in past_end and "5 bytes" in past_end


@pytest.mark.parametrize("api", PROVIDER_APIS)
@pytest.mark.parametrize(("failed", "payload"), [
    (True, ""), (False, ""), (True, "partial result"),
    pytest.param(True, '{"items":[]}', id="json-error"),
    pytest.param(False, '{"items":[]}', id="json-success"),
])
def test_extension_receipt_reaches_provider_without_opaque_metadata(make_session, server, api, failed, payload):
    session = make_session(refresh_models=False)
    details = {"private": "ui-only-fixture"}
    if payload.startswith("{"):
        details["result_format"] = "json"
    tool = AgentTool("operation", "", {"type": "object"},
                     lambda *_: ToolResult([TextContent(payload)] if payload else [],
                                            details=details, is_error=failed))
    session.register_tool(tool)
    run_tool(session, "Run the fixture", "operation", {})
    history = session.main.messages[:-1]
    wire = capture_request(server, api, Context("", history, [tool.spec(), session.tool("edit").spec()]))
    specs = [item.get("function", item) for item in wire["tools"]]
    operation = next(item for item in specs if item["name"] == "operation")
    assert "description" in operation["description"].lower()
    edit = next(item for item in specs if item["name"] == "edit")
    parameters = edit.get("parameters", edit.get("input_schema"))
    assert "original" in parameters["properties"]["edits"]["items"]["properties"]["old_text"]["description"].lower()
    if api == "anthropic":
        assert wire["messages"][-1]["content"][0]["is_error"] is failed
    receipt, = wire_receipts(wire, api)
    if api != "anthropic":
        assert ("[Tool result: failed]" in receipt) is failed
    if payload:
        assert payload in receipt
    else:
        assert "no content" in receipt.lower()
    assert "ui-only-fixture" not in str(wire)


@pytest.mark.parametrize("api", PROVIDER_APIS)
def test_provider_receipts_distinguish_live_stopping_undelivered_partial_and_paged(
    make_session, server, api, monkeypatch, project,
):
    session = make_session(refresh_models=False)
    cleanup_started, release_child = threading.Event(), threading.Event()
    release_runtime = session.release_runtime

    def hold_child_cleanup(runtime):
        cleanup_started.set()
        assert release_child.wait(10)
        release_runtime(runtime)

    monkeypatch.setattr(session, "release_runtime", hold_child_cleanup)
    faux.handler("test", lambda _: faux.reply("done"))
    (project / "existing.txt").write_text("retained fixture text", encoding="utf-8")
    try:
        run_turn(session, "Delegate", ("agent", {"description": "Research", "prompt": "Research", "background": True}))
        started, = tool_results(session)
        child, job = started.details["agent_id"], started.details["job_id"]
        assert cleanup_started.wait(5)
        run_tool(session, "Stop", "job_kill", {"id": job})
        run_tool(session, "Reply", "agent_send", {"agent_id": child, "reply_to": "closed-question", "message": "Yes"})
        run_tool(session, "Create", "file_changes", {"changes": [
            {"op": "create", "path": "first.txt", "content": "first"},
            {"op": "create", "path": "existing.txt", "content": "replacement"},
        ]})
        run_tool(session, "Page", "read", {"path": "existing.txt", "byte_limit": 4})
        history = list(session.main.messages)
    finally:
        release_child.set()

    wire = capture_request(server, api, Context("", history))
    started, stopping, undelivered, partial, page = wire_receipts(wire, api)
    assert child in started and job in started
    assert job in stopping and "stop requested" in stopping.lower() and "release" in stopping.lower()
    assert "not_delivered" in undelivered and "closed" in undelivered.lower()
    assert "first.txt" in partial and "existing.txt" in partial
    assert (project / "first.txt").read_text() == "first"
    assert (project / "existing.txt").read_text() == "retained fixture text"
    assert "reta" in page and "byte_offset=4" in page


def test_file_changes_move_error_names_the_missing_field(make_session):
    session = make_session()
    result = run_tool(session, "move", "file_changes", {"changes": [{"op": "move", "path": "a"}]})
    assert result.is_error and "changes[0].destination" in result.text() and "required" in result.text()


@pytest.mark.parametrize("api", PROVIDER_APIS)
def test_recovery_instructions_and_receipts_on_wire(api, make_session, server, project, monkeypatch):
    session = make_session(refresh_models=False)
    calls = []

    def invoke(name, **args):
        calls.append(name)
        return run_tool(session, "Inspect the fixture", name, args)

    locked = project / "locked"
    locked.mkdir()
    (locked / "inside.txt").write_bytes(b"marker")
    (project / "data").write_bytes(b"abcdef")
    scandir = os.scandir

    def scan(path):
        if path == locked:
            raise PermissionError("fixture directory is unreadable")
        return scandir(path)

    with monkeypatch.context() as patched:
        patched.setattr(os, "scandir", scan)
        invoke("glob", pattern="*.txt")
        invoke("grep", pattern="marker")
    invoke("edit", path="data", edits=[{"old_text": "ab", "new_text": "AB"}], old_text="cd", new_text="CD")
    invoke("file_changes", changes=[{"op": "move", "path": "data"}])
    invoke("read", path="data", byte_offset=6)
    invoke("read", path="data", byte_offset=100)
    assert (project / "data").read_bytes() == b"abcdef"

    outcomes = iter([False, True])
    session.register_tool(AgentTool("operation", "Inspect a receipt", {"type": "object"},
                                   lambda *_: ToolResult.text("identical evidence", is_error=next(outcomes))))
    for _ in range(2):
        invoke("operation")
    search = {"query": "identical evidence", "scope": "tool_results", "limit": 1}
    page = json.loads(invoke("history_search", **search).text())
    first, = page["matches"]
    invoke("history_read", id=first["id"])
    invoke("history_search", **search, before_id=page["next_before_id"])
    (project / "rows").write_bytes(b"hit one\nhit two\n")
    args = {"path": "rows", "pattern": "hit", "limit": 1}
    page = invoke("grep", **args)
    cursor = re.search(r"cursor=([\w:]+)", page.text())[1]
    invoke("grep", **args, cursor=cursor)
    blocks = [TextContent(f"{i:02} " + "x" * 4093) for i in range(32)]
    session.register_tool(AgentTool("report", "Read a report", {"type": "object"}, lambda *_: ToolResult(blocks)))
    report = invoke("report")
    identifier = re.search(r"Full output ID: (out_\w+)", report.text())[1]
    invoke("read_output", output_id=identifier, byte_offset=31 * 4097, byte_limit=3)

    wire = capture_request(server, api, session.main.request_context(session.main.messages[:-1]))
    tools = {tool["name"]: tool.get("parameters", tool.get("input_schema"))
             for item in wire["tools"] for tool in [item.get("function", item)]}
    move = next(b for b in tools["file_changes"]["properties"]["changes"]["items"]["anyOf"]
                if b["properties"]["op"]["enum"] == ["move"])
    assert "directory" in move["properties"]["destination"]["description"]
    assert "Source or target" in move["properties"]["path"]["description"]
    assert "cursor" in tools["grep"]["properties"]["cursor"]["description"]
    assert "next_before_id" in tools["history_search"]["properties"]["before_id"]["description"]
    receipts = {}
    for name, body in zip(calls, wire_receipts(wire, api), strict=True):
        receipts.setdefault(name, []).append(body)
    assert all("incomplete" in receipts[name][0].lower() for name in ("glob", "grep"))
    assert "old_text" in receipts["edit"][0] and "changes[0].destination" in receipts["file_changes"][0]
    assert "End of file" in receipts["read"][0] and "6-byte" in receipts["read"][1]
    failed, succeeded = [json.loads(body)["matches"][0] for body in receipts["history_search"]]
    assert failed["is_error"] is True and json.loads(receipts["history_search"][0])["next_before_id"] == failed["id"]
    assert succeeded["is_error"] is False and succeeded["id"] != failed["id"]
    assert json.loads(receipts["history_read"][0])["is_error"] is True
    assert "cursor=" in receipts["grep"][1] and "rows:2:hit two" in receipts["grep"][2]
    assert identifier in receipts["report"][0] and len(receipts["report"][0].encode()) <= MAX_BYTES
    assert "31 " in receipts["read_output"][0]
