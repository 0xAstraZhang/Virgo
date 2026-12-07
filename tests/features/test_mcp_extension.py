"""MCP is a built-in Host extension on the official SDK with lazy SDK loading."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from virgo.agent import AgentTool, ToolContext
from virgo.ai.providers import anthropic, codex, faux, openai, responses
from virgo.ai.types import Context, ImageContent, Model, StreamOptions, TextContent, ToolResultMessage
from virgo.execution import HostContext
from virgo.execution_types import FileAccessDenied
from virgo.extensions import mcp as mcp_ext
from virgo.extensions.mcp import transport
from virgo.extensions.mcp.discovery import ToolDiscovery
from virgo.harness.extensions import ExtensionAPI
from virgo.output_store import OutputPipe
from virgo.tools.output import MAX_BYTES, MAX_LINES

from tests.support import SUPPORT
from tests.support.harness import RecordingUI, calls, run_turn, tool_reply, tool_results, wait_until
from tests.support.http import FixtureHandler, LoopbackHTTPServer, bypass_proxies
from tests.support.terminal import PtyClient

SERVER = SUPPORT / "mcp_echo_server.py"
REPORT = "mcp__echo__report"


def peer_args(name, *args):
    return [str(SUPPORT / "mcp_stdio_peer.py"), name, *args]


def write_servers(path, **servers):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def stdio(*args, command=sys.executable, **fields):
    return {"command": command, "args": list(args), **fields}


@pytest.fixture
def report_session(make_session, project):
    write_servers(project / ".virgo" / "mcp.json", echo=stdio(*peer_args("report")))
    session = make_session()
    wait_until(lambda: session.tool(REPORT) is not None)
    return session


def set_report(session, *content, **fields):
    (session.cwd / "response.json").write_text(json.dumps({"content": content, **fields}), encoding="utf-8")


def _ctx(runtime, **kwargs):
    return ToolContext("report", runtime.cwd, runtime.agent.signal, runtime.name, origin=runtime.origin, **kwargs)


def _output_id(preview):
    assert len(preview.encode()) <= MAX_BYTES and len(preview.splitlines()) <= MAX_LINES
    assert "Use read, grep, or shell tools" in preview
    [identifier] = re.findall(r"\bout_[0-9a-f]+\b", preview)
    return identifier


def _remote_tool(session):
    tool = session.tool("mcp__remote__update")
    assert tool is not None, session.tool("mcp_status").execute({}, ToolContext("s", session.cwd, threading.Event())).as_text()
    return tool


def _remote_state(session):
    return session.tool("mcp_status").execute({}, ToolContext("s", session.cwd, threading.Event())).details["mcp_status"][0]["state"]


def _serialized_requests(ctx):
    for api, adapter in (("openai", openai), ("openai-responses", responses),
                         ("openai-codex", codex), ("anthropic", anthropic)):
        yield api, adapter.build_params(Model(api, "fixture", api), ctx, StreamOptions())


class _MCPPeer(LoopbackHTTPServer):
    """Wire peer with observable requests, TCP connections and controllable failure modes."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _MCPHandler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.requests, self.connections, self.feeds = [], set(), {}
        self.call_started, self.stopping = threading.Event(), threading.Event()
        self.mode, self.error_message = "ok", ""
        self.capabilities = {"tools": {}}
        self.tools = [{"name": "update", "inputSchema": {"type": "object", "properties": {}}}]

    def config(self, transport_type):
        return {"url": f"{self.url}/{transport_type}", "type": transport_type, "timeout": 4, "callTimeout": 6}


class _MCPHandler(FixtureHandler):
    protocol_version = "HTTP/1.1"
    server: _MCPPeer

    def handle(self):
        self.server.connections.add(self.connection)
        try:
            super().handle()
        except ConnectionError:
            pass
        finally:
            self.server.connections.discard(self.connection)

    def reply(self, status, body=b"", **headers):
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def event_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_GET(self):
        self.server.requests.append(("GET", self.path, {k.lower(): v for k, v in self.headers.items()}))
        if urlsplit(self.path).path != "/sse":
            self.reply(405)
            return
        feed = queue.Queue()
        endpoint = f"/messages/{id(feed)}" + (f"?{q}" if (q := urlsplit(self.path).query) else "")
        self.server.feeds[endpoint] = feed
        try:
            self.event_stream()
            self.wfile.write(f"event: endpoint\ndata: {endpoint}\n\n".encode())
            while not self.server.stopping.is_set():
                try:
                    data = feed.get(timeout=0.05)
                except queue.Empty:
                    data = b": keepalive\n\n"
                if data is None:
                    break
                self.wfile.write(data)
        finally:
            del self.server.feeds[endpoint]

    def do_DELETE(self):
        self.server.requests.append(("DELETE", self.path, dict(self.headers)))
        if self.server.mode == "hang-delete":
            self.stalled()
        else:
            self.reply(204)

    def stalled(self):
        self.event_stream()
        while not self.server.stopping.wait(0.05):
            self.wfile.write(b": waiting\n\n")

    def do_POST(self):
        req = self.read_json()
        method = req["method"]
        self.server.requests.append((method, self.path, {k.lower(): v for k, v in self.headers.items()}))
        if "id" not in req:
            self.reply(202)
            return
        feed = self.server.feeds.get(self.path)
        message, headers = {"jsonrpc": "2.0", "id": req["id"]}, {}
        if method == "initialize":
            if self.server.mode == "hang-init":
                self.stalled()
                return
            headers["Mcp-Session-Id"] = "stateful-test-session"
            result = {"protocolVersion": req["params"]["protocolVersion"], "capabilities": self.server.capabilities,
                      "serverInfo": {"name": "peer", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": self.server.tools}
        elif method == "resources/list":
            result = {"resources": []}
        else:
            assert method == "tools/call"
            self.server.call_started.set()
            mode = self.server.mode
            if mode == "expire":
                assert self.headers["Mcp-Session-Id"] == "stateful-test-session"
                self.reply(404)
                return
            if mode == "redirect" and self.path != "/replayed":
                self.reply(307, Location="/replayed")
                return
            if mode == "crash":
                if feed is not None:
                    feed.put(None)
                self.close_connection = True
                return
            if mode == "hang":
                self.reply(202) if feed is not None else self.stalled()
                return
            result = {"content": [{"type": "text", "text": self.server.error_message or "updated"}],
                      "isError": mode == "tool-error"}
        if self.server.mode == "rpc-error" or (method == "initialize" and self.server.mode == "bad-init"):
            message["error"] = {"code": -32602, "message": self.server.error_message}
        else:
            message["result"] = result
        body = json.dumps(message).encode()
        if feed is None:
            self.reply(200, body, **{"Content-Type": "application/json", **headers})
        else:
            feed.put(b"event: message\ndata: " + body + b"\n\n")
            self.reply(202)


@pytest.fixture
def mcp_peer(monkeypatch):
    bypass_proxies(monkeypatch)
    with _MCPPeer() as peer:
        thread = threading.Thread(target=peer.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield peer
        finally:
            peer.stopping.set()
            peer.shutdown()
            thread.join()


# ---------------------------------------------------------------------------
# Output bounding, spilling, structured fields & subagent store isolation
# ---------------------------------------------------------------------------


def test_mcp_output_bounding_structured_dedup_exact_limits_and_hook_recheck(report_session):
    session = report_session
    store = session.main.execution_context.outputs

    # 1. Mixed error result bounds oversized text before tool_result hooks while preserving sibling images.
    large, small = "x" * (MAX_BYTES + 1), "  keep this\n\n"
    set_report(session, {"type": "text", "text": small}, {"type": "image", "mimeType": "image/png", "data": "AQ=="},
               {"type": "text", "text": large}, {"type": "image", "mimeType": "image/jpeg", "data": "Ag=="}, isError=True)
    observed = []
    unsub = session.bus.on("tool_result", lambda res, *_: observed.append(list(res.content)))
    run_turn(session, "get report", tool_reply(REPORT, {}), "done", reset=True)
    unsub()
    [result] = tool_results(session)
    assert result.is_error and result.details["mcp"] and result.details["server"] == "echo"
    assert result.details["boundary"]["provider"] == "host" and observed[0] == result.content
    first, png, preview, jpeg = observed[0]
    assert (first, png, jpeg) == (TextContent(small), ImageContent("AQ==", "image/png"), ImageContent("Ag==", "image/jpeg"))
    rec_id = _output_id(preview.text)
    page = session.tool("read").execute({"path": str(store.lookup(rec_id))}, _ctx(session.main))
    assert page.as_text().startswith("1|" + large[:4000])

    # 2. Oversized structuredContent spills cleanly; structuredContent alongside summary is delivered once.
    data = {"title": "測試 " * MAX_LINES * 4}
    set_report(session, structuredContent=data)
    res_struct = session.tool(REPORT).execute({}, _ctx(session.main))
    rec_struct = store.lookup(_output_id(res_struct.as_text()))
    assert json.loads(store.read(rec_struct, limit=len(json.dumps(data, ensure_ascii=False).encode()))[0]) == data

    fields = {"next_cursor": "page2", "count": 5}
    set_report(session, {"type": "text", "text": "Five matches"}, structuredContent=fields)
    run_turn(session, "inspect", tool_reply(REPORT, {}), "ok")
    assert json.loads(tool_results(session)[-1].content[1].text) == fields
    set_report(session, {"type": "text", "text": "Five matches"},
               {"type": "text", "text": json.dumps(fields, indent=2, sort_keys=True)}, structuredContent=fields)
    run_turn(session, "inspect dup", tool_reply(REPORT, {}), "ok")
    assert len(tool_results(session)[-1].content) == 2

    # 3. Exact-limit and empty results never create output log files.
    before_logs = set(store.directory.glob("*.log"))
    exact = " \n" * (MAX_LINES - 3)
    metadata = json.dumps({"uri": "file:///empty", "mime_type": None}) + "\n"
    exact += " " * (MAX_BYTES - len(exact) - len(metadata) - 2)
    set_report(session, {"type": "text", "text": exact}, {"type": "text", "text": ""},
               {"type": "resource", "resource": {"uri": "file:///empty", "text": ""}})
    assert session.tool(REPORT).execute({}, _ctx(session.main)).content == [TextContent(exact), TextContent(""), TextContent(metadata)]
    set_report(session)
    assert session.tool(REPORT).execute({}, ToolContext("direct", session.cwd, threading.Event())).content == [TextContent("(no content)")]
    assert set(store.directory.glob("*.log")) == before_logs

    # 4. If a tool_result hook expands a small block past MAX_BYTES, the harness re-bounds and spills it.
    set_report(session, {"type": "text", "text": "small"})
    unsub2 = session.bus.on("tool_result", lambda res, ev, _: setattr(res.content[0], "text", "changed" * MAX_BYTES) if ev.tool_name == REPORT else None)
    try:
        run_turn(session, "hook expand", tool_reply(REPORT, {}), "done", reset=True)
        assert _output_id(tool_results(session)[-1].text())
    finally:
        unsub2()


def test_mcp_subagent_store_isolation_and_spill_failure_boundaries(report_session, monkeypatch):
    session = report_session
    child = session.create_runtime("worker", "subagent", parent=session.main)
    try:
        session.new_session()
        lines = "ok\n" * (MAX_LINES + 1)
        resource = "資" * (MAX_BYTES // 3 + 1)
        set_report(session, {"type": "text", "text": lines},
                   {"type": "resource", "resource": {"uri": "file:///report", "text": resource}})
        session.set_language("zh-CN", persist=False)
        result = session.tool(REPORT).execute({}, _ctx(child))
        assert not result.is_error
        child_store = child.execution_context.outputs
        ids = [_output_id(block.text) for block in result.content]
        assert len(set(ids)) == 2 and {p.stem for p in child_store.directory.glob("*.log")} == set(ids)
        assert not list(session.main.execution_context.outputs.directory.glob("*.log"))
        for rec_id in ids:
            with pytest.raises(FileAccessDenied):
                session.main.execution_context.outputs.lookup(rec_id)
    finally:
        session.release_runtime(child)

    # Spill failures (missing/wrong origin, storage error, partial write) preserve sibling blocks, report dispatch, and leave no partial log.
    for failure in ("no origin", "invalid origin", "storage error", "partial write"):
        with monkeypatch.context() as mp:
            caller = _ctx(session.main)
            if failure == "storage error":
                mp.setattr(session.main.execution_context.outputs, "create", lambda _: (_ for _ in ()).throw(OSError("disk full")))
            elif failure == "partial write":
                orig_write = OutputPipe.write
                mp.setattr(OutputPipe, "write", lambda stream, data, w=orig_write: (w(stream, data[:100]), (_ for _ in ()).throw(OSError("disk full"))))
            elif failure == "invalid origin":
                caller.agent = "wrong-runtime"
            else:
                caller.origin = None
            set_report(session, {"type": "text", "text": "first"}, {"type": "text", "text": "private response " * 4000},
                       {"type": "image", "mimeType": "image/png", "data": "AQ=="})
            res = session.tool(REPORT).execute({}, caller)
            assert res.is_error and res.content[0] == TextContent("first") and res.content[2] == ImageContent("AQ==", "image/png")
            msg = res.content[1].text.lower()
            assert "already ran" in msg and "private response" not in msg and len(msg.encode()) <= MAX_BYTES
            assert res.details["boundary"]["payload_started"]
            assert not list(session.main.execution_context.outputs.directory.glob("*.log"))


# ---------------------------------------------------------------------------
# Built-in extension lifecycle, trust boundaries, config & stdio tools
# ---------------------------------------------------------------------------


def test_mcp_builtin_lazy_sdk_and_dynamic_status(make_session, project, tmp_path):
    probe = subprocess.run(
        [sys.executable, "-c",
         f"import sys; from virgo.harness.session import AgentSession\n"
         f"s = AgentSession({str(project)!r}, model='faux/test', session=None, refresh_models=False, settings={{'execution': {{'mode': 'no-limit'}}}})\n"
         f"try:\n    assert 'builtin:mcp' in s.loaded_extensions and s.commands.get('mcp') is not None\n"
         f"    assert s.tool('mcp_status') is None and 'mcp' not in sys.modules\n"
         f"finally:\n    s.shutdown()\n"],
        env={**os.environ, "VIRGO_HOME": str(tmp_path / "clean-home")}, capture_output=True, text=True, check=False,
    )
    assert probe.returncode == 0, f"stdout={probe.stdout}\nstderr={probe.stderr}"

    session = make_session(settings={"execution": {"mode": "no-limit"}})
    assert session.commands.get("mcp") is not None and session.tool("mcp_status") is None
    session.prompt("/mcp")
    assert "No MCP servers configured" in session.ui.text

    cfg = Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json"
    write_servers(cfg, echo=stdio(command="/nonexistent/mcp-server", timeout=5))
    session.prompt("/mcp reconnect")
    status = session.tool("mcp_status").execute({}, ToolContext("st", project, threading.Event())).as_text()
    assert '"server": "echo"' in status and '"state": "unavailable"' in status

    write_servers(cfg)
    session.prompt("/mcp reconnect")
    assert session.tool("mcp_status") is None


def test_mcp_trust_disable_override_and_malformed_configs(make_session, project):
    write_servers(Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json", echo=stdio(str(SERVER)))

    for kwargs in ({"extensions": False}, {"settings": {"execution": {"mode": "no-limit"}, "extensions": {"mcp": {"enabled": False}}}}):
        s = make_session(**kwargs)
        assert s.commands.get("mcp") is None and s.tool("mcp__echo__echo") is None

    with pytest.raises(ValueError, match="Legacy 'plugins' settings are retired"):
        make_session(settings={"plugins": {"mcp": {"enabled": True}}})
    with pytest.raises(ValueError, match="Legacy 'features' settings are retired"):
        make_session(settings={"features": {"mcp": True}})

    # Untrusted project settings cannot disable built-in mcp; untrusted .virgo/mcp.json is ignored with warning.
    (project / ".virgo").mkdir(parents=True, exist_ok=True)
    (project / ".virgo" / "settings.json").write_text(json.dumps({"extensions": {"mcp": {"enabled": False}}}), encoding="utf-8")
    untrusted = make_session(trust_project_extensions=False, settings={"execution": {"mode": "no-limit"}})
    wait_until(lambda: untrusted.tool("mcp__echo__echo") is not None)
    (project / ".virgo" / "settings.json").unlink()

    write_servers(Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json")
    write_servers(project / ".virgo" / "mcp.json", proj=stdio(str(SERVER)))
    ui = RecordingUI()
    s_proj = make_session(ui=ui, trust_project_extensions=False)
    assert s_proj.tool("mcp__proj__echo") is None and "untrusted project .virgo/mcp.json" in ui.text

    # Malformed .virgo/mcp.json degrades cleanly without breaking /mcp.
    (project / ".virgo" / "mcp.json").write_text("[]", encoding="utf-8")
    s_bad = make_session(trust_project_extensions=True)
    assert "mcp: invalid" in s_bad.ui.text and s_bad.commands.get("mcp") is not None and s_bad.tool("mcp_status") is None

    # User override ~/.virgo/extensions/mcp.py replaces built-in mcp cleanly.
    user_ext = Path(os.environ["VIRGO_HOME"]) / "extensions"
    user_ext.mkdir(parents=True, exist_ok=True)
    (user_ext / "mcp.py").write_text("def setup(api):\n    api.register_command('mcp', lambda s, a: api.ui.print('custom mcp'), 'c')\n")
    overridden = make_session(settings={"execution": {"mode": "no-limit"}})
    assert "user:mcp" in overridden.loaded_extensions and "builtin:mcp" not in overridden.loaded_extensions
    overridden.prompt("/mcp")
    assert "custom mcp" in overridden.ui.text


def test_mcp_exposes_rebinds_skips_bad_schemas_and_disambiguates_collisions(make_session, project):
    # 1. Tool execution, mcp_status, reconnect removal/re-add.
    config = project / ".virgo" / "mcp.json"
    write_servers(config, echo=stdio(str(SERVER)))
    session = make_session(
        faux.reply(tools=[("mcp__echo__echo", {"text": "hello mcp"}), ("mcp__echo__add", {"a": 1, "b": 2})]),
        "ok", trust_project_extensions=True, settings={"execution": {"mode": "no-limit"}}, first_prompt="use mcp",
    )
    assert "mcp__echo__echo" in calls()[0]["tools"]
    assert [m.text() for m in tool_results(session)] == ["hello mcp", "3"]
    ctx = ToolContext("direct", project, threading.Event())
    direct = session.tool("mcp__echo__add").execute({"a": 20, "b": 30}, ctx)
    assert direct.as_text() == "50" and direct.details["boundary"]["provider"] == "host"
    assert '"state": "ready"' in session.tool("mcp_status").execute({"server": "echo"}, ctx).as_text()
    assert session.tool("mcp_status").execute({"server": "missing"}, ctx).is_error

    write_servers(config)
    session.prompt("/mcp reconnect")
    assert session.tool("mcp__echo__add") is None and session.tool("mcp_status") is None

    # 2. Unsupported schemas are skipped and reported in mcp_status.
    write_servers(config, echo=stdio(*peer_args("schema")))
    session.prompt("/mcp reconnect")
    assert session.tool("mcp__echo__good") is not None and session.tool("mcp__echo__bad") is None
    assert set(json.loads(session.tool("mcp_status").execute({}, ctx).as_text())["servers"][0]["skipped_tools"]) == {"bad", "constraint"}

    # 3. Long/punctuation-colliding tool names are disambiguated <=64 chars and excludeTools filters matches.
    prefix = "create_pull_request_review_comment_for_enterprise_repository_"
    write_servers(config, col=stdio(*peer_args("collision", prefix), excludeTools=["secret_*"]))
    session.prompt("/mcp reconnect")
    col_tools = [t for t in session.tools_for("main") if t.name.startswith("mcp__col__")]
    assert len(col_tools) == 4 and all(len(t.name) <= 64 for t in col_tools)
    assert not any("secret_admin" in t.name for t in col_tools)
    assert {t.execute({}, ctx).as_text() for t in col_tools} == {f"{prefix}alpha", f"{prefix}beta", "foo.bar", "foo_bar"}


def test_mcp_colliding_server_names_are_order_independent_across_reconnect(make_session, project):
    cfg = Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json"

    def set_delays(dot, under):
        write_servers(cfg, **{
            name: {"command": sys.executable, "args": peer_args("tagged"),
                   "env": {"SERVER_TAG": tag, "HANDSHAKE_DELAY": delay}}
            for name, tag, delay in (("prod.api", "dot", dot), ("prod_api", "under", under))
        })

    set_delays("0.3", "0")
    session = make_session(settings={"execution": {"mode": "no-limit"}})
    ctx = ToolContext("c", project, threading.Event())
    assert session.tool("mcp__prod_api__update") is None
    before_tools = [t for t in session.tools_for("main") if t.name.startswith("mcp__prod_api__update_")]
    before_map = {t.name: t.execute({}, ctx).as_text() for t in before_tools}
    assert set(before_map.values()) == {"dot", "under"}

    set_delays("0", "0.3")
    session.prompt("/mcp reconnect")
    after_tools = [t for t in session.tools_for("main") if t.name.startswith("mcp__prod_api__update_")]
    assert {t.name: t.execute({}, ctx).as_text() for t in after_tools} == before_map


def test_mcp_spontaneous_exit_crash_stderr_and_bounded_startup(make_session, project, tmp_path):
    # 1. Spontaneous server exit marks unavailable and reaps threads automatically.
    write_servers(project / ".virgo" / "mcp.json", echo=stdio(*peer_args("exit")))
    s_exit = make_session(trust_project_extensions=True)
    ctx = ToolContext("st", project, threading.Event())
    assert s_exit.tool("mcp__echo__echo") is not None
    time.sleep(0.6)
    assert s_exit.tool("mcp__echo__echo").execute({}, ctx).is_error
    assert '"state": "unavailable"' in s_exit.tool("mcp_status").execute({}, ctx).as_text()
    assert not [t.name for t in threading.enumerate() if t.name.startswith("mcp-echo")]

    # 2. Startup crash redacts env secrets in stderr diagnostics; tool crash retains stderr in diagnostics.
    secret = "ghp_super_secret_token_98765"
    crasher = tmp_path / "crash_server.py"
    crasher.write_text("import os, sys\nsys.stderr.write(f'startup boom token={os.environ.get(\"API_TOKEN\")}\\n')\nsys.exit(2)\n")
    write_servers(project / ".virgo" / "mcp.json",
                  crash=stdio(str(crasher), env={"API_TOKEN": secret}, timeout=5),
                  echo=stdio(*peer_args("crash")))
    s_crash = make_session(("mcp__echo__boom", {}), "done", trust_project_extensions=True, first_prompt="Trigger crash")
    connect_recs = [r for r in s_crash.diagnostics.recent() if r["phase"] == "mcp.connect"]
    assert connect_recs and "startup boom" in json.dumps(connect_recs) and secret not in json.dumps(connect_recs)
    failed = tool_results(s_crash)[-1]
    assert failed.is_error and "mcp-real-stderr-sentinel" in s_crash.diagnostics.lookup(failed.details["error"]["error_id"])["context"]["stderr"]

    # 3. Hanging server never blocks cold start past grace window and cancels cleanly on shutdown.
    hang = tmp_path / "hang_mcp.py"
    hang.write_text("import time\ntime.sleep(60)\n")
    write_servers(project / ".virgo" / "mcp.json", fast=stdio(str(SERVER)), slow=stdio(str(hang), timeout=30))
    started = time.monotonic()
    s_hang = make_session(trust_project_extensions=True, settings={"execution": {"mode": "no-limit"}})
    assert time.monotonic() - started < 5.0 and s_hang.tool("mcp__fast__echo") is not None
    by_name = {r["server"]: r for r in json.loads(s_hang.tool("mcp_status").execute({}, ctx).as_text())["servers"]}
    assert by_name["fast"]["state"] == "ready" and by_name["slow"]["state"] == "connecting"
    close_start = time.monotonic()
    s_hang.shutdown()
    assert time.monotonic() - close_start < 5.0
    assert not [t.name for t in threading.enumerate() if t.name.startswith("mcp-slow")]


def test_mcp_jsonrpc_error_keeps_connection_healthy_and_shared_across_subagents(make_session, project):
    write_servers(Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json", echo=stdio(*peer_args("pid")))
    session = make_session(settings={"execution": {"mode": "no-limit"}})
    ctx = ToolContext("call", project, threading.Event())
    ping = session.tool("mcp__echo__ping")
    bad = ping.execute({"fail": True}, ctx)
    assert bad.is_error and "Invalid params" in bad.as_text()
    assert '"state": "ready"' in session.tool("mcp_status").execute({"server": "echo"}, ctx).as_text()
    first_pid = ping.execute({"fail": False}, ctx).as_text()
    assert first_pid.isdigit()

    child1 = session.create_runtime("sub1", "subagent", parent=session.main)
    child2 = session.create_runtime("sub2", "subagent", parent=session.main)
    try:
        pid1 = next(t for t in child1.tools if t.name == "mcp__echo__ping").execute({}, _ctx(child1)).as_text()
        pid2 = next(t for t in child2.tools if t.name == "mcp__echo__ping").execute({}, _ctx(child2)).as_text()
        assert pid1 == pid2 == first_pid
    finally:
        session.release_runtime(child1)
        session.release_runtime(child2)


def test_mcp_config_precedence_reconnect_reload_and_call_timeout(make_session, project):
    home = Path(os.environ["VIRGO_HOME"])
    write_servers(home / "private" / "settings.json", svc={"command": "/nonexistent/user-cmd"})
    write_servers(project / ".virgo" / "mcp.json", svc=stdio(str(SERVER), includeTools=["echo"]))
    session = make_session(trust_project_extensions=True, settings={"execution": {"mode": "no-limit"}})
    assert session.tool("mcp__svc__echo") is not None and session.tool("mcp__svc__add") is None

    (project / ".virgo" / "mcp.json").unlink()
    write_servers(home / "private" / "settings.json", svc=stdio(*peer_args("slow"), callTimeout=0.25))
    session.prompt("/mcp reconnect")
    sleep_tool = session.tool("mcp__svc__sleep")
    aborted = threading.Event()
    aborted.set()
    cancel_res = sleep_tool.execute({}, ToolContext("cancel", project, aborted))
    assert cancel_res.is_error and cancel_res.details.get("cancelled") is True

    timeout_res = sleep_tool.execute({}, ToolContext("to", project, threading.Event()))
    assert timeout_res.is_error and "Remote outcome unknown" in timeout_res.as_text()
    assert json.loads(session.tool("mcp_status").execute({"server": "svc"}, ToolContext("s", project, threading.Event())).as_text())["servers"][0]["state"] == "ready"


def test_mcp_always_allow_tracks_stdio_and_url_config_fingerprints(mcp_peer, broker_session, monkeypatch):
    # 1. Stdio fingerprint stays byte-compatible and invalidates when server env changes.
    cfg_path = Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json"
    write_servers(cfg_path, echo=stdio(str(SERVER), env={"SERVER_TAG": "v1"}))
    ui = RecordingUI(["a", "n"])
    s = broker_session(("mcp__echo__add", {"a": 1, "b": 2}), ("mcp__echo__add", {"a": 3, "b": 4}),
                       "done", ui=ui, preset="workspace-edit", extensions=True, first_prompt="Add twice")
    assert [r.text() for r in tool_results(s)] == ["3", "7"] and len(ui.questions) == 1
    write_servers(cfg_path, echo=stdio(str(SERVER), env={"SERVER_TAG": "v2"}))
    s.prompt("/mcp reconnect")
    run_turn(s, "Add again", tool_reply("mcp__echo__add", {"a": 5, "b": 6}), "done")
    assert tool_results(s)[-1].is_error and len(ui.questions) == 2

    # 2. URL fingerprint tracks expanded header values, query params, and transport changes (ignores header case/aliases).
    entry = {"url": mcp_peer.url + "/http?tenant=blue", "headers": {"X-Key": "${MCP_TEST_HEADER}", "Y": "ok"}}
    monkeypatch.setenv("MCP_TEST_HEADER", "first-value")
    write_servers(cfg_path, remote=entry)
    ui2 = RecordingUI(["a", "n", "n", "a", "n"])
    s2 = broker_session(ui=ui2, extensions=True)

    def invoke():
        run_turn(s2, "Update remote", tool_reply("mcp__remote__update", {}), "done")
        return tool_results(s2)[-1]

    assert not invoke().is_error
    entry.update(type="http", transport="streamable-http", headers={"y": "ok", "x-key": "${MCP_TEST_HEADER}"})
    write_servers(cfg_path, remote=entry)
    s2.prompt("/mcp reconnect")
    assert not invoke().is_error and len(ui2.questions) == 1

    monkeypatch.setenv("MCP_TEST_HEADER", "second-value")
    s2.prompt("/mcp reconnect")
    assert invoke().is_error and len(ui2.questions) == 2

    monkeypatch.setenv("MCP_TEST_HEADER", "first-value")
    entry["url"] = mcp_peer.url + "/http?tenant=green"
    write_servers(cfg_path, remote=entry)
    s2.prompt("/mcp reconnect")
    assert invoke().is_error and len(ui2.questions) == 3

    entry.update(url=mcp_peer.url + "/sse", type="http")
    write_servers(cfg_path, remote=entry)
    s2.prompt("/mcp reconnect")
    assert not invoke().is_error and len(ui2.questions) == 4
    before_fp = _remote_tool(s2).config_fingerprint
    entry.update(type="sse", transport="sse")
    write_servers(cfg_path, remote=entry)
    s2.prompt("/mcp reconnect")
    assert _remote_tool(s2).config_fingerprint != before_fp and invoke().is_error and len(ui2.questions) == 5


@pytest.mark.parametrize("wire, frames, error", [
    (b"abcd\n\r\nxy\n", [b"abcd", b"", b"xy"], None),
    (b"abc", [], "incomplete"),
    (b"abcde\n", [], "exceeded"),
])
def test_mcp_stdio_frame_boundaries_and_windows_cmd_wrapping(monkeypatch, wire, frames, error):
    monkeypatch.setattr(transport, "_MESSAGE_LIMIT", 4)
    stream = io.BytesIO(wire)
    assert [transport._read_stdio_line(stream) for _ in frames] == frames
    if error:
        with pytest.raises(mcp_ext.MCPConnectionError, match=error):
            transport._read_stdio_line(stream)
    else:
        assert transport._read_stdio_line(stream) is None
        fake_which = lambda cmd, path=None: {"npx": r"C:\node\npx.cmd", "python": r"C:\Py\python.exe"}.get(cmd)  # noqa: E731
        assert mcp_ext._resolve_host_argv("npx", ["-y", "srv"], {"COMSPEC": "cmd.exe"}, platform_nt=True, which=fake_which) == (
            "cmd.exe", "/d", "/c", "call", r"C:\node\npx.cmd", "-y", "srv",
        )
        assert mcp_ext._resolve_host_argv("python", ["-V"], {}, platform_nt=True, which=fake_which) == (r"C:\Py\python.exe", "-V")


# ---------------------------------------------------------------------------
# URL transports (streamable-http / SSE), config validation, redaction & PTY exit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("entry", "field"), [
    ({}, "command.*url|url.*command"),
    ({"command": "true", "url": "http://host"}, "command.*url|url.*command"),
    ({"url": "http://host", "args": []}, "args"),
    ({"command": "true", "headers": {}}, "headers"),
    ({"url": "http://host", "transport": "ws"}, "transport"),
    ({"url": "http://host", "type": "http", "transport": "sse"}, "type.*transport|transport.*type"),
    ({"url": "ws://host"}, "url"),
    ({"url": "http://localhost:65536"}, "url"),
    ({"url": "https://host/path#frag"}, "url"),
    ({"url": "http://local\nhost"}, "url"),
    ({"url": "http://host", "headers": {"A": "one", "a": "two"}}, "headers"),
    ({"url": "http://host", "headers": {"a": "x\ny"}}, "headers"),
    ({"url": "http://host", "headers": {"x": "${MCP_ABSENT_HEADER}"}}, "MCP_ABSENT_HEADER"),
    ({"command": "${VIRGO_UNSET_MCP_CMD}"}, "command"),
    ({"command": "python", "timeout": -1}, "timeout"),
])
def test_mcp_invalid_transport_configs_fail_before_resource_allocation(entry, field, project, monkeypatch):
    monkeypatch.delenv("MCP_ABSENT_HEADER", raising=False)
    monkeypatch.delenv("VIRGO_UNSET_MCP_CMD", raising=False)
    monkeypatch.setattr(os, "pipe", lambda *a, **k: pytest.fail("allocated pipe"))
    monkeypatch.setattr(threading.Thread, "start", lambda *a, **k: pytest.fail("started thread"))
    monkeypatch.setattr(asyncio, "new_event_loop", lambda *a, **k: pytest.fail("created loop"))
    with pytest.raises(mcp_ext.MCPConnectionError, match=field):
        mcp_ext._Connection("invalid", entry, HostContext.unrestricted(project))


def test_mcp_url_rejects_invalid_and_duplicate_header_configs_without_workers(mcp_peer, make_session, monkeypatch):
    started = []
    orig_start = threading.Thread.start
    monkeypatch.setattr(threading.Thread, "start", lambda t: (started.append(t.name), orig_start(t))[1])
    s = make_session(settings={"mcpServers": {"invalid": {"url": "ftp://localhost"}}})
    s.prompt("/mcp reconnect")
    assert "url" in s.ui.text and not any(n.startswith(("mcp-", "ThreadPoolExecutor")) for n in started)

    private = Path(os.environ["VIRGO_HOME"]) / "private"
    private.mkdir(parents=True, exist_ok=True)
    for filename in ("mcp.json", "settings.json"):
        (private / filename).write_text(
            '{"mcpServers": {"remote": {"url": "' + mcp_peer.url + '", "headers": {"X-Key": "first", "X-Key": "second"}}}}'
        )
        s_dup = make_session()
        assert _remote_state(s_dup) == "unavailable"
        s_dup.prompt("/mcp")
        assert "headers" in s_dup.ui.text and "duplicate" in s_dup.ui.text and not mcp_peer.requests
        (private / filename).unlink()


@pytest.mark.parametrize("transport_type", ["streamable-http", "sse"])
def test_mcp_url_session_lifecycle_cancellation_and_clean_shutdown(mcp_peer, transport_type, make_session, monkeypatch):
    monkeypatch.setenv("MCP_TEST_HEADER", "expanded-value")
    config = dict(mcp_peer.config(transport_type), headers={"X-Identity": "${MCP_TEST_HEADER}"})
    if transport_type == "streamable-http":
        del config["type"]
    pending = []
    new_loop = asyncio.new_event_loop

    def tracked_loop():
        loop = new_loop()
        close = loop.close
        loop.close = lambda: (pending.extend(asyncio.all_tasks(loop)), close())
        return loop

    monkeypatch.setattr(asyncio, "new_event_loop", tracked_loop)
    session = make_session(settings={"mcpServers": {"remote": config}})
    tool = _remote_tool(session)
    result = tool.execute({}, ToolContext("c", session.cwd, threading.Event()))
    assert result.as_text() == "updated" and result.details["boundary"]["transport"] == transport_type
    assert all(h["x-identity"] == "expanded-value" for _, _, h in mcp_peer.requests)
    assert not any(t.name == "mcp-remote-stderr" for t in threading.enumerate())

    mcp_peer.call_started.clear()
    mcp_peer.mode = "hang"
    signal = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        hung = pool.submit(tool.execute, {}, ToolContext("hung", session.cwd, signal))
        assert mcp_peer.call_started.wait(2)
        signal.set()
        aborted = hung.result(timeout=2)
        assert aborted.is_error and aborted.details["status"] == "aborted" and aborted.details["cancelled"] is True
    wait_until(lambda: any(m == "notifications/cancelled" for m, _, _ in mcp_peer.requests), timeout=2)
    session.shutdown()
    assert not pending
    wait_until(lambda: not mcp_peer.connections)
    assert not any(t.name.startswith("mcp-remote") for t in threading.enumerate())
    if transport_type == "streamable-http":
        assert any(method == "DELETE" for method, _, _ in mcp_peer.requests)


@pytest.mark.parametrize(("transport_type", "fault"), [
    ("streamable-http", "expire"), ("streamable-http", "crash"), ("sse", "crash"),
    ("sse", "idle"), ("streamable-http", "redirect"), ("sse", "redirect"),
])
def test_mcp_url_failure_timeout_and_explicit_reconnect(mcp_peer, transport_type, fault, make_session):
    session = make_session(settings={"mcpServers": {"remote": {**mcp_peer.config(transport_type), "callTimeout": 0.3}}})
    tool = _remote_tool(session)
    ctx = ToolContext("c", session.cwd, threading.Event())
    if fault == "idle":
        next(iter(mcp_peer.feeds.values())).put(None)
        wait_until(lambda: _remote_state(session) == "unavailable")
    mcp_peer.mode = fault
    failed = tool.execute({}, ctx)
    assert failed.is_error and "/mcp reconnect" in failed.as_text() and _remote_state(session) == "unavailable"
    assert not any(path == "/replayed" for _, path, _ in mcp_peer.requests)
    assert sum(m == "tools/call" for m, _, _ in mcp_peer.requests) == (0 if fault == "idle" else 1)

    mcp_peer.mode = "ok"
    session.prompt("/mcp reconnect")
    rebound = _remote_tool(session)
    assert rebound.execute({}, ctx).as_text() == "updated"

    # Per-call remote timeout returns unknown outcome and allows subsequent calls without replaying.
    if transport_type == "streamable-http" and fault == "expire":
        mcp_peer.mode = "hang"
        to = rebound.execute({}, ctx)
        assert to.is_error and "Remote outcome unknown" in to.as_text()
        mcp_peer.mode = "ok"
        assert rebound.execute({}, ctx).as_text() == "updated"


def test_mcp_url_shutdown_resilience_on_stalled_delete_and_hanging_reconnect(mcp_peer, make_session):
    s = make_session(settings={"mcpServers": {"remote": mcp_peer.config("http")}})
    _remote_tool(s)
    mcp_peer.mode = "hang-delete"
    with ThreadPoolExecutor(1) as pool:
        closed = pool.submit(s.shutdown)
        closed.result(timeout=3)
    assert any(m == "DELETE" for m, _, _ in mcp_peer.requests)
    assert not any(t.name.startswith("mcp-remote") for t in threading.enumerate())

    mcp_peer.mode = "ok"
    s2 = make_session(settings={"mcpServers": {"remote": mcp_peer.config("http")}})
    _remote_tool(s2)
    mcp_peer.mode = "hang-init"
    init_before = sum(m == "initialize" for m, _, _ in mcp_peer.requests)
    with ThreadPoolExecutor(1) as pool:
        reconnect = pool.submit(s2.commands.get("mcp").fn, s2, "reconnect")
        wait_until(lambda: sum(m == "initialize" for m, _, _ in mcp_peer.requests) > init_before)
        try:
            s2.shutdown()
            reconnect.result(timeout=2)
            assert not any(t.name.startswith("mcp-remote") for t in threading.enumerate())
        finally:
            mcp_peer.stopping.set()
    wait_until(lambda: not mcp_peer.connections)


@pytest.mark.parametrize("mode", ["rpc-error", "tool-error", "bad-init"])
def test_mcp_url_redacts_secrets_across_errors_diagnostics_and_logs(mcp_peer, mode, make_session, monkeypatch, caplog):
    values = ["cred/user", "cred%2Fuser", "pass:word", "pass%3Aword", "q+test secret", "q%2Btest+secret",
              "custom-header-value", "opaque%3Avalue", "opaque:value", "prefix custom-header-value"]
    mcp_peer.error_message = "peer error " + " | ".join(values) + " | Basic dXNlcjpwYXNz | supplied dXNlcjpwYXNz"
    url = mcp_peer.url.replace("//", "//cred%2Fuser:pass%3Aword@") + "/http?key=q%2Btest+secret"
    monkeypatch.setenv("MCP_TEST_HEADER", "custom-header-value")
    config = {"url": url, "headers": {"X-Custom": "prefix ${MCP_TEST_HEADER}", "X-Opaque": "opaque%3Avalue",
                                      "Proxy-Authorization": "Basic dXNlcjpwYXNz"}}
    mcp_peer.mode = mode if mode == "bad-init" else "ok"
    session = make_session(settings={"mcpServers": {"remote": config}})
    if mode == "bad-init":
        session.prompt("/mcp")
        records = [r for r in session.diagnostics.recent() if r["phase"] == "mcp.connect"]
        assert records
        diagnostic = json.dumps(records) + session.ui.text
    else:
        mcp_peer.mode = mode
        res = _remote_tool(session).execute({}, ToolContext("c", session.cwd, threading.Event()))
        assert res.is_error and _remote_state(session) == "ready"
        diagnostic = res.as_text() + json.dumps(res.details)
    assert "peer error" in diagnostic and " | [redacted] | supplied [redacted]" in diagnostic
    assert all(v not in diagnostic for v in (*values, "dXNlcjpwYXNz"))

    if mode == "rpc-error":
        mcp_peer.mode = "ok"
        sse_cfg = {**mcp_peer.config("sse"), "url": mcp_peer.url + "/sse?tenant=private%2Ftenant"}
        s_sse = make_session(settings={"mcpServers": {"remote": sse_cfg}})
        mcp_peer.mode = "redirect"
        assert "/mcp reconnect" in _remote_tool(s_sse).execute({}, ToolContext("c", s_sse.cwd, threading.Event())).as_text()
        assert "private%2Ftenant" not in caplog.text and "private/tenant" not in caplog.text


@pytest.mark.pty
def test_mcp_url_repl_exit_closes_connections(mcp_peer, project):
    home = Path(os.environ["VIRGO_HOME"])
    write_servers(home / "private" / "mcp.json", **{t: mcp_peer.config(t) for t in ("sse", "streamable-http")})
    argv = [sys.executable, "-m", "virgo", "--ui", "plain", "--no-session", "--model", "faux/demo", "--permission", "no-limit"]
    with PtyClient(project, home, argv) as terminal:
        wait_until(lambda: sum(m == "tools/list" for m, _, _ in mcp_peer.requests) == 2)
        terminal.send(b"/exit\r")
        assert terminal.finish() == 0 and b"Task was destroyed" not in terminal.output
    wait_until(lambda: not mcp_peer.connections)
    assert any(m == "DELETE" for m, _, _ in mcp_peer.requests)


# ---------------------------------------------------------------------------
# Batch write ordering, resources, schemas, attachments & deferred discovery
# ---------------------------------------------------------------------------


def test_mcp_batch_orders_writes_per_server_and_refills_free_slots(mcp_peer, make_session, monkeypatch):
    mcp_peer.capabilities["resources"] = {}
    mcp_peer.tools.extend([
        {"name": "lookup", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
        {"name": "store", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
    ])
    config = mcp_peer.config("http")
    session = make_session(settings={"mcpServers": {"first": config, "second": config}})
    session.main.agent.cfg.max_parallel = 2
    batch = [
        ("mcp__first__lookup", {}, "held-read"), ("list_mcp_resources", {"server": "first"}, "resource"),
        ("mcp__first__update", {}, "unannotated"), ("mcp__first__store", {}, "write"),
        ("list_mcp_resources", {"server": "first"}, "later-read"), ("mcp__second__update", {}, "other-server"),
    ]
    wait_until(lambda: all(session.tool(name) for name, _, _ in batch))
    readers, other_done, trace = threading.Barrier(2, timeout=5), threading.Event(), []

    def observe(execute):
        def run(args, ctx):
            tag = ctx.call_id
            trace.append((tag, "start"))
            if tag in ("held-read", "resource"):
                readers.wait()
            if tag == "held-read":
                assert other_done.wait(5)
            result = execute(args, ctx)
            trace.append((tag, "end"))
            if tag == "other-server":
                other_done.set()
            return result

        return run

    for name in {name for name, _, _ in batch}:
        tool = session.tool(name)
        monkeypatch.setattr(tool, "execute", observe(tool.execute))
    run_turn(session, "run both servers", faux.reply(tools=batch), "done")
    assert not [r.text() for r in tool_results(session) if r.is_error]
    assert trace.index(("resource", "end")) < trace.index(("other-server", "start"))
    assert trace.index(("other-server", "end")) < trace.index(("held-read", "end"))
    assert trace[-6:] == [(tag, phase) for tag in ("unannotated", "write", "later-read") for phase in ("start", "end")]


def test_resource_servers_route_paginate_spill_and_report_failures(mcp_peer, make_session, project):
    peer = str(SUPPORT / "mcp_resource_peer.py")
    write_servers(project / ".virgo" / "mcp.json",
                  first=stdio(peer, "one", env={"FIXTURE_MARKER": "fixture-local-value"}),
                  second=stdio(peer, "two"))
    session = make_session()

    def invoke(name, **args):
        run_turn(session, "inspect", tool_reply(name, args), "done")
        res = tool_results(session)[-1]
        assert not res.is_error, res.text()
        return json.loads(res.text())

    wait_until(lambda: session.tool("read_mcp_resource") and len(session.tool("read_mcp_resource").parameters["properties"]["server"]["enum"]) == 2)
    page = invoke("list_mcp_resources", server="first")
    uri = page["resources"][0]["uri"]
    assert invoke("list_mcp_resources", server="first", cursor=page["nextCursor"])["resources"] == []
    assert invoke("list_mcp_resource_templates", server="second")["resourceTemplates"][0]["uriTemplate"].replace("{version}", "v1") == uri
    assert invoke("read_mcp_resource", server="first", uri=uri)["contents"][0]["text"] == "one"
    assert invoke("read_mcp_resource", server="second", uri=uri)["contents"][0]["text"] == "two"

    # Large text and binary resources spill cleanly to output store.
    run_turn(session, "large", tool_reply("read_mcp_resource", {"server": "first", "uri": "schema://local/large"}), "done")
    store = session.main.execution_context.outputs
    rec_id = _output_id(tool_results(session)[-1].text())
    assert json.loads(store.read(store.lookup(rec_id), limit=200_000)[0])["contents"][0]["text"] == "one" * 40_000
    binary = invoke("read_mcp_resource", server="first", uri="schema://local/binary")["contents"][0]
    assert "blob" not in binary and Path(binary["output_path"]).read_bytes() == b"AAEC" * 20_000

    # Disconnect retains redacted stderr in diagnostics without breaking sibling servers; cancellation has host boundary.
    run_turn(session, "disconnect", tool_reply("read_mcp_resource", {"server": "first", "uri": "schema://local/disconnect"}), "done")
    failed = tool_results(session)[-1]
    assert failed.is_error and "resource peer closed" in failed.text()
    stderr = session.diagnostics.lookup(failed.details["error"]["error_id"])["context"]["stderr"]
    assert "resource peer closed" in stderr and "fixture-local-value" not in failed.text() + json.dumps(failed.details) + stderr
    assert invoke("read_mcp_resource", server="second", uri=uri)["contents"][0]["text"] == "two"

    aborted = threading.Event()
    aborted.set()
    cancel = session.tool("list_mcp_resources").execute({"server": "second"}, ToolContext("c", session.cwd, aborted, session.main.name, origin=session.main.origin))
    assert cancel.is_error and cancel.details["cancelled"] and cancel.details["boundary"]["provider"] == "host" and "error" not in cancel.details

    # URL resource RPC error redacts secret headers and keeps connection ready.
    mcp_peer.capabilities = {"resources": {}}
    s_url = make_session(refresh_models=False, settings={"mcpServers": {"remote": {**mcp_peer.config("http"), "headers": {"X-Fixture": "fixture-local-value"}}}})
    wait_until(lambda: s_url.tool("list_mcp_resources"))
    mcp_peer.mode, mcp_peer.error_message = "rpc-error", "expired cursor for fixture-local-value"
    rpc_err = s_url.tool("list_mcp_resources").execute({"server": "remote", "cursor": "stale"}, _ctx(s_url.main))
    assert rpc_err.is_error and "expired cursor" in rpc_err.as_text() and "fixture-local-value" not in rpc_err.as_text() + json.dumps(rpc_err.details)
    assert _remote_state(s_url) == "ready"
    mcp_peer.mode = "ok"
    assert not s_url.tool("list_mcp_resources").execute({"server": "remote"}, _ctx(s_url.main)).is_error


def test_mcp_schema_validation_extended_dispatch_and_missing_root_type(mcp_peer, make_session):
    # Simple constraints reject before dispatch; extended $ref/oneOf schemas pass through to server.
    schema = {"type": "object", "$defs": {"tag": {"oneOf": [{"const": "a"}, {"const": "b"}]}},
              "properties": {"tag": {"$ref": "#/$defs/tag"}, "count": {"type": "integer", "minimum": 1}},
              "required": ["tag", "count"]}
    mcp_peer.tools = [{"name": "update", "inputSchema": schema, "annotations": {"readOnlyHint": True}}]
    session = make_session(settings={"mcpServers": {"remote": mcp_peer.config("http")}})
    wait_until(lambda: session.tool("mcp__remote__update") is not None)
    tool = session.tool("mcp__remote__update")
    run_turn(session, "bad count", tool_reply(tool.name, {"tag": "a", "count": 0}), "Done")
    assert tool_results(session)[-1].is_error and not mcp_peer.call_started.is_set()
    mcp_peer.mode, mcp_peer.error_message = "tool-error", "Server rejected tag"
    run_turn(session, "extended", tool_reply(tool.name, {"tag": "outside", "count": "2"}), "Done")
    assert mcp_peer.call_started.is_set() and tool_results(session)[-1].is_error and "Server rejected tag" in tool_results(session)[-1].text()
    session.shutdown()

    # Missing root inputSchema.type marks server unavailable and keeps its tools out of all provider requests.
    mcp_peer.mode = "ok"
    mcp_peer.tools = [{"name": "update", "inputSchema": {"properties": {"city": {"type": "string"}}}},
                      {"name": "good", "inputSchema": {"type": "object"}}]
    s_bad = make_session(refresh_models=False, settings={"mcpServers": {"remote": mcp_peer.config("http")}})
    wait_until(lambda: _remote_state(s_bad) != "connecting")
    [row] = s_bad.tool("mcp_status").execute({}, _ctx(s_bad.main)).details["mcp_status"]
    assert row["state"] == "unavailable" and "inputSchema.type" in row["error"] and s_bad.tool("mcp__remote__update") is None
    for api, request in _serialized_requests(s_bad.main.request_context([])):
        names = {t.get("function", t)["name"] for t in request["tools"]}
        assert "mcp_status" in names and names.isdisjoint({"mcp__remote__update", "mcp__remote__good"}), api


@pytest.fixture(params=[REPORT, "read_mcp_resource"])
def attachment_call(request, make_session, project):
    name = request.param
    uri = "schema://local/fixture"
    args = {} if name == REPORT else {"server": "echo", "uri": uri}
    argv = peer_args("report") if name == REPORT else [str(SUPPORT / "mcp_resource_peer.py")]
    session = make_session(refresh_models=False, settings={"mcpServers": {"echo": stdio(*argv, env={"FIXTURE_MARKER": "fixture-local-value"})}})
    wait_until(lambda: session.tool(name))

    def invoke(*items):
        resources = [{"uri": uri, **item} for item in items]
        if name == REPORT:
            blocks = [{"type": "resource", "resource": r} for r in resources]
            if items[0].get("mimeType", "").startswith("image/"):
                blocks[0] = {"type": "image", "mimeType": items[0]["mimeType"], "data": items[0]["blob"]}
            set_report(session, *blocks)
        else:
            (project / "resource.json").write_text(json.dumps({"contents": resources}), encoding="utf-8")
        return session.tool(name).execute(args, _ctx(session.main))

    return session, name, invoke


def test_mcp_attachment_mime_decoded_limit_and_write_failure(attachment_call, pixel_png, monkeypatch):
    session, name, invoke = attachment_call
    # 1. Raster PNG passes inline to all providers; non-raster SVG/TIFF spill to base64 files readable via read tool.
    svg = base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg"/>').decode()
    res = invoke({"mimeType": "image/svg+xml", "blob": svg}, {"mimeType": "image/tiff", "blob": "SUkqAA=="},
                 {"mimeType": "image/png", "blob": pixel_png})
    assert not res.is_error and [b for b in res.content if isinstance(b, ImageContent)] == [ImageContent(pixel_png, "image/png")]
    ctx = Context("", [ToolResultMessage("att", name, res.content, details=res.details)])
    for api, wire in _serialized_requests(ctx):
        body = json.dumps(wire)
        assert pixel_png in body and svg not in body and "SUkqAA==" not in body, api
    entries = [json.loads(b.text) for b in res.content if isinstance(b, TextContent)] if name == REPORT else json.loads(res.as_text())["contents"]
    for entry, data in zip(entries[:2], (svg, "SUkqAA=="), strict=True):
        assert session.tool("read").execute({"path": entry["output_path"]}, _ctx(session.main)).content[-1].text == "1|" + data + "\n[End of file (1 lines).]"

    # 2. Decoded image size limit (5 MiB exact passes inline; 5 MiB + 1 spills to output file).
    limit = 5 * 1024 * 1024
    png = base64.b64decode(pixel_png)
    for size in (limit, limit + 1):
        note = b"Note\0".ljust(size - len(png) - 12, b" ")
        chunk = b"tEXt" + note
        data = base64.b64encode(png[:-12] + len(note).to_bytes(4, "big") + chunk + zlib.crc32(chunk).to_bytes(4, "big") + png[-12:]).decode()
        r_lim = invoke({"mimeType": "image/png", "blob": data})
        images = [b for b in r_lim.content if isinstance(b, ImageContent)]
        if size == limit:
            assert len(images) == 1
        else:
            assert not images and len(r_lim.as_text().encode()) <= MAX_BYTES and Path(r_lim.details["output_path"]).read_bytes() == data.encode()

    # 3. Write failure on one attachment preserves sibling saved file/image/text and redacts env secrets.
    store = session.main.execution_context.outputs
    for old in list(store.directory.glob("*.log")):
        old.unlink()
    orig_write = OutputPipe.write

    def fail_pdf(stream, data):
        if data == b"JVBERg==":
            orig_write(stream, data[:2])
            raise OSError("fixture disk error for fixture-local-value")
        return orig_write(stream, data)

    monkeypatch.setattr(OutputPipe, "write", fail_pdf)
    r_fail = invoke({"mimeType": "application/octet-stream", "blob": "AQID"}, {"mimeType": "application/pdf", "blob": "JVBERg=="},
                    {"mimeType": "image/png", "blob": pixel_png}, {"text": "sibling note"})
    assert r_fail.is_error and "already ran" in r_fail.as_text() and "sibling note" in r_fail.as_text()
    assert "fixture-local-value" not in r_fail.as_text() + json.dumps(r_fail.details)
    assert ImageContent(pixel_png, "image/png") in r_fail.content
    saved = Path(r_fail.details["output_path"])
    assert set(store.directory.glob("*.log")) == {saved} and saved.read_bytes() == b"AQID"


def test_tool_discovery_matching_ranking_pagination_and_unpublish_guard(make_session, mcp_peer):
    # 1. Word-boundary identifier matching, full-match ranking, and unpublish-during-prepare guard.
    session = make_session(refresh_models=False, extensions=False)
    api = ExtensionAPI(session, "fixture")
    discovery = ToolDiscovery(api)
    executed = []

    def publish(*names):
        entries = [(AgentTool(n, "Fixture op", {}, lambda _, c: executed.append(c.agent) or "ok"), ("main", "subagent")) for n in names]
        discovery.publish(entries, dict.fromkeys(names, "demo"))
        api.replace_tools("demo", entries)

    target = "mcp__demo__listReports"
    publish(target, *(f"mcp__demo__archived_reports_{i}" for i in range(5)))
    for query in ("list_reports", "list reports"):
        run_turn(session, "find", ("tool_search", {"query": query}), "done", reset=True)
        assert tool_results(session)[-1].text().splitlines()[0] == target and target in calls()[-1]["tools"]

    api2 = ExtensionAPI(session, "publisher")
    api2.add_request_preparer("disconnect", lambda *_: publish(), order=0)
    run_turn(session, "hidden", (target, {}), "done", reset=True)
    assert {target, "tool_search"}.isdisjoint(calls()[0]["tools"])
    assert tool_results(session)[-1].is_error and not tool_results(session)[-1].details["execution"]["started"] and not executed

    # 2. Pagination (next_offset) and server annotations surface through tool_search.
    mcp_peer.tools = [{"name": f"files_{n}", "description": "Inspect repository files.",
                       "annotations": {"destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
                       "inputSchema": {"type": "object"}} for n in range(7)]
    s_page = make_session(settings={"extensions": {"mcp": {"deferTools": True}}, "mcpServers": {"my-files": mcp_peer.config("http")}})
    wait_until(lambda: s_page.tool("tool_search"))
    search = s_page.tool("tool_search")
    first = search.execute({"query": "repo file"}, _ctx(s_page.main)).as_text().splitlines()
    second = search.execute({"query": "repo file", "offset": 5}, _ctx(s_page.main)).as_text().splitlines()
    assert first[-1] == "Total matches: 7. next_offset=5" and second[-1] == "Total matches: 7."
    assert len(set(first[:-1] + second[:-1])) == 7 and '"idempotentHint": true' in s_page.tool(first[0]).description


def test_deferred_mcp_discovery_runtime_isolation_late_publication_and_reconnect(mcp_peer, make_session, project, monkeypatch):
    # 1. Opt-in discovery starts hidden, dispatches only on next request, isolates subagents, and accumulates late servers.
    release = threading.Event()
    orig_connect = mcp_ext._Connection.connect
    monkeypatch.setattr(mcp_ext._Connection, "connect",
                        lambda c: (release.wait(15), orig_connect(c))[1] if c.name == "reports" else orig_connect(c))
    write_servers(project / ".virgo" / "mcp.json", calculator=stdio(str(SERVER)), reports=stdio(*peer_args("report")))
    add, echo, report = "mcp__calculator__add", "mcp__calculator__echo", "mcp__reports__report"
    try:
        session = make_session(settings={"extensions": {"mcp": {"deferTools": True}}})
        wait_until(lambda: session.tool(add))
        run_turn(session, "search+early", faux.reply(tools=[("tool_search", {"query": "add numbers"}), (add, {"a": 1, "b": 2})]),
                 tool_reply(add, {"a": 3, "b": 2}), "done", reset=True)
        _, early, ready = tool_results(session)
        assert add not in calls()[0]["tools"] and add in calls()[1]["tools"] and echo not in calls()[1]["tools"]
        assert early.is_error and not early.details["execution"]["started"] and ready.text() == "5"
    finally:
        release.set()

    wait_until(lambda: session.tool(report))
    run_turn(session, "late", ("tool_search", {"query": "reports"}), "done", reset=True)
    assert [n for n in calls()[-1]["tools"] if n.startswith("mcp__")] == [add, report]
    child = session.create_runtime("worker", "subagent", parent=session.main)
    try:
        assert add not in {t.name for t in child.request_context([]).tools}
        assert session.tool("tool_search").execute({"query": "echo"}, _ctx(child)).as_text().splitlines() == [echo, "Total matches: 1."]
        assert [t.name for t in child.request_context([]).tools if t.name.startswith("mcp__")] == [echo]
    finally:
        session.release_runtime(child)

    # 2. Reconnect refreshes schemas and forgets removed names even if re-added later.
    remote = "mcp__remote__update"
    retired = {"name": "retired", "inputSchema": {"type": "object", "properties": {}}}
    mcp_peer.tools.append(retired)
    s_rec = make_session(settings={"extensions": {"mcp": {"deferTools": True}}, "mcpServers": {"remote": mcp_peer.config("http")}})
    wait_until(lambda: s_rec.tool(remote))
    run_turn(s_rec, "find", ("tool_search", {"query": "remote"}), "done", reset=True)
    assert {remote, "mcp__remote__retired"} <= set(calls()[-1]["tools"])

    new_schema = {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
    mcp_peer.tools = [{"name": "update", "inputSchema": new_schema}]
    s_rec.prompt("/mcp reconnect")
    run_turn(s_rec, "schemas", lambda ctx: faux.reply(json.dumps({t.name: t.parameters for t in ctx.tools if t.name.startswith("mcp__")})), reset=True)
    assert json.loads(s_rec.main.messages[-1].text()) == {remote: new_schema}
    mcp_peer.tools.append(retired)
    s_rec.prompt("/mcp reconnect")
    run_turn(s_rec, "re-added", "ready", reset=True)
    assert s_rec.tool("mcp__remote__retired") and [n for n in calls()[0]["tools"] if n.startswith("mcp__")] == [remote]
