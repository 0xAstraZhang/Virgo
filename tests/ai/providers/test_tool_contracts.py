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
from virgo.tools.output import MAX_BYTES, MAX_LINES, save_output

from tests.support import SUPPORT
from tests.support.anthropic import block_events, message_end, message_start
from tests.support.diagnostics import chained_error
from tests.support.harness import read_all_output, run_tool, run_turn, tool_results, wait_until
from tests.support.http import bypass_proxies, fake_api, sse
from tests.support.sdk_streams import chat_chunk, text_reply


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


def capture_request(server, api, context, *, vision=True):
    server.update(status=400, body=b'{"error":{"message":"request captured"}}')
    model = Model(api, "fixture", api, base_url=server["url"], vision=vision,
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
def test_repeated_saved_output_page_on_wire(make_session, server, api):
    session = make_session(refresh_models=False)
    record = save_output("a page of plain text\n" * 400, session.cwd, "fixture",
                         execution_context=session.main.execution_context)
    args = {"output_id": record.id, "byte_offset": 0, "byte_limit": 4096}
    run_turn(session, "Read the same page twice",
             faux.reply(tools=[("read_output", args, "page1"), ("read_output", args, "page2")]), "done")
    first, repeated = tool_results(session)
    assert len(first.content) == 2 and first.content == repeated.content
    assert "next_offset=4096" in first.content[0].text
    wire = capture_request(server, api, session.main.request_context(session.main.messages[:-1]))
    page, reference = wire_receipts(wire, api)
    assert first.content[0].text in page and first.content[1].text in page
    assert "page1" in reference and len(reference.encode()) < 128


def oversized_receipt(session, server, api, result):
    assert not result.is_error, result.text()
    wire = capture_request(server, api, session.main.request_context(session.main.messages[:-1]))
    text, = wire_receipts(wire, api)
    assert len(text.encode()) <= MAX_BYTES and len(text.splitlines()) <= MAX_LINES
    identifier = result.details["output_id"]
    assert text == result.text() and identifier in text
    return json.loads(read_all_output(session, identifier))


@pytest.mark.parametrize("api", PROVIDER_APIS)
def test_oversized_search_receipt_on_wire(make_session, server, api, monkeypatch):
    rows = [{"url": f"https://example.org/{i}/" + "x" * 8000, "title": "標" * 300, "snippet": "🐍" * 1000}
            for i in range(5)]
    html = "".join(f'<a class="result__a" href="{r["url"]}">{r["title"]}</a>'
                   f'<a class="result__snippet">{r["snippet"]}</a>' for r in rows)
    session = make_session(refresh_models=False, settings={"execution": {"mode": "workspace-edit"}})
    with fake_api(body=html.encode(), content_type="text/html") as endpoint:
        monkeypatch.setattr("virgo.tools.web.DUCKDUCKGO_URL", endpoint["url"])
        result = run_tool(session, "Search", "web_search", {"query": "five"})
    assert len(endpoint["requests"]) == 1
    saved = oversized_receipt(session, server, api, result)
    assert saved["retrieved_at"]
    assert saved == {"query": "five", "backend": "duckduckgo", "retrieved_at": saved["retrieved_at"], "results": rows}


@pytest.mark.parametrize("api", PROVIDER_APIS)
def test_oversized_resource_receipt_on_wire(make_session, server, api):
    sample = '界"\\'
    uri = "schema://local/large"
    session = make_session(refresh_models=False, settings={
        "execution": {"mode": "workspace-edit"},
        "mcpServers": {"schemas": {"command": sys.executable, "args": [str(SUPPORT / "mcp_resource_peer.py"), sample]}},
    })
    wait_until(lambda: session.tool("read_mcp_resource"))
    result = run_tool(session, "Read the resource", "read_mcp_resource", {"server": "schemas", "uri": uri})
    saved = oversized_receipt(session, server, api, result)
    assert saved["contents"] == [{"uri": uri, "text": sample * 40_000}]
    assert {key: saved[key] for key in ("resultType", "cacheScope", "ttlMs")} == {
        "resultType": "complete", "cacheScope": "private", "ttlMs": 0,
    }


@pytest.fixture
def resource_fixture(make_session, project):
    uri = "schema://local/fixture"
    session = make_session(refresh_models=False, settings={
        "execution": {"mode": "workspace-edit"},
        "mcpServers": {"schemas": {"command": sys.executable, "args": [str(SUPPORT / "mcp_resource_peer.py")]}},
    })
    wait_until(lambda: session.tool("read_mcp_resource"))

    def invoke(contents, **fields):
        data = {**fields, "contents": [{"uri": uri, **item} for item in contents]}
        (project / "resource.json").write_text(json.dumps(data), encoding="utf-8")
        return run_tool(session, "Read the resource", "read_mcp_resource", {"server": "schemas", "uri": uri})

    return session, invoke


@pytest.mark.parametrize("vision", [True, False])
def test_mixed_resource_receipt_preserves_metadata_and_binary_ids_on_wire(resource_fixture, server, pixel_png, vision):
    session, invoke = resource_fixture
    body = '界"\u2028\\' * 20_000
    result = invoke([{"text": body, "mimeType": "text/plain", "_meta": {"language": "zh"}},
                     {"blob": pixel_png, "mimeType": "image/png"},
                     {"blob": "AAEC", "mimeType": "application/octet-stream"}], _meta={"version": 7})
    assert not result.is_error, result.text()
    wire = capture_request(server, "openai-responses", session.main.request_context(session.main.messages[:-1]),
                           vision=vision)
    output, = wire_receipts(wire, "openai-responses")
    if vision:
        text, image = output
        assert image["image_url"] == f"data:image/png;base64,{pixel_png}"
        output = text["text"]
    else:
        assert output.endswith("[image omitted: fixture does not accept images]")
    preview = result.content[0].text
    assert preview in output and len(preview.encode()) <= MAX_BYTES and len(preview.splitlines()) <= MAX_LINES
    identifier = result.details["output_id"]
    assert identifier in preview
    saved = json.loads(read_all_output(session, identifier))
    assert saved["_meta"] == {"version": 7}
    entry, image, binary = saved["contents"]
    assert entry["text"] == body and entry["mimeType"] == "text/plain" and entry["_meta"] == {"language": "zh"}
    assert image["image_index"] == 0 and image["base64_chars"] == len(pixel_png)
    assert binary["encoding"] == "base64" and binary["base64_chars"] == 4
    assert result.details["output_ids"] == [identifier, binary["output_id"]]
    assert read_all_output(session, binary["output_id"]) == "AAEC"


@pytest.mark.parametrize(("unit", "extra"), [("bytes", 0), ("bytes", 1), ("lines", 0), ("lines", 1)])
def test_resource_receipt_at_serialized_limits(resource_fixture, server, unit, extra):
    session, invoke = resource_fixture
    base = invoke([{"text": ""}]).text()
    body = ("x" * (MAX_BYTES - len(base.encode()) + extra) if unit == "bytes"
            else "\u2028" * (MAX_LINES - 1 + extra))
    result = invoke([{"text": body}])
    assert not result.is_error, result.text()
    wire = capture_request(server, "openai", session.main.request_context(session.main.messages[:-1]))
    visible = wire_receipts(wire, "openai")[-1]
    assert len(visible.encode()) <= MAX_BYTES and len(visible.splitlines()) <= MAX_LINES
    if not extra:
        receipt = json.loads(visible)
        assert "output_id" not in result.details and not list(session.main.execution_context.outputs.directory.glob("*.log"))
        assert receipt["contents"][0]["text"] == body
        assert (len(visible.encode()) == MAX_BYTES if unit == "bytes" else len(visible.splitlines()) == MAX_LINES)
    else:
        identifier = result.details["output_id"]
        assert identifier in visible
        saved = json.loads(read_all_output(session, identifier))
        assert saved["contents"][0]["text"] == body


def test_resource_metadata_and_full_collection_remain_recoverable(resource_fixture, server):
    session, invoke = resource_fixture
    metadata = {"large": "界" * MAX_BYTES}
    count = 800
    items = [{"text": "first", "mimeType": "text/plain", "_meta": metadata}, *[{"text": str(n)} for n in range(count)]]
    saved = oversized_receipt(session, server, "openai", invoke(items, _meta=metadata))
    assert saved["_meta"] == saved["contents"][0]["_meta"] == metadata
    assert [item["text"] for item in saved["contents"]] == [item["text"] for item in items]
    assert saved["contents"][0]["mimeType"] == "text/plain"


def test_failed_resource_spill_keeps_error_and_image_without_replay(resource_fixture, server, pixel_png, monkeypatch):
    session, invoke = resource_fixture

    def disk_full(*_):
        raise OSError("fixture disk full")

    monkeypatch.setattr(session.main.execution_context.outputs, "create", disk_full)
    result = invoke([{"text": "x" * MAX_BYTES}, {"blob": pixel_png, "mimeType": "image/png"}])
    assert result.is_error and "output_id" not in result.details and result.details["error"]
    wire = capture_request(server, "openai-responses", session.main.request_context(session.main.messages[:-1]))
    output, = wire_receipts(wire, "openai-responses")
    assert "already ran" in output[0]["text"] and output[-1]["text"] == "[Tool result: failed]"
    assert output[1]["image_url"] == f"data:image/png;base64,{pixel_png}"
    assert (session.cwd / "resource-reads").read_text().splitlines() == ["schema://local/fixture"]


def test_repeated_resource_reads_reference_original_on_wire(resource_fixture, server):
    session, _ = resource_fixture
    uri, sample = "schema://local/fixture", "x" * 800
    (session.cwd / "resource.json").write_text(json.dumps({"contents": [{"uri": uri, "text": sample}]}))
    call = ("read_mcp_resource", {"server": "schemas", "uri": uri})
    run_turn(session, "Read twice", call, call, "done")
    wire = capture_request(server, "openai", session.main.request_context(session.main.messages[:-1]))
    first, second = wire_receipts(wire, "openai")
    assert json.loads(first)["contents"][0]["text"] == sample
    assert tool_results(session)[0].tool_call_id in second and "same text as read_mcp_resource" in second


@pytest.mark.parametrize("api", PROVIDER_APIS)
def test_evidence_for_counting_and_output_offsets_on_wire(api, make_session, project, server):
    session = make_session(refresh_models=False, extensions=False)
    (project / "notes").write_bytes(b"tag tag\ntag\n")
    (project / "opaque").write_bytes(b"tag\x00end")
    run_tool(session, "Count hits", "grep", {"pattern": "tag", "mode": "count"})
    run_tool(session, "Inspect this file", "grep", {"path": "opaque", "pattern": "tag"})
    record = save_output("ready", project, "log", execution_context=session.main.execution_context)
    run_tool(session, "Check offset", "read_output", {"output_id": record.id, "byte_offset": 100})

    wire = capture_request(server, api, session.main.request_context(session.main.messages[:-1]))
    specs = {s["name"]: s for item in wire["tools"] for s in [item.get("function", item)]}
    grep = specs["grep"].get("parameters", specs["grep"].get("input_schema"))
    assert "matching lines" in grep["properties"]["mode"]["description"]
    assert "occurrences" in grep["properties"]["mode"]["description"]
    count, binary, past_end = wire_receipts(wire, api)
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
        assert receipt == ("[Tool result: failed]" if failed and api != "anthropic" else "(no output)")
    assert "ui-only-fixture" not in str(wire)


@pytest.mark.parametrize("api", PROVIDER_APIS)
def test_provider_receipts_distinguish_live_stopping_undelivered_and_paged(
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
        run_tool(session, "Page", "read", {"path": "existing.txt", "byte_limit": 4})
        history = list(session.main.messages)
    finally:
        release_child.set()

    wire = capture_request(server, api, Context("", history))
    started, stopping, undelivered, page = wire_receipts(wire, api)
    assert child in started and job in started
    assert job in stopping and "stop requested" in stopping.lower() and "release" in stopping.lower()
    assert "not_delivered" in undelivered and "closed" in undelivered.lower()
    assert (project / "existing.txt").read_text() == "retained fixture text"
    assert "reta" in page and "byte_offset=4" in page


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
    invoke("read", path="data", byte_offset=6)
    invoke("read", path="data", byte_offset=100)
    assert (project / "data").read_bytes() == b"abcdef"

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
    assert "cursor" in tools["grep"]["properties"]["cursor"]["description"]
    receipts = {}
    for name, body in zip(calls, wire_receipts(wire, api), strict=True):
        receipts.setdefault(name, []).append(body)
    assert all("incomplete" in receipts[name][0].lower() for name in ("glob", "grep"))
    assert "old_text" in receipts["edit"][0]
    assert "End of file" in receipts["read"][0] and "6-byte" in receipts["read"][1]
    assert "cursor=" in receipts["grep"][1] and "rows:2:hit two" in receipts["grep"][2]
    assert identifier in receipts["report"][0] and len(receipts["report"][0].encode()) <= MAX_BYTES
    assert "31 " in receipts["read_output"][0]


def tool_call_reply(api, calls):
    if api == "openai":
        tools = [{"index": i, "id": call_id, "type": "function",
                  "function": {"name": name, "arguments": json.dumps(args)}} for i, (call_id, name, args) in enumerate(calls)]
        return sse([chat_chunk({"tool_calls": tools}), chat_chunk({}, finish="tool_calls")])
    [(call_id, name, args)] = calls
    block = {"type": "tool_use", "id": call_id, "name": name, "input": {}}
    delta = {"type": "input_json_delta", "partial_json": json.dumps(args)}
    return sse([message_start(model="wire-test", message_id="reply-1", input_tokens=10, output_tokens=1),
                *block_events(0, block, delta), *message_end("tool_use", 10)], named=True)


def test_chat_request_follows_parallel_reads_with_one_attachment(make_session, monkeypatch, project, pixel_png):
    bypass_proxies(monkeypatch)
    (project / "notes.txt").write_text("some notes")
    calls = [("pic", "read", {"path": "pixel.png"}), ("notes", "read", {"path": "notes.txt"})]
    with fake_api(replies=[{"body": tool_call_reply("openai", calls)},
                           {"body": b"".join(text_reply("openai", "done"))}]) as server:
        session = make_session(refresh_models=False, persist=True, settings={
            "compaction": {"enabled": False}, "retry": {"maxRetries": 0},
        })
        session.model = session.main.model = Model("wire-test", "reader", "openai", base_url=server["url"], options={"apiKey": "test"})
        session.prompt("Read both files")
    requests = [entry["json"] for entry in server["requests"]]
    assert session.main.agent.last_text == "done"
    assert len(requests) == 2
    assert [m.text() for m in session.main.messages if isinstance(m, UserMessage)] == ["Read both files"]
    tail = requests[1]["messages"][-4:]
    assert [m["role"] for m in tail] == ["assistant", "tool", "tool", "user"]
    call, picture, notes, attachment = tail
    assert [c["id"] for c in call["tool_calls"]] == ["pic", "notes"]
    assert picture == {"role": "tool", "tool_call_id": "pic", "content": "Image: pixel.png (image/png, 67 bytes, 1x1)"}
    assert notes["role"] == "tool" and notes["tool_call_id"] == "notes" and "some notes" in notes["content"]
    assert attachment == {"role": "user", "content": [
        {"type": "text", "text": "Image from tool call pic."},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{pixel_png}"}},
    ]}


@pytest.mark.parametrize("api", ["openai", "anthropic"])
@pytest.mark.parametrize("outcome", ["success", "recovered", "failed"])
def test_tool_outcome_reaches_provider_once(make_session, monkeypatch, api, outcome):
    bypass_proxies(monkeypatch)

    def probe(*_):
        if outcome == "success":
            return ToolResult.text("backend is healthy")
        raise chained_error("backend operation failed", FileNotFoundError("backend adapter manifest is missing"))

    reply = {"body": b"".join(text_reply(api, "Complete."))}
    with fake_api(replies=[{"body": tool_call_reply(api, [("probe-call", "probe_backend", {})])}, reply, reply]) as server:
        session = make_session(refresh_models=False, settings={"compaction": {"enabled": False}, "retry": {"maxRetries": 0}})
        session.model = session.main.model = Model("wire-test", "wire-test", api, base_url=server["url"], options={"apiKey": "test"})
        session.register_tool(AgentTool("probe_backend", "Check the backend.", {"type": "object"}, probe, side_effect="read"))
        if outcome == "recovered":
            session.bus.on("tool_result", lambda *_: ToolResult.text("backend recovered by result hook"))
        session.prompt("Check the backend once.")
        assert session.main.agent.last_text == "Complete." and not session.wakeups and not session.run_pending()
        assert len(server["requests"]) == 2
        [result] = tool_results(session)
        wire = server["requests"][1]["json"]
        [visible] = wire_receipts(wire, api)
        assert result.is_error is (outcome == "failed")
        if api == "anthropic":
            block = wire["messages"][-1]["content"][0]
            assert block["tool_use_id"] == result.tool_call_id and block["is_error"] is result.is_error
        else:
            assert wire["messages"][-1]["tool_call_id"] == result.tool_call_id
        if outcome == "failed":
            assert "backend operation failed" in visible
            assert ("[Tool result: failed]" in visible) is (api == "openai")
        else:
            assert visible == ("backend recovered by result hook" if outcome == "recovered" else "backend is healthy")
        if outcome != "success":
            error = result.details["error"] if result.is_error else result.details["related_errors"][0]
            record = session.diagnostics.lookup(error["error_id"])
            assert record["cause_chain"][-1]["message"] == "backend adapter manifest is missing"
            assert record["error_id"] not in visible and record["log_path"] not in visible
        session.prompt("Reply briefly.")
        requests = [entry["json"] for entry in server["requests"]]
        assert len(requests) == 3
        for earlier, later in zip(requests, requests[1:], strict=False):
            assert earlier.get("system") == later.get("system") and earlier["tools"] == later["tools"]
            assert later["messages"][:len(earlier["messages"])] == earlier["messages"]
