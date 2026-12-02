"""Tool instructions and receipts at model request boundaries."""

import sys
import threading
from pathlib import Path

import pytest

from virgo import ai
from virgo.agent import AgentTool, ToolResult
from virgo.ai.providers import faux
from virgo.ai.types import Context, Model, StreamOptions, TextContent

from tests.support.harness import run_tool, run_turn, tool_results, wait_until


def undocumented(schema, path):
    for name, child in schema.get("properties", {}).items():
        field = f"{path}.{name}"
        if not child.get("description"):
            yield field
        yield from undocumented(child, field)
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
