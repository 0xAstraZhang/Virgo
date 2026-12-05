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
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from virgo.agent import AgentTool, ToolContext
from virgo.ai.providers import faux
from virgo.ai.types import Context, ImageContent, Model, StreamOptions, TextContent, ToolResultMessage
from virgo.diagnostics import safe_text
from virgo.execution import HostContext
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
    """Serve a supplied CallToolResult over stdio and count remote dispatches."""
    write_servers(project / ".virgo" / "mcp.json", echo=stdio(*peer_args("report")))
    session = make_session()
    wait_until(lambda: session.tool(REPORT) is not None)
    return session


def set_report(session, *content, **fields):
    (session.cwd / "response.json").write_text(json.dumps({"content": content, **fields}), encoding="utf-8")


def context(runtime, **kwargs):
    return ToolContext("report", runtime.cwd, runtime.agent.signal, runtime.name, origin=runtime.origin, **kwargs)


def output_id(preview):
    assert len(preview.encode()) <= MAX_BYTES and len(preview.splitlines()) <= MAX_LINES
    assert "Use read, grep, or shell tools" in preview
    [identifier] = re.findall(r"\bout_[0-9a-f]+\b", preview)
    return identifier


def test_mcp_bounds_mixed_error_result_before_session_hook(report_session):
    session = report_session
    large = "x" * (MAX_BYTES + 1)
    small = "  keep this\n\n"
    set_report(session, {"type": "text", "text": small}, {"type": "image", "mimeType": "image/png", "data": "AQ=="},
               {"type": "text", "text": large}, {"type": "image", "mimeType": "image/jpeg", "data": "Ag=="},
               isError=True)
    observed = []
    session.bus.on("tool_result", lambda res, *_: observed.append(list(res.content)))
    run_turn(session, "get the report", tool_reply(REPORT, {}), "done", reset=True)
    [result] = tool_results(session)
    [blocks] = observed
    assert result.is_error and result.details["mcp"] and result.details["server"] == "echo"
    assert result.details["tool"] == REPORT and result.details["boundary"]["provider"] == "host"
    assert blocks == result.content
    first, png, preview, jpeg = blocks
    assert (first, png, jpeg) == (TextContent(small), ImageContent("AQ==", "image/png"), ImageContent("Ag==", "image/jpeg"))
    identifier = output_id(preview.text)
    store = session.main.execution_context.outputs
    assert [path.stem for path in store.directory.glob("*.log")] == [identifier]
    read = session.tool("read")
    page = read.execute({"path": str(store.lookup(identifier))}, context(session.main))
    assert page.as_text().startswith("1|" + large[:4000])
    assert "[+" in page.as_text()
    with store.open_read(store.lookup(identifier)) as (stream, size):
        assert stream.read(size).decode() == large


def test_mcp_each_large_block_uses_originating_subagent_store(report_session):
    session = report_session
    child = session.create_runtime("worker", "subagent", parent=session.main)
    try:
        session.new_session()
        lines = "ok\n" * (MAX_LINES + 1)
        resource = "資" * (MAX_BYTES // 3 + 1)
        set_report(session, {"type": "text", "text": lines},
                   {"type": "resource", "resource": {"uri": "file:///report", "text": resource}})
        session.set_language("zh-CN", persist=False)
        caller = context(child)
        result = session.tool(REPORT).execute({}, caller)
        assert not result.is_error
        store = child.execution_context.outputs
        identifiers = []
        header = json.dumps({"uri": "file:///report", "mime_type": None})
        for block, original in zip(result.content, (lines, header + "\n" + resource), strict=True):
            assert "Output truncated" in block.text
            identifier = output_id(block.text)
            identifiers.append(identifier)
            assert store.read(store.lookup(identifier), limit=len(original.encode()))[0] == original.encode()
            from virgo.execution_types import FileAccessDenied

            with pytest.raises(FileAccessDenied):
                session.main.execution_context.outputs.lookup(identifier)
        assert len(set(identifiers)) == 2
        assert {path.stem for path in store.directory.glob("*.log")} == set(identifiers)
        assert not list(session.main.execution_context.outputs.directory.glob("*.log"))
    finally:
        session.release_runtime(child)


@pytest.mark.parametrize("source", ["structured", "unknown-block"])
def test_mcp_bounds_json_result(report_session, monkeypatch, source):
    session = report_session
    if source == "structured":
        data = {"title": "測試 " * MAX_LINES * 4}
        set_report(session, structuredContent=data)
    else:
        # Current SDK wire schemas reject future block types. Feed its adapter the decoded block.
        data = {"type": "future", "body": "界" * MAX_BYTES}
        block = SimpleNamespace(type="future", model_dump=lambda **kwargs: data)
        reply = SimpleNamespace(content=[block], is_error=False)
        monkeypatch.setattr(mcp_ext._Connection, "call", lambda *args: reply)
    result = session.tool(REPORT).execute({}, context(session.main))
    assert not result.is_error
    store = session.main.execution_context.outputs
    rec = store.lookup(output_id(result.as_text()))
    rendered = json.dumps(data, ensure_ascii=False).encode()
    assert store.read(rec, limit=len(rendered))[0] == rendered


def test_mcp_exact_limits_and_empty_results_do_not_spill(report_session):
    session = report_session
    exact = " \n" * (MAX_LINES - 3)
    metadata = json.dumps({"uri": "file:///empty", "mime_type": None}) + "\n"
    exact += " " * (MAX_BYTES - len(exact) - len(metadata) - 2)
    assert len(exact + "\n\n" + metadata) == MAX_BYTES and len((exact + "\n\n" + metadata).splitlines()) <= MAX_LINES
    direct = ToolContext("direct", session.cwd, threading.Event())
    set_report(session, {"type": "text", "text": exact}, {"type": "text", "text": ""},
               {"type": "resource", "resource": {"uri": "file:///empty", "text": ""}})
    for caller in (direct, context(session.main)):
        result = session.tool(REPORT).execute({}, caller)
        assert not result.is_error and result.content == [TextContent(exact), TextContent(""), TextContent(metadata)]
    set_report(session)
    assert session.tool(REPORT).execute({}, direct).content == [TextContent("(no content)")]
    assert not list((Path(os.environ["VIRGO_HOME"]) / "outputs").rglob("*.log"))


@pytest.mark.parametrize("failure", ["no origin", "invalid origin", "storage error", "partial write"])
def test_mcp_spill_failure_reports_completed_dispatch(report_session, monkeypatch, failure):
    session = report_session
    caller = context(session.main)
    if failure == "storage error":
        def fail_create(prefix):
            raise OSError("disk full")
        monkeypatch.setattr(session.main.execution_context.outputs, "create", fail_create)
    elif failure == "partial write":
        write = OutputPipe.write

        def fail_write(stream, data):
            write(stream, data[:100])
            raise OSError("disk full")

        monkeypatch.setattr(OutputPipe, "write", fail_write)
    elif failure == "invalid origin":
        caller.agent = "wrong-runtime"
    else:
        caller.origin = None
    set_report(session, {"type": "text", "text": "first"}, {"type": "text", "text": "private response " * 4000},
               {"type": "image", "mimeType": "image/png", "data": "AQ=="})
    result = session.tool(REPORT).execute({}, caller)
    assert result.is_error
    first, error, image = result.content
    assert first == TextContent("first") and image == ImageContent("AQ==", "image/png")
    message = error.text.lower()
    assert "already ran" in message and "private response" not in message and len(message.encode()) <= MAX_BYTES
    assert ("originating runtime" if "origin" in failure else "stor") in message
    assert result.details["tool"] == REPORT and result.details["boundary"]["payload_started"]
    assert (session.cwd / "dispatches").read_text().splitlines() == ["report"]
    assert not list((Path(os.environ["VIRGO_HOME"]) / "outputs").rglob("*.log"))


def test_mcp_builtin_lazy_sdk_and_dynamic_status(make_session, project, tmp_path):
    """Built-in mcp keeps SDK unimported and hides mcp_status when no servers are configured."""
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "from virgo.harness.session import AgentSession\n"
                f"s = AgentSession({str(project)!r}, model='faux/test', session=None, "
                "refresh_models=False, settings={'execution': {'mode': 'no-limit'}})\n"
                "try:\n"
                "    assert 'builtin:mcp' in s.loaded_extensions\n"
                "    assert s.commands.get('mcp') is not None\n"
                "    assert s.tool('mcp_status') is None\n"
                "    assert 'mcp' not in sys.modules\n"
                "finally:\n"
                "    s.shutdown()\n"
            ),
        ],
        env={**os.environ, "VIRGO_HOME": str(tmp_path / "clean-home")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, f"stdout={probe.stdout}\nstderr={probe.stderr}"

    # No configured servers -> /mcp exists, mcp_status is hidden.
    session = make_session(settings={"execution": {"mode": "no-limit"}})
    assert session.commands.get("mcp") is not None
    assert session.tool("mcp_status") is None
    assert not any(tool.name.startswith("mcp__") for tool in session.tools_for("main"))
    session.prompt("/mcp")
    assert "No MCP servers configured" in session.ui.text

    # Reconnecting onto a broken server dynamically publishes mcp_status so the failure is inspectable.
    cfg = Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json"
    write_servers(cfg, echo=stdio(command="/nonexistent/mcp-server", timeout=5))
    session.prompt("/mcp reconnect")
    assert session.tool("mcp_status") is not None
    status = session.tool("mcp_status").execute(
        {}, ToolContext("status", project, threading.Event())
    ).as_text()
    assert '"server": "echo"' in status and '"state": "unavailable"' in status

    # Reconnecting back to an empty config hides mcp_status again.
    write_servers(cfg)
    session.prompt("/mcp reconnect")
    assert session.tool("mcp_status") is None


def test_mcp_builtin_disable_override_and_untrusted_project_isolation(make_session, project):
    """Built-in mcp respects --no-extensions, extensions.mcp.enabled, user overrides, and R5 project trust."""
    write_servers(Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json", echo=stdio(str(SERVER)))

    no_ext = make_session(extensions=False, settings={"execution": {"mode": "no-limit"}})
    assert no_ext.commands.get("mcp") is None
    assert no_ext.tool("mcp_status") is None
    assert no_ext.tool("mcp__echo__echo") is None

    disabled = make_session(
        settings={"execution": {"mode": "no-limit"}, "extensions": {"mcp": {"enabled": False}}}
    )
    assert disabled.commands.get("mcp") is None
    assert disabled.tool("mcp_status") is None
    assert disabled.tool("mcp__echo__echo") is None

    # Retired plugin/feature toggles fail clearly instead of silently migrating.
    with pytest.raises(ValueError, match="Legacy 'plugins' settings are retired"):
        make_session(settings={"plugins": {"mcp": {"enabled": True}}})
    with pytest.raises(ValueError, match="Legacy 'features' settings are retired"):
        make_session(settings={"features": {"mcp": True}})

    # Untrusted project cannot disable built-in mcp via .virgo/settings.json.
    (project / ".virgo").mkdir(parents=True, exist_ok=True)
    (project / ".virgo" / "settings.json").write_text(
        json.dumps({"extensions": {"mcp": {"enabled": False}}}),
        encoding="utf-8",
    )
    untrusted = make_session(trust_project_extensions=False, settings={"execution": {"mode": "no-limit"}})
    assert untrusted.commands.get("mcp") is not None
    try:
        wait_until(lambda: untrusted.tool("mcp__echo__echo") is not None)
    except AssertionError:
        untrusted.prompt("/mcp")
        pytest.fail(f"The echo tool was not published. MCP status:\n{untrusted.ui.text}")

    # User override ~/.virgo/extensions/mcp.py replaces built-in mcp cleanly without collision.
    (project / ".virgo" / "settings.json").unlink()
    user_ext = Path(os.environ["VIRGO_HOME"]) / "extensions"
    user_ext.mkdir(parents=True, exist_ok=True)
    (user_ext / "mcp.py").write_text(
        "def setup(api):\n"
        "    api.register_command('mcp', lambda s, a: api.ui.print('custom mcp override'), 'custom')\n",
        encoding="utf-8",
    )
    overridden = make_session(settings={"execution": {"mode": "no-limit"}})
    assert "user:mcp" in overridden.loaded_extensions
    assert "builtin:mcp" not in overridden.loaded_extensions
    assert overridden.tool("mcp__echo__echo") is None
    overridden.prompt("/mcp")
    assert "custom mcp override" in overridden.ui.text


def test_mcp_untrusted_project_config_is_ignored_with_warning(make_session, project):
    """Project-level .virgo/mcp.json requires explicit project trust (R5)."""
    write_servers(project / ".virgo" / "mcp.json", echo=stdio(str(SERVER)))
    ui = RecordingUI()
    session = make_session(ui=ui, trust_project_extensions=False)
    assert session.tool("mcp__echo__echo") is None
    assert session.tool("mcp_status") is None
    assert "untrusted project .virgo/mcp.json" in ui.text


def test_mcp_extension_exposes_and_rebinds_tools(make_session, project):
    config = project / ".virgo" / "mcp.json"
    write_servers(config, echo=stdio(str(SERVER)))
    session = make_session(
        faux.reply(
            tools=[
                ("mcp__echo__echo", {"text": "hello mcp"}),
                ("mcp__echo__add", {"a": 1, "b": 2}),
            ]
        ),
        "ok",
        trust_project_extensions=True,
        settings={"execution": {"mode": "no-limit"}}, first_prompt="use mcp",
    )
    assert "mcp__echo__echo" in calls()[0]["tools"]
    results = [message for message in session.main.messages if isinstance(message, ToolResultMessage)]
    assert [message.text() for message in results] == ["hello mcp", "3"]
    assert session.main.agent.last_text == "ok"
    context = ToolContext("direct", project, threading.Event())
    direct = session.tool("mcp__echo__add").execute({"a": 20, "b": 30}, context)
    assert direct.as_text() == "50"
    assert direct.details["boundary"]["provider"] == "host"
    status = session.tool("mcp_status").execute({"server": "echo"}, context).as_text()
    assert '"server": "echo"' in status and '"state": "ready"' in status
    assert session.tool("mcp_status").execute({"server": "missing"}, context).is_error

    # Removing the server removes its tools and hides mcp_status at the next publication.
    write_servers(config)
    session.prompt("/mcp reconnect")
    assert session.tool("mcp__echo__add") is None
    assert session.tool("mcp_status") is None
    assert not any(tool.name.startswith("mcp__") for tool in session.tools_for("main"))

    write_servers(config, echo=stdio(str(SERVER)))
    session.prompt("/mcp reconnect")
    assert session.tool("mcp__echo__echo") is not None
    assert session.tool("mcp_status") is not None


def test_mcp_extension_reports_unavailable_servers_without_stopping(make_session):
    session = make_session(
        settings={"mcpServers": {"broken": {"command": "/nonexistent/mcp-server", "timeout": 5}}}
    )
    status = session.tool("mcp_status").execute(
        {}, ToolContext("status", session.cwd, threading.Event())
    ).as_text()
    assert '"server": "broken"' in status and '"state": "unavailable"' in status
    assert session.tool("mcp_status") is not None


def test_mcp_extension_skips_unsupported_schemas(make_session, project):
    write_servers(project / ".virgo" / "mcp.json", echo=stdio(*peer_args("schema")))
    session = make_session(trust_project_extensions=True)
    assert session.tool("mcp__echo__good") is not None
    assert session.tool("mcp__echo__bad") is None
    assert session.tool("mcp__echo__constraint") is None
    ctx = ToolContext("status", project, threading.Event())
    status = session.tool("mcp_status")
    assert set(json.loads(status.execute({}, ctx).as_text())["servers"][0]["skipped_tools"]) == {"bad", "constraint"}
    assert "echo" in status.execute({"server": "absent"}, ctx).as_text()


def test_mcp_extension_reports_terminated_connections_and_reaps_threads(make_session, project):
    """A server that exits spontaneously transitions to unavailable and reaps its loop/stderr threads."""
    write_servers(project / ".virgo" / "mcp.json", echo=stdio(*peer_args("exit")))
    session = make_session(trust_project_extensions=True)
    context = ToolContext("status", project, threading.Event())
    assert session.tool("mcp__echo__echo") is not None
    time.sleep(0.6)  # Let the server process exit and its threads drain automatically.
    assert session.tool("mcp__echo__echo").execute({}, context).is_error
    assert '"state": "unavailable"' in session.tool("mcp_status").execute({}, context).as_text()
    # Event loop and stderr threads should have exited automatically without calling shutdown yet.
    alive_mcp_threads = [t.name for t in threading.enumerate() if t.name.startswith("mcp-echo")]
    assert not alive_mcp_threads


def test_mcp_extension_ignores_malformed_config(make_session, project):
    (project / ".virgo").mkdir()
    (project / ".virgo" / "mcp.json").write_text("[]", encoding="utf-8")
    session = make_session(trust_project_extensions=True)
    assert "mcp: invalid" in session.ui.text
    assert session.commands.get("mcp") is not None
    assert session.tool("mcp_status") is None


def test_mcp_jsonrpc_error_keeps_connection_healthy_and_shared_across_subagents(make_session, project):
    """JSON-RPC -32602 keeps connection healthy; two subagents reuse one shared Host server PID."""
    write_servers(Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json", echo=stdio(*peer_args("pid")))
    session = make_session(settings={"execution": {"mode": "no-limit"}})
    ctx = ToolContext("call", project, threading.Event())
    ping = session.tool("mcp__echo__ping")
    assert ping is not None

    # 1. Trigger a -32602 JSON-RPC error -> must NOT poison the connection.
    bad = ping.execute({"fail": True}, ctx)
    assert bad.is_error
    assert "Invalid params" in bad.as_text()
    status_after_err = session.tool("mcp_status").execute({"server": "echo"}, ctx).as_text()
    assert '"state": "ready"' in status_after_err

    # 2. Next call still succeeds on the same live server process.
    first_pid = ping.execute({"fail": False}, ctx).as_text()
    assert first_pid.isdigit()

    # 3. Two distinct subagents reuse the EXACT SAME shared Host MCP server process.
    child1 = session.create_runtime("sub1", "subagent", parent=session.main)
    child2 = session.create_runtime("sub2", "subagent", parent=session.main)
    try:
        sub1_ping = next(t for t in child1.tools if t.name == "mcp__echo__ping")
        sub2_ping = next(t for t in child2.tools if t.name == "mcp__echo__ping")
        pid1 = sub1_ping.execute({}, ToolContext("c1", project, threading.Event(), agent="sub1", origin=child1.origin)).as_text()
        pid2 = sub2_ping.execute({}, ToolContext("c2", project, threading.Event(), agent="sub2", origin=child2.origin)).as_text()
        assert pid1 == pid2 == first_pid
    finally:
        session.release_runtime(child1)
        session.release_runtime(child2)


def test_mcp_connect_cancellation_interrupts_hanging_server_without_deadlock(tmp_path):
    """Esc/cancellation interrupts a hanging MCP handshake promptly."""
    mcp_mod = mcp_ext
    from virgo.execution import HostContext

    hang = tmp_path / "hang_server.py"
    hang.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    cancel = threading.Event()
    conn = mcp_mod._Connection(
        "hang",
        {"command": sys.executable, "args": [str(hang)], "timeout": 30},
        HostContext.unrestricted(tmp_path),
        signal=cancel,
    )
    timer = threading.Timer(0.25, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(mcp_mod.MCPCallCancelled):
            conn.connect()
    finally:
        timer.cancel()
        conn.close()
    elapsed = time.monotonic() - started
    assert elapsed < 5.0, f"Cancellation took too long: {elapsed:.2f}s"
    assert conn.closed


def test_mcp_always_allow_bound_to_server_config_fingerprint(broker_session):
    """'Always allow' persists for identical server config fingerprint and invalidates when config changes."""
    cfg_path = Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json"
    write_servers(cfg_path, echo=stdio(str(SERVER), env={"SERVER_TAG": "v1"}))
    ui = RecordingUI(["a", "n"])
    session = broker_session(
        ("mcp__echo__add", {"a": 1, "b": 2}),
        ("mcp__echo__add", {"a": 3, "b": 4}),
        "done",
        ui=ui,
        preset="workspace-edit",
        extensions=True, first_prompt="Add twice",
    )
    results = tool_results(session)
    assert len(results) == 2
    assert results[0].text() == "3" and not results[0].is_error
    assert results[1].text() == "7" and not results[1].is_error
    # First call prompted ("a"), second call reused saved fingerprint-bound grant without prompting.
    assert len(ui.questions) == 1

    # Change server env -> config fingerprint changes -> reconnected tool must prompt again (and "n" blocks it).
    write_servers(cfg_path, echo=stdio(str(SERVER), env={"SERVER_TAG": "v2"}))
    session.prompt("/mcp reconnect")
    run_turn(session, "Add after config change", tool_reply("mcp__echo__add", {"a": 5, "b": 6}), "done")
    latest = tool_results(session)[-1]
    assert latest.is_error
    assert len(ui.questions) == 2


@pytest.mark.parametrize("wire, frames, error", [
    (b"abcd\n\r\nxy\n", [b"abcd", b"", b"xy"], None),
    (b"\n", [b""], None),
    (b"abc", [], "incomplete"),
    (b"abcde\n", [], "exceeded"),
])
def test_mcp_stdio_frame_boundaries(monkeypatch, wire, frames, error):
    monkeypatch.setattr(transport, "_MESSAGE_LIMIT", 4)
    stream = io.BytesIO(wire)
    assert [transport._read_stdio_line(stream) for _ in frames] == frames
    if error:
        with pytest.raises(mcp_ext.MCPConnectionError, match=error):
            transport._read_stdio_line(stream)
    else:
        assert transport._read_stdio_line(stream) is None


def test_mcp_windows_host_path_and_cmd_bat_resolution():
    """Native Windows Host MCP resolves commands via PATH and wraps .cmd/.bat with cmd.exe."""
    mcp_mod = mcp_ext

    def fake_which(cmd, path=None):
        return {
            "npx": r"C:\Program Files\nodejs\npx.cmd",
            "tool.bat": r"C:\tools\tool.bat",
            "python": r"C:\Python313\python.exe",
        }.get(cmd)

    npx_argv = mcp_mod._resolve_host_argv(
        "npx", ["-y", "@modelcontextprotocol/server-filesystem", "C:\\my repo"],
        {"PATH": r"C:\Program Files\nodejs", "COMSPEC": r"C:\Windows\System32\cmd.exe"},
        platform_nt=True, which=fake_which,
    )
    assert npx_argv == (
        r"C:\Windows\System32\cmd.exe", "/d", "/c", "call",
        r"C:\Program Files\nodejs\npx.cmd", "-y", "@modelcontextprotocol/server-filesystem", "C:\\my repo",
    )

    bat_argv = mcp_mod._resolve_host_argv(
        "tool.bat", ["--flag"], {"COMSPEC": "cmd.exe"}, platform_nt=True, which=fake_which,
    )
    assert bat_argv == ("cmd.exe", "/d", "/c", "call", r"C:\tools\tool.bat", "--flag")

    exe_argv = mcp_mod._resolve_host_argv(
        "python", ["-V"], {}, platform_nt=True, which=fake_which,
    )
    assert exe_argv == (r"C:\Python313\python.exe", "-V")


def test_mcp_tool_crash_stderr_is_retained_in_diagnostic_log(make_session, project):
    write_servers(Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json", echo=stdio(*peer_args("crash")))
    session = make_session(
        ("mcp__echo__boom", {}),
        "done",
        extensions=True, first_prompt="Trigger failing MCP tool",
    )
    failed = tool_results(session)[-1]
    assert failed.is_error
    error_id = failed.details["error"]["error_id"]
    context = session.diagnostics.lookup(error_id)["context"]
    assert "mcp-real-stderr-sentinel" in context["stderr"]
    assert context["server"] == "echo"


def test_mcp_bounded_startup_does_not_block_cold_start_and_cancels_cleanly(make_session, project, tmp_path):
    """A hanging MCP server must not block AgentSession startup past the bounded grace window."""
    hang = tmp_path / "hang_mcp.py"
    hang.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    cfg = Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json"
    write_servers(cfg, fast=stdio(str(SERVER)), slow=stdio(str(hang), timeout=30))
    started = time.monotonic()
    session = make_session(settings={"execution": {"mode": "no-limit"}})
    elapsed = time.monotonic() - started
    assert elapsed < 5.0, f"MCP startup blocked cold start for {elapsed:.2f}s"
    # Fast server is already published; slow server reports connecting.
    assert session.tool("mcp__fast__echo") is not None
    status = json.loads(
        session.tool("mcp_status").execute({}, ToolContext("st", project, threading.Event())).as_text()
    )
    by_name = {row["server"]: row for row in status["servers"]}
    assert by_name["fast"]["state"] == "ready"
    assert by_name["slow"]["state"] == "connecting"
    assert session.tool("mcp_status").execution_scope == "broker"
    # Shutting down cancels the hanging handshake promptly without leaking threads.
    close_start = time.monotonic()
    session.shutdown()
    assert time.monotonic() - close_start < 5.0
    alive = [t.name for t in threading.enumerate() if t.name.startswith("mcp-slow")]
    assert not alive


def test_mcp_tool_name_collision_disambiguation_and_filtering(make_session, project):
    """Long truncated names and punctuation-normalized duplicates are disambiguated; include/exclude filter tools."""
    prefix = "create_pull_request_review_comment_for_enterprise_repository_"
    cfg = Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json"
    write_servers(cfg, col=stdio(*peer_args("collision", prefix), excludeTools=["secret_*"]))
    session = make_session(settings={"execution": {"mode": "no-limit"}})
    mcp_tools = [t for t in session.tools_for("main") if t.name.startswith("mcp__col__")]
    assert len(mcp_tools) == 4
    assert all(len(t.name) <= 64 for t in mcp_tools)
    assert not any("secret_admin" in t.name for t in mcp_tools)
    ctx = ToolContext("c", project, threading.Event())
    returned = {t.execute({}, ctx).as_text() for t in mcp_tools}
    assert returned == {f"{prefix}alpha", f"{prefix}beta", "foo.bar", "foo_bar"}


def test_mcp_config_precedence_and_reconnect_reloads_settings_and_call_timeout(make_session, project):
    """Trusted project mcp.json overrides user settings.json; reconnect reloads settings.json; callTimeout & cancel work."""
    home = Path(os.environ["VIRGO_HOME"])
    # User settings.json defines 'svc' -> broken; trusted project .virgo/mcp.json overrides 'svc' -> echo server.
    write_servers(home / "private" / "settings.json", svc={"command": "/nonexistent/user-cmd"})
    write_servers(project / ".virgo" / "mcp.json", svc=stdio(str(SERVER), includeTools=["echo"]))
    session = make_session(trust_project_extensions=True, settings={"execution": {"mode": "no-limit"}})
    assert session.tool("mcp__svc__echo") is not None
    assert session.tool("mcp__svc__add") is None  # filtered out by includeTools

    # Removing project override and updating user settings.json is picked up by /mcp reconnect.
    (project / ".virgo" / "mcp.json").unlink()
    write_servers(home / "private" / "settings.json", svc=stdio(*peer_args("slow"), callTimeout=0.25))
    session.prompt("/mcp reconnect")
    sleep_tool = session.tool("mcp__svc__sleep")
    assert sleep_tool is not None

    # Cancelled call marks details['cancelled'] = True.
    aborted = threading.Event()
    aborted.set()
    cancel_res = sleep_tool.execute({}, ToolContext("cancel", project, aborted))
    assert cancel_res.is_error and cancel_res.details.get("cancelled") is True

    # Per-call cancellation leaves the multiplexed connection available.
    timeout_res = sleep_tool.execute({}, ToolContext("to", project, threading.Event()))
    assert timeout_res.is_error and "Remote outcome unknown" in timeout_res.as_text()
    state = session.tool("mcp_status").execute({"server": "svc"}, ToolContext("status", project, threading.Event()))
    assert json.loads(state.as_text())["servers"][0]["state"] == "ready"


def test_mcp_colliding_server_names_are_order_independent_across_startup_and_reconnect(
    make_session, project
):
    """Servers normalizing identically (e.g. prod.api and prod_api) keep stable tool names regardless of arrival order."""
    cfg = Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json"
    def set_delays(dot, under):
        entries = {
            name: {"command": sys.executable, "args": peer_args("tagged"),
                   "env": {"SERVER_TAG": tag, "HANDSHAKE_DELAY": delay}}
            for name, tag, delay in (("prod.api", "dot", dot), ("prod_api", "under", under))
        }
        write_servers(cfg, **entries)

    # prod.api is configured first but finishes handshake after prod_api.
    set_delays("0.3", "0")
    session = make_session(settings={"execution": {"mode": "no-limit"}})
    ctx = ToolContext("c", project, threading.Event())
    # Neither colliding server claims the unsuffixed ambiguous name.
    assert session.tool("mcp__prod_api__update") is None
    before_tools = [t for t in session.tools_for("main") if t.name.startswith("mcp__prod_api__update_")]
    assert len(before_tools) == 2
    before_map = {t.name: t.execute({}, ctx).as_text() for t in before_tools}
    assert set(before_map.values()) == {"dot", "under"}

    # Reconnecting (config order, reversed delays) must preserve the exact name -> server mapping.
    set_delays("0", "0.3")
    session.prompt("/mcp reconnect")
    after_tools = [t for t in session.tools_for("main") if t.name.startswith("mcp__prod_api__update_")]
    after_map = {t.name: t.execute({}, ctx).as_text() for t in after_tools}
    assert after_map == before_map


class _MCPPeer(LoopbackHTTPServer):
    """Wire peer with observable requests, TCP connections and controllable failure modes."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _MCPHandler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.requests = []
        self.connections = set()
        self.feeds = {}
        self.call_started = threading.Event()
        self.stopping = threading.Event()
        self.mode = "ok"
        self.error_message = ""
        self.capabilities = {"tools": {}}
        self.tools = [{"name": "update", "inputSchema": {"type": "object", "properties": {}}}]

    def config(self, transport):
        return {"url": f"{self.url}/{transport}", "type": transport, "timeout": 4, "callTimeout": 6}


def test_mcp_peer_binds_without_name_resolution(monkeypatch):
    def unavailable(*args):
        raise OSError("reverse DNS unavailable")

    monkeypatch.setattr("socket.getfqdn", unavailable)
    with _MCPPeer() as peer:
        assert peer.server_address == ("127.0.0.1", peer.server_port)
        assert peer.server_port > 0


class _MCPHandler(FixtureHandler):
    protocol_version = "HTTP/1.1"
    server: _MCPPeer


    def handle(self):
        self.server.connections.add(self.connection)
        try:
            super().handle()
        except ConnectionError:
            pass  # The caller can cancel an outstanding HTTP request.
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
        endpoint = f"/messages/{id(feed)}"
        if query := urlsplit(self.path).query:
            endpoint += "?" + query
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
        message = {"jsonrpc": "2.0", "id": req["id"]}
        headers = {}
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
                if feed is not None:
                    self.reply(202)
                else:
                    self.stalled()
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


@pytest.mark.parametrize(("entry", "field"), [
    ({}, "command.*url|url.*command"),
    ({"command": "true", "url": "http://host"}, "command.*url|url.*command"),
    ({"url": "http://host", "args": []}, "args"),
    ({"url": "http://host", "env": None}, "env"),
    ({"command": "true", "headers": {}}, "headers"),
    ({"command": "true", "type": "sse"}, "type"),
    ({"url": "http://host", "transport": "stdio"}, "transport"),
    ({"url": "http://host", "transport": "ws"}, "transport"),
    ({"url": "http://host", "type": None}, "type"),
    ({"url": "http://host", "type": "http", "transport": "sse"}, "type.*transport|transport.*type"),
    *[({"url": url}, "url") for url in (
        None, "", "/relative", "ws://host", "https:///path", "http://localhost:no",
        "http://localhost:65536", "http://localhost:", "http://[::1", "http://[::1]junk",
        "http://bad host", "https://host/path#", "https://host/#fragment",
        "http://local\nhost", "http://host/q?x=\x7f",
    )],
    *[({"url": "http://host", "headers": headers}, "headers") for headers in (
        [], None, {"name": 2}, {1: "v"}, {"A": "one", "a": "two"}, {"": "x"}, {"Bad Key": "x"},
        {"a": "x\ry"}, {"a": "x\ny"}, {"a": "x\x00y"}, {"a": "é"}, {"a": " trailing "},
    )],
    ({"url": "http://host", "headers": {"x": "${MCP_ABSENT_HEADER}"}}, "MCP_ABSENT_HEADER"),
    *[({"command": command}, "command") for command in ("", "   ", "${VIRGO_UNSET_MCP_CMD}")],
    *[({"command": "python", "args": [arg]}, "args") for arg in (None, 123)],
    *[({"command": "python", "env": {"KEY": value}}, "env") for value in (None, 42)],
    *[({"command": "python", "timeout": timeout}, "timeout") for timeout in (True, -1)],
])
def test_mcp_transport_config_fails_before_allocation(entry, field, project, monkeypatch):
    monkeypatch.delenv("MCP_ABSENT_HEADER", raising=False)
    monkeypatch.delenv("VIRGO_UNSET_MCP_CMD", raising=False)
    ctx = HostContext.unrestricted(project)

    def unexpected(*args, **kwargs):
        pytest.fail("invalid configuration allocated transport resources")

    monkeypatch.setattr(os, "pipe", unexpected)
    monkeypatch.setattr(threading.Thread, "start", unexpected)
    monkeypatch.setattr(asyncio, "new_event_loop", unexpected)
    with pytest.raises(mcp_ext.MCPConnectionError, match=field):
        mcp_ext._Connection("invalid", entry, ctx)


@pytest.mark.parametrize("url", ["http://localhost", "https://example.org:443/path",
                                "http://127.0.0.1:1234", "http://[::1]:8080/mcp"])
def test_mcp_url_config_accepts_absolute_endpoints(url):
    mcp_ext._validate_config({"url": url})


def test_mcp_stdio_fingerprint_stays_byte_compatible(project):
    config = {"type": "stdio", "command": "工具", "args": ["b", "a"], "env": {"Z": "1", "A": "2"}}
    connection = mcp_ext._Connection("stdio", config, HostContext.unrestricted(project))
    assert connection.fingerprint == (
        "6a042056e297f88c243a880d50f4cffaa3b099fde4b3d4c0430f387c38a380cd"
    )


def _remote_tool(session):
    tool = session.tool("mcp__remote__update")
    assert tool is not None, session.tool("mcp_status").execute({}, ToolContext("s", session.cwd, threading.Event())).as_text()
    return tool


def _remote_state(session):
    return session.tool("mcp_status").execute({}, ToolContext("s", session.cwd, threading.Event())).details["mcp_status"][0]["state"]


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
def test_mcp_url_session_lifecycle(mcp_peer, transport, make_session, monkeypatch):
    peer = mcp_peer
    monkeypatch.setenv("MCP_TEST_HEADER", "expanded-value")
    config = dict(peer.config(transport), headers={"X-Identity": "${MCP_TEST_HEADER}"})
    if transport == "streamable-http":
        del config["type"]
    pending = []
    new_loop = asyncio.new_event_loop

    def tracked_loop():
        loop = new_loop()
        close = loop.close

        def tracked_close():
            pending.extend(asyncio.all_tasks(loop))
            close()

        loop.close = tracked_close
        return loop

    monkeypatch.setattr(asyncio, "new_event_loop", tracked_loop)
    session = make_session(settings={"mcpServers": {"remote": config}})
    tool = _remote_tool(session)
    result = tool.execute({}, ToolContext("c", session.cwd, threading.Event()))
    assert result.as_text() == "updated"
    boundary = result.details["boundary"]
    assert boundary["transport"] == transport
    assert "payload_started" not in boundary and "cleanup" not in boundary
    assert all(h["x-identity"] == "expanded-value" for _, _, h in peer.requests)
    assert not any(t.name == "mcp-remote-stderr" for t in threading.enumerate())
    peer.call_started.clear()
    peer.mode = "hang"
    signal = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        hung = pool.submit(tool.execute, {}, ToolContext("hung", session.cwd, signal))
        assert peer.call_started.wait(2)
        start = time.monotonic()
        signal.set()
        aborted = hung.result(timeout=2)
        assert time.monotonic() - start <= 2
        assert aborted.is_error and aborted.details["status"] == "aborted" and aborted.details["cancelled"] is True
    wait_until(lambda: any(m == "notifications/cancelled" for m, _, _ in peer.requests), timeout=2)
    session.shutdown()
    assert not pending
    wait_until(lambda: not peer.connections)
    assert not any(t.name.startswith("mcp-remote") for t in threading.enumerate())
    if transport == "streamable-http":
        assert any(method == "DELETE" for method, _, _ in peer.requests)


@pytest.mark.parametrize(("transport", "fault"), [
    ("streamable-http", "expire"), ("streamable-http", "crash"), ("sse", "crash"), ("sse", "idle"),
    ("streamable-http", "redirect"), ("sse", "redirect"),
])
def test_mcp_url_failure_and_explicit_reconnect(mcp_peer, transport, fault, make_session):
    peer = mcp_peer
    session = make_session(settings={"mcpServers": {"remote": peer.config(transport)}})
    tool = _remote_tool(session)
    if fault == "idle":
        next(iter(peer.feeds.values())).put(None)
        wait_until(lambda: _remote_state(session) == "unavailable")
    peer.mode = fault
    ctx = ToolContext("c", session.cwd, threading.Event())
    failed = tool.execute({}, ctx)
    assert failed.is_error
    assert "/mcp reconnect" in failed.as_text()
    assert _remote_state(session) == "unavailable"
    assert not any(path == "/replayed" for _, path, _ in peer.requests)
    assert sum(method == "tools/call" for method, _, _ in peer.requests) == (0 if fault == "idle" else 1)
    peer.mode = "ok"
    session.prompt("/mcp reconnect")
    assert _remote_tool(session).execute({}, ctx).as_text() == "updated"


@pytest.mark.parametrize(("header", "scheme", "credential", "expected"), [
    ("Authorization", "Bearer", "opaque-credential", "[redacted]"),
    ("Proxy-AUTHORIZATION", "Basic", "dXNlcjpwYXNz", "[redacted]"),
    ("authorization", "Token", "abc", "[redacted]"),
    ("Authorization", "ApiKey", "opaque.key", "[redacted]"),
    ("Authorization", "Token", "to", "to"),
    ("X-Label", "Label", "public", "public"),
])
def test_mcp_literal_header_redaction(header, scheme, credential, expected):
    value = f"{scheme}  {credential}"
    secrets = mcp_ext._secrets({"headers": {header: value}})
    message = f"Header ({value}), scheme ({scheme}), supplied ({credential})"
    assert safe_text(message, secrets=secrets) == f"Header ([redacted]), scheme ({scheme}), supplied ({expected})"


@pytest.mark.parametrize("mode", ["rpc-error", "tool-error", "bad-init"])
def test_mcp_url_redacts_errors_and_diagnostics(mcp_peer, mode, make_session, monkeypatch):
    peer = mcp_peer
    values = ["cred/user", "cred%2Fuser", "pass:word", "pass%3Aword", "q+test secret", "q%2Btest+secret",
              "custom-header-value", "opaque%3Avalue", "opaque:value", "prefix custom-header-value"]
    peer.error_message = "peer error " + " | ".join(values) + " | Basic dXNlcjpwYXNz | supplied dXNlcjpwYXNz"
    url = peer.url.replace("//", "//cred%2Fuser:pass%3Aword@") + "/http?key=q%2Btest+secret"
    monkeypatch.setenv("MCP_TEST_HEADER", "custom-header-value")
    config = {"url": url, "headers": {"X-Custom": "prefix ${MCP_TEST_HEADER}", "X-Opaque": "opaque%3Avalue",
                                      "Proxy-Authorization": "Basic dXNlcjpwYXNz"}}
    peer.mode = mode if mode == "bad-init" else "ok"
    session = make_session(settings={"mcpServers": {"remote": config}})
    if mode == "bad-init":
        session.prompt("/mcp")
        records = [rec for rec in session.diagnostics.recent() if rec["phase"] == "mcp.connect"]
        assert records
        diagnostic = json.dumps(records) + session.ui.text
    else:
        peer.mode = mode
        res = _remote_tool(session).execute({}, ToolContext("c", session.cwd, threading.Event()))
        assert res.is_error
        diagnostic = res.as_text() + json.dumps(res.details)
        assert _remote_state(session) == "ready"
    assert "peer error" in diagnostic
    assert " | [redacted] | supplied [redacted]" in diagnostic
    assert "dXNlcjpwYXNz" not in diagnostic
    for value in values:
        assert value not in diagnostic


def test_mcp_url_mutating_approval_tracks_endpoint_and_expanded_headers(mcp_peer, broker_session, monkeypatch):
    cfg = Path(os.environ["VIRGO_HOME"]) / "private" / "mcp.json"
    entry = {"url": mcp_peer.url + "/http?tenant=blue", "headers": {"X-Key": "${MCP_TEST_HEADER}", "Y": "ok"}}

    def save():
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"mcpServers": {"remote": entry}}))

    monkeypatch.setenv("MCP_TEST_HEADER", "first-value")
    save()
    ui = RecordingUI(["a", "n", "n", "a", "n"])
    session = broker_session(ui=ui, extensions=True)

    def call():
        run_turn(session, "Update the remote record", tool_reply("mcp__remote__update", {}), "done")
        return tool_results(session)[-1]

    assert not call().is_error
    entry.update(type="http", transport="streamable-http", headers={"y": "ok", "x-key": "${MCP_TEST_HEADER}"})
    save()
    session.prompt("/mcp reconnect")
    assert not call().is_error and len(ui.questions) == 1
    monkeypatch.setenv("MCP_TEST_HEADER", "second-value")
    session.prompt("/mcp reconnect")
    assert call().is_error and len(ui.questions) == 2
    monkeypatch.setenv("MCP_TEST_HEADER", "first-value")
    entry["url"] = mcp_peer.url + "/http?tenant=green"
    save()
    session.prompt("/mcp reconnect")
    assert call().is_error and len(ui.questions) == 3
    # At a URL that serves both protocols, changing only the transport revokes the grant.
    entry.update(url=mcp_peer.url + "/sse", type="http")
    save()
    session.prompt("/mcp reconnect")
    assert not call().is_error and len(ui.questions) == 4
    before = _remote_tool(session).config_fingerprint
    entry.update(type="sse", transport="sse")
    save()
    session.prompt("/mcp reconnect")
    assert _remote_tool(session).config_fingerprint != before
    assert call().is_error and len(ui.questions) == 5
    assert sum(method == "tools/call" for method, _, _ in mcp_peer.requests) == 3


@pytest.mark.pty
def test_mcp_url_repl_exit_closes_connections(mcp_peer, project):
    home = Path(os.environ["VIRGO_HOME"])
    entries = {t: mcp_peer.config(t) for t in ("sse", "streamable-http")}
    (home / "private").mkdir(parents=True, exist_ok=True)
    (home / "private" / "mcp.json").write_text(json.dumps({"mcpServers": entries}))
    argv = [sys.executable, "-m", "virgo", "--ui", "plain", "--no-session", "--model", "faux/demo",
            "--permission", "no-limit"]
    with PtyClient(project, home, argv) as terminal:
        wait_until(lambda: sum(m == "tools/list" for m, _, _ in mcp_peer.requests) == 2)
        terminal.send(b"/exit\r")
        assert terminal.finish() == 0
        assert b"Task was destroyed" not in terminal.output
    wait_until(lambda: not mcp_peer.connections)
    assert any(m == "DELETE" for m, _, _ in mcp_peer.requests)


def test_mcp_invalid_endpoints_start_no_workers(make_session, monkeypatch):
    started = []
    original = threading.Thread.start

    def watch(thread):
        started.append(thread.name)
        original(thread)

    monkeypatch.setattr(threading.Thread, "start", watch)
    session = make_session(settings={"mcpServers": {"invalid": {"url": "ftp://localhost"}}})
    session.prompt("/mcp reconnect")
    assert "url" in session.ui.text
    assert not any(name.startswith(("mcp-", "ThreadPoolExecutor")) for name in started)


def test_mcp_url_close_with_stalled_session_delete(mcp_peer, make_session):
    session = make_session(settings={"mcpServers": {"remote": mcp_peer.config("http")}})
    _remote_tool(session)
    mcp_peer.mode = "hang-delete"
    with ThreadPoolExecutor(1) as pool:
        closed = pool.submit(session.shutdown)
        try:
            closed.result(timeout=3)
        finally:
            mcp_peer.stopping.set()
    wait_until(lambda: not mcp_peer.connections)
    assert any(m == "DELETE" for m, _, _ in mcp_peer.requests)
    assert not any(t.name.startswith("mcp-remote") for t in threading.enumerate())


def test_mcp_url_shutdown_during_reconnect(mcp_peer, make_session):
    session = make_session(settings={"mcpServers": {"remote": mcp_peer.config("http")}})
    _remote_tool(session)
    mcp_peer.mode = "hang-init"
    with ThreadPoolExecutor(1) as pool:
        reconnect = pool.submit(session.commands.get("mcp").fn, session, "reconnect")
        wait_until(lambda: sum(m == "initialize" for m, _, _ in mcp_peer.requests) == 2)
        try:
            session.shutdown()
            reconnect.result(timeout=2)
            assert not any(t.name.startswith("mcp-remote") for t in threading.enumerate())
        finally:
            mcp_peer.stopping.set()
    wait_until(lambda: not mcp_peer.connections)


def test_mcp_sse_failed_post_redacts_sdk_errors(mcp_peer, make_session, caplog):
    config = mcp_peer.config("sse")
    config["url"] += "?tenant=private%2Ftenant"
    session = make_session(settings={"mcpServers": {"remote": config}})
    mcp_peer.mode = "redirect"
    failed = _remote_tool(session).execute({}, ToolContext("c", session.cwd, threading.Event()))
    assert "/mcp reconnect" in failed.as_text()
    assert "private%2Ftenant" not in caplog.text and "private/tenant" not in caplog.text


@pytest.mark.parametrize("filename", ["mcp.json", "settings.json"])
def test_mcp_url_rejects_repeated_header_in_json_file(mcp_peer, make_session, filename):
    entry = '{"url": "' + mcp_peer.url + '", "headers": {"X-Key": "first", "X-Key": "second"}}'
    private = Path(os.environ["VIRGO_HOME"]) / "private"
    private.mkdir(parents=True, exist_ok=True)
    (private / filename).write_text('{"mcpServers": {"remote": ' + entry + '}}')
    session = make_session()
    assert _remote_state(session) == "unavailable"
    session.prompt("/mcp")
    assert "headers" in session.ui.text and "duplicate" in session.ui.text
    assert not mcp_peer.requests


def test_mcp_delivers_structured_fields_alongside_summary_once(report_session):
    session = report_session
    fields = {"next_cursor": "page2", "count": 5}

    def query(*texts):
        set_report(session, *({"type": "text", "text": text} for text in texts), structuredContent=fields)
        run_turn(session, "inspect", tool_reply(REPORT, {}), "ok")
        return tool_results(session)[-1]

    result = query("Five matches")
    assert result.content[0].text == "Five matches"
    assert json.loads(result.content[1].text) == fields
    duplicate = query("Five matches", json.dumps(fields, indent=2, sort_keys=True))
    assert len(duplicate.content) == 2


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
        ("mcp__first__lookup", {}, "held-read"),
        ("list_mcp_resources", {"server": "first"}, "resource"),
        ("mcp__first__update", {}, "unannotated"),
        ("mcp__first__store", {}, "write"),
        ("list_mcp_resources", {"server": "first"}, "later-read"),
        ("mcp__second__update", {}, "other-server"),
    ]
    wait_until(lambda: all(session.tool(name) for name, _, _ in batch))
    readers = threading.Barrier(2, timeout=5)
    other_done = threading.Event()
    trace = []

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
    assert not [result.text() for result in tool_results(session) if result.is_error]
    assert trace.index(("resource", "end")) < trace.index(("other-server", "start"))
    assert trace.index(("other-server", "end")) < trace.index(("held-read", "end"))
    assert trace[-6:] == [(tag, phase) for tag in ("unannotated", "write", "later-read")
                          for phase in ("start", "end")]


def test_resource_only_servers_route_overlapping_uris_and_paginate(make_session, project):
    peer = str(SUPPORT / "mcp_resource_peer.py")
    write_servers(project / ".virgo" / "mcp.json", first=stdio(peer, "one"), second=stdio(peer, "two"))
    session = make_session()
    def invoke(name, **args):
        run_turn(session, "inspect schema", tool_reply(name, args), "done")
        result = tool_results(session)[-1]
        assert not result.is_error, result.text()
        return json.loads(result.text())

    wait_until(lambda: session.tool("read_mcp_resource") and
               len(session.tool("read_mcp_resource").parameters["properties"]["server"]["enum"]) == 2)
    page = invoke("list_mcp_resources", server="first")
    uri = page["resources"][0]["uri"]
    assert invoke("list_mcp_resources", server="first", cursor=page["nextCursor"])["resources"] == []
    template, = invoke("list_mcp_resource_templates", server="second")["resourceTemplates"]
    assert template["uriTemplate"].replace("{version}", "v1") == uri
    for server, text in (("first", "one"), ("second", "two")):
        assert invoke("read_mcp_resource", server=server, uri=uri)["contents"][0]["text"] == text
    run_turn(session, "large resource", tool_reply("read_mcp_resource", {"server": "first", "uri": "schema://local/large"}), "done")
    large = tool_results(session)[-1]
    assert not large.is_error
    record_id = output_id(large.text())
    store = session.main.execution_context.outputs
    payload, _, _ = store.read(store.lookup(record_id), limit=200_000)
    assert json.loads(payload)["contents"][0]["text"] == "one" * 40_000
    binary, = invoke("read_mcp_resource", server="first", uri="schema://local/binary")["contents"]
    assert binary["uri"] == "schema://local/binary" and binary["mimeType"] == "application/octet-stream"
    assert binary["base64_chars"] == 80000 and "blob" not in binary
    assert tool_results(session)[-1].details["output_path"] == binary["output_path"]
    assert Path(binary["output_path"]).read_bytes() == b"AAEC" * 20_000
    run_turn(session, "disconnect", tool_reply("read_mcp_resource", {"server": "first", "uri": "schema://local/disconnect"}), "done")
    failed = tool_results(session)[-1]
    assert failed.is_error and "reconnect" in failed.text().lower()
    assert invoke("read_mcp_resource", server="second", uri=uri)["contents"][0]["text"] == "two"


@pytest.fixture
def deferred_catalog(make_session):
    session = make_session(refresh_models=False, extensions=False)
    api = ExtensionAPI(session, "fixture")
    discovery = ToolDiscovery(api)
    executed = []

    def publish(*names):
        entries = [(AgentTool(name, "Fixture operation", {}, lambda _, ctx: executed.append(ctx.agent) or "ok"),
                    ("main", "subagent")) for name in names]
        discovery.publish(entries, dict.fromkeys(names, "demo"))
        api.replace_tools("demo", entries)

    return session, publish, executed


def test_unpublishing_during_prepare_keeps_deferred_definition_hidden(deferred_catalog):
    session, publish, executed = deferred_catalog
    name = "mcp__demo__list_reports"
    publish(name)
    api = ExtensionAPI(session, "publisher")
    api.add_request_preparer("disconnect", lambda *_: publish(), order=0)
    run_turn(session, "Show reports", (name, {}), "done", reset=True)
    assert {name, "tool_search"}.isdisjoint(calls()[0]["tools"])
    result, = tool_results(session)
    assert result.is_error and not result.details["execution"]["started"] and executed == []


def test_deferred_dispatch_begins_on_next_request_of_selecting_runtime(deferred_catalog):
    session, publish, executed = deferred_catalog
    name = "mcp__demo__list_reports"
    publish(name)
    run_turn(session, "Show reports", faux.reply(tools=[("tool_search", {"query": "reports"}), (name, {})]),
             (name, {}), "done", reset=True)
    search, early, ready = tool_results(session)
    first, second, _ = calls()
    assert name in search.text() and name not in first["tools"] and name in second["tools"]
    assert early.is_error and early.text().endswith("Available: " + ", ".join(sorted(first["tools"])))
    assert not early.details["execution"]["started"] and ready.text() == "ok"
    child = session.create_runtime("reader", "subagent", parent=session.main)
    try:
        faux.script("test", faux.reply(tools=[(name, {})]), faux.reply("done"))
        child.agent.prompt("Show reports")
        result, = [m for m in child.messages if isinstance(m, ToolResultMessage)]
        assert name not in calls()[0]["tools"] and result.is_error and not result.details["execution"]["started"]
    finally:
        session.release_runtime(child)
    assert executed == ["main"]


@pytest.mark.parametrize(("tool", "query"), [
    ("list_reports", "listReports"), ("list_reports", "ListReports"),
    ("listReports", "list_reports"), ("ListReports", "list reports"),
    ("get_http_status", "getHTTPStatus"),
])
def test_search_matches_identifier_word_boundaries(deferred_catalog, tool, query):
    session, publish, executed = deferred_catalog
    name = "mcp__demo__" + tool
    publish(name)
    run_turn(session, "Find the operation", ("tool_search", {"query": query}), "done", reset=True)
    result, = tool_results(session)
    assert result.text().splitlines() == [name, "Total matches: 1."]
    assert name in calls()[-1]["tools"] and executed == []


def test_search_ranks_all_identifier_words_ahead_of_partial_matches(deferred_catalog):
    session, publish, executed = deferred_catalog
    name = "mcp__demo__listReports"
    publish(name, *(f"mcp__demo__archived_reports_{i}" for i in range(5)))
    run_turn(session, "Find reports", ("tool_search", {"query": "list reports"}), "done", reset=True)
    result, = tool_results(session)
    assert result.text().splitlines()[0] == name
    assert name in calls()[-1]["tools"] and executed == []


def test_opt_in_discovery_selects_mcp_tools_for_only_the_calling_runtime(make_session, project):
    write_servers(project / ".virgo" / "mcp.json", calculator=stdio(str(SERVER)))
    session = make_session(settings={"extensions": {"mcp": {"deferTools": True}}})
    wait_until(lambda: session.tool("tool_search"))
    run_turn(session, "add", tool_reply("tool_search", {"query": "add numbers"}),
             tool_reply("mcp__calculator__add", {"a": 3, "b": 2}), "done", reset=True)
    assert tool_results(session)[-1].text() == "5"
    initial, discovered, _ = calls()
    assert "mcp__calculator__add" not in initial["tools"]
    assert "mcp__calculator__add" in discovered["tools"]
    assert "mcp__calculator__echo" not in discovered["tools"]
    child = session.create_runtime("worker", "subagent", parent=session.main)
    try:
        assert "mcp__calculator__add" not in {tool.name for tool in child.request_context([]).tools}
    finally:
        session.release_runtime(child)
    # Replace the active configuration with an allowlisted catalog. The previous
    # selection must neither expose nor dispatch the removed operation.
    write_servers(project / ".virgo" / "mcp.json", calculator=stdio(str(SERVER), includeTools=["echo"]))
    session.prompt("/mcp reconnect")
    run_turn(session, "add", tool_reply("tool_search", {"query": "add"}), "done", reset=True)
    assert tool_results(session)[-1].text().startswith("No matching MCP tools.\nTotal matches: 0. Available servers:")
    assert session.tool("mcp__calculator__add") is None
    assert all("mcp__calculator__add" not in req["tools"] for req in calls())


def test_deferred_search_accumulates_matches_across_late_publication(make_session, project, monkeypatch):
    release = threading.Event()
    connect = mcp_ext._Connection.connect

    def delayed_connect(connection):
        if connection.name == "reports":
            assert release.wait(15), "test did not release delayed server"
        return connect(connection)

    monkeypatch.setattr(mcp_ext._Connection, "connect", delayed_connect)
    write_servers(project / ".virgo" / "mcp.json", calculator=stdio(str(SERVER)), reports=stdio(*peer_args("report")))
    add, echo, report = "mcp__calculator__add", "mcp__calculator__echo", "mcp__reports__report"
    try:
        session = make_session(settings={"extensions": {"mcp": {"deferTools": True}}})
        wait_until(lambda: session.tool(add))
        run_turn(session, "find addition", ("tool_search", {"query": "numbers"}), "done", reset=True)
        assert add in calls()[-1]["tools"]
    finally:
        release.set()
    wait_until(lambda: session.tool(report))
    run_turn(session, "find reports", ("tool_search", {"query": "reports"}),
             ("tool_search", {"query": "unmatched"}), "done", reset=True)
    before_search, second_match, no_match = calls()
    assert add in before_search["tools"]
    for request in (second_match, no_match):
        assert [name for name in request["tools"] if name.startswith("mcp__")] == [add, report]
    assert tool_results(session)[-1].text().startswith("No matching MCP tools.\nTotal matches: 0. Available servers:")

    child = session.create_runtime("worker", "subagent", parent=session.main)
    try:
        result = session.tool("tool_search").execute({"query": "echo"}, context(child))
        assert result.as_text().splitlines() == [echo, "Total matches: 1."]
        assert [t.name for t in child.request_context([]).tools if t.name.startswith("mcp__")] == [echo]
        assert [t.name for t in session.main.request_context([]).tools if t.name.startswith("mcp__")] == [add, report]
    finally:
        session.release_runtime(child)


def test_deferred_reconnect_refreshes_selected_schema_and_forgets_removed_names(mcp_peer, make_session):
    remote = "mcp__remote__update"
    retired = {"name": "retired", "inputSchema": {"type": "object", "properties": {}}}
    mcp_peer.tools.append(retired)
    session = make_session(settings={"extensions": {"mcp": {"deferTools": True}},
                                     "mcpServers": {"remote": mcp_peer.config("http")}})
    wait_until(lambda: session.tool(remote))
    run_turn(session, "find remote tools", ("tool_search", {"query": "remote"}), "done", reset=True)
    assert {remote, "mcp__remote__retired"} <= set(calls()[-1]["tools"])

    schema = {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
    mcp_peer.tools = [{"name": "update", "inputSchema": schema}]
    session.prompt("/mcp reconnect")
    def list_schemas(ctx):
        return faux.reply(json.dumps({t.name: t.parameters for t in ctx.tools if t.name.startswith("mcp__")}))

    run_turn(session, "what tools are available?", list_schemas, reset=True)
    assert json.loads(session.main.messages[-1].text()) == {remote: schema}
    mcp_peer.tools.append(retired)
    session.prompt("/mcp reconnect")
    run_turn(session, "check again", "ready", reset=True)
    assert session.tool("mcp__remote__retired")
    assert [name for name in calls()[0]["tools"] if name.startswith("mcp__")] == [remote]


def test_remote_timeout_allows_new_call_without_replaying(mcp_peer, make_session):
    config = {**mcp_peer.config("streamable-http"), "callTimeout": 0.3}
    session = make_session(settings={"mcpServers": {"remote": config}})
    tool = _remote_tool(session)
    mcp_peer.mode = "hang"
    ctx = ToolContext("timeout", session.cwd, threading.Event())
    result = tool.execute({}, ctx)
    assert result.is_error and "Remote outcome unknown" in result.as_text()
    mcp_peer.mode = "ok"
    assert tool.execute({}, ctx).as_text() == "updated"
    assert sum(method == "tools/call" for method, _, _ in mcp_peer.requests) == 2


def test_discovery_prefix_pages_and_server_annotations(mcp_peer, make_session):
    mcp_peer.tools = [{"name": f"files_{n}", "description": "Inspect repository files.",
                       "annotations": {"destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
                       "inputSchema": {"type": "object"}} for n in range(7)]
    session = make_session(settings={"extensions": {"mcp": {"deferTools": True}},
                                     "mcpServers": {"my-files": mcp_peer.config("http")}})
    wait_until(lambda: session.tool("tool_search"))
    search = session.tool("tool_search")
    ctx = context(session.main)
    first = search.execute({"query": "repo file"}, ctx).as_text().splitlines()
    second = search.execute({"query": "repo file", "offset": 5}, ctx).as_text().splitlines()
    assert first[-1] == "Total matches: 7. next_offset=5" and second[-1] == "Total matches: 7."
    assert len(set(first[:-1] + second[:-1])) == 7
    assert '"idempotentHint": true' in session.tool(first[0]).description
    assert "my-files" in search.execute({"query": "absent"}, ctx).as_text()


def test_embedded_binary_resource_is_recoverable(report_session):
    session = report_session
    set_report(session, {"type": "resource", "resource": {"uri": "test://blob", "mimeType": "application/octet-stream",
                                                          "blob": "AQID"}})
    result = session.tool(REPORT).execute({}, context(session.main))
    metadata = json.loads(result.as_text())
    assert metadata["encoding"] == "base64"
    read = session.tool("read").execute({"path": metadata["output_path"]}, context(session.main))
    assert read.content[-1].text == "1|AQID"


def serialized_requests(ctx):
    from virgo.ai.providers import anthropic, codex, openai, responses

    for api, adapter in (("openai", openai), ("openai-responses", responses),
                         ("openai-codex", codex), ("anthropic", anthropic)):
        yield api, adapter.build_params(Model(api, "fixture", api), ctx, StreamOptions())


def test_mcp_validates_simple_fields_and_dispatches_extended_schema_to_server(mcp_peer, make_session):
    schema = {"type": "object", "$defs": {"tag": {"oneOf": [{"const": "a"}, {"const": "b"}]}},
              "properties": {"tag": {"$ref": "#/$defs/tag"}, "count": {"type": "integer", "minimum": 1}},
              "required": ["tag", "count"]}
    mcp_peer.tools = [{"name": "update", "inputSchema": schema, "annotations": {"readOnlyHint": True}}]
    session = make_session(settings={"mcpServers": {"remote": mcp_peer.config("http")}})
    tool = session.tool("mcp__remote__update")
    assert tool.spec().parameters == schema
    run_turn(session, "Use the tool", tool_reply(tool.name, {"tag": "a", "count": 0}), "Done")
    assert tool_results(session)[-1].is_error and not mcp_peer.call_started.is_set()
    mcp_peer.mode, mcp_peer.error_message = "tool-error", "Server rejected tag"
    run_turn(session, "Try another tag", tool_reply(tool.name, {"tag": "outside", "count": "2"}), "Done")
    result = tool_results(session)[-1]
    assert mcp_peer.call_started.is_set() and result.is_error and "Server rejected tag" in result.text()


def test_mcp_missing_root_type_is_rejected_before_provider_requests(mcp_peer, make_session):
    schema = {"properties": {"city": {"type": "string"}}, "required": ["city"], "additionalProperties": False}
    mcp_peer.tools = [{"name": "update", "inputSchema": schema}, {"name": "good", "inputSchema": {"type": "object"}}]
    session = make_session(refresh_models=False, settings={"mcpServers": {"remote": mcp_peer.config("http")}})
    status = session.tool("mcp_status").execute({}, context(session.main))
    [row] = status.details["mcp_status"]
    assert row["state"] == "unavailable" and "inputSchema.type" in row["error"]
    assert session.tool("mcp__remote__update") is None
    session.main.refresh_tools()
    for api, request in serialized_requests(session.main.request_context([])):
        tools = [tool.get("function", tool) for tool in request["tools"]]
        names = {tool["name"] for tool in tools}
        assert "mcp_status" in names and names.isdisjoint({"mcp__remote__update", "mcp__remote__good"}), api


@pytest.fixture(params=[REPORT, "read_mcp_resource"])
def attachment_call(request, make_session, project):
    name = request.param
    uri = "schema://local/fixture"
    marker = "fixture-local-value"
    args = {} if name == REPORT else {"server": "echo", "uri": uri}
    argv = peer_args("report") if name == REPORT else [str(SUPPORT / "mcp_resource_peer.py")]
    session = make_session(refresh_models=False, settings={
        "mcpServers": {"echo": stdio(*argv, env={"FIXTURE_MARKER": marker})},
    })
    wait_until(lambda: session.tool(name))

    def invoke(*items):
        # The first image exercises tools/call's direct ImageContent path. Other blobs are embedded resources.
        resources = [{"uri": uri, **item} for item in items]
        if name == REPORT:
            blocks = [{"type": "resource", "resource": resource} for resource in resources]
            if items[0].get("mimeType", "").startswith("image/"):
                blocks[0] = {"type": "image", "mimeType": items[0]["mimeType"], "data": items[0]["blob"]}
            set_report(session, *blocks)
        else:
            (project / "resource.json").write_text(json.dumps({"contents": resources}), encoding="utf-8")
        return session.tool(name).execute(args, context(session.main))

    return session, name, invoke


def test_mcp_attachment_mime_and_recovery(attachment_call, pixel_png):
    session, name, invoke = attachment_call
    svg = base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg"/>').decode()
    result = invoke({"mimeType": "image/svg+xml", "blob": svg}, {"mimeType": "image/tiff", "blob": "SUkqAA=="},
                    {"mimeType": "image/png", "blob": pixel_png})
    assert not result.is_error
    images = [block for block in result.content if isinstance(block, ImageContent)]
    assert images == [ImageContent(pixel_png, "image/png")]
    entries = ([json.loads(block.text) for block in result.content if isinstance(block, TextContent)]
               if name == REPORT else json.loads(result.as_text())["contents"])
    assert entries[-1]["image_index"] == 0
    ctx = Context("", [ToolResultMessage("attachment", name, result.content, details=result.details)])
    for api, wire in serialized_requests(ctx):
        body = json.dumps(wire)
        assert pixel_png in body and svg not in body and "SUkqAA==" not in body, api
    key = "mime_type" if name == REPORT else "mimeType"
    for entry, mime, data in zip(entries[:2], ("image/svg+xml", "image/tiff"), (svg, "SUkqAA=="), strict=True):
        assert (entry[key], entry["base64_chars"], entry["encoding"]) == (mime, len(data), "base64")
        page = session.tool("read").execute({"path": entry["output_path"]}, context(session.main))
        assert page.content[-1].text == "1|" + data


def test_mcp_attachment_decoded_size_limit(attachment_call, pixel_png):
    session, _, invoke = attachment_call
    limit = 5 * 1024 * 1024
    png = base64.b64decode(pixel_png)
    for size in (limit, limit + 1):
        # Insert a correctly sized ancillary text chunk before IEND.
        note = b"Note\0".ljust(size - len(png) - 12, b" ")
        chunk = b"tEXt" + note
        framed = len(note).to_bytes(4, "big") + chunk + zlib.crc32(chunk).to_bytes(4, "big")
        data = base64.b64encode(png[:-12] + framed + png[-12:]).decode()
        result = invoke({"mimeType": "image/png", "blob": data})
        assert not result.is_error
        images = [block for block in result.content if isinstance(block, ImageContent)]
        if size == limit:
            assert len(images) == 1 and len(images[0].data) == len(data)
        else:
            assert len(images) == 0
            assert len(result.as_text().encode()) <= MAX_BYTES
            assert Path(result.details["output_path"]).read_bytes() == data.encode()


def test_mcp_attachment_write_failure_preserves_siblings_and_redacts(attachment_call, pixel_png, monkeypatch):
    session, name, invoke = attachment_call
    store = session.main.execution_context.outputs
    write = OutputPipe.write

    def fail_pdf_write(stream, data):
        if data == b"JVBERg==":
            write(stream, data[:2])
            raise OSError("fixture disk error for fixture-local-value")
        return write(stream, data)

    monkeypatch.setattr(OutputPipe, "write", fail_pdf_write)
    result = invoke({"mimeType": "application/octet-stream", "blob": "AQID"},
                    {"mimeType": "application/pdf", "blob": "JVBERg=="},
                    {"mimeType": "image/png", "blob": pixel_png}, {"text": "sibling note"})
    assert result.is_error and "already ran" in result.as_text()
    assert result.details["boundary"]["provider"] == "host"
    assert result.details["server"] == "echo" and result.details["tool"] == name
    error = result.details["error"]
    assert error["exception_type"] == "OSError" and "fixture disk error" in error["message"]
    assert "fixture-local-value" not in result.as_text() + json.dumps(result.details)
    saved_path = Path(result.details["output_path"])
    assert {path for path in store.directory.glob("*.log")} == {saved_path}
    assert json.dumps(str(saved_path)) in result.as_text() and "sibling note" in result.as_text()
    assert "JVBERg==" not in result.as_text() and "application/pdf" in result.as_text()
    assert ImageContent(pixel_png, "image/png") in result.content
    assert saved_path.read_bytes() == b"AQID"
    log = "dispatches" if name == REPORT else "resource-reads"
    assert len((session.cwd / log).read_text().splitlines()) == 1


def test_mcp_resource_disconnect_retains_redacted_stderr(make_session):
    peer = stdio(str(SUPPORT / "mcp_resource_peer.py"), env={"FIXTURE_MARKER": "fixture-local-value"})
    session = make_session(refresh_models=False, settings={"mcpServers": {"resources": peer}})
    wait_until(lambda: session.tool("read_mcp_resource"))
    run_turn(session, "Read the resource", ("read_mcp_resource", {"server": "resources",
             "uri": "schema://local/disconnect"}), "done", reset=True)
    [failed] = tool_results(session)
    assert failed.is_error and "resource peer closed" in failed.text()
    assert failed.details["boundary"]["provider"] == "host"
    error = failed.details["error"]
    assert error["cause_chain"] and error["context"]["server"] == "resources"
    stderr = session.diagnostics.lookup(error["error_id"])["context"]["stderr"]
    assert "resource peer closed" in stderr
    assert "fixture-local-value" not in failed.text() + json.dumps(failed.details) + stderr


def test_mcp_resource_rpc_error_redacts_cause_and_keeps_session(mcp_peer, make_session):
    mcp_peer.capabilities = {"resources": {}}
    config = {**mcp_peer.config("http"), "headers": {"X-Fixture": "fixture-local-value"}}
    session = make_session(refresh_models=False, settings={"mcpServers": {"remote": config}})
    wait_until(lambda: session.tool("list_mcp_resources"))
    list_resources = session.tool("list_mcp_resources")
    mcp_peer.mode = "rpc-error"
    mcp_peer.error_message = "expired cursor for fixture-local-value"
    result = list_resources.execute({"server": "remote", "cursor": "stale"}, context(session.main))
    assert result.is_error and "expired cursor" in result.as_text()
    assert "fixture-local-value" not in result.as_text() + json.dumps(result.details)
    error = result.details["error"]
    assert error["context"]["tool_name"] == "list_mcp_resources" and error["cause_chain"]
    assert result.details["boundary"] == {"provider": "host", "transport": "streamable-http"}
    assert "stderr" not in result.details and _remote_state(session) == "ready"
    mcp_peer.mode = "ok"
    assert not list_resources.execute({"server": "remote"}, context(session.main)).is_error


def test_mcp_cancelled_resource_list_has_boundary(make_session):
    peer = stdio(str(SUPPORT / "mcp_resource_peer.py"))
    session = make_session(refresh_models=False, settings={"mcpServers": {"resources": peer}})
    wait_until(lambda: session.tool("list_mcp_resources"))
    signal = threading.Event()
    signal.set()
    caller = ToolContext("cancelled", session.cwd, signal, session.main.name, origin=session.main.origin)
    result = session.tool("list_mcp_resources").execute({"server": "resources"}, caller)
    assert result.is_error and result.details["cancelled"] and result.details["status"] == "aborted"
    assert result.details["boundary"]["provider"] == "host" and "error" not in result.details


def test_mcp_budgets_once_and_rechecks_changed_hook_text(report_session, monkeypatch):
    from virgo.tools import output

    session = report_session
    set_report(session, {"type": "text", "text": "small"})
    planner = output._text_preview_plan
    inspected = []

    def track(content):
        inspected.append("".join(block.text for block in content if isinstance(block, TextContent)))
        return planner(content)

    monkeypatch.setattr(output, "_text_preview_plan", track)
    run_turn(session, "report", tool_reply(REPORT, {}), "done", reset=True)
    assert inspected.count("small") == 1
    replacement = "changed" * MAX_BYTES

    def change(result, event, _session):
        if event.tool_name == REPORT:
            result.content[0].text = replacement
        return result

    session.bus.on("tool_result", change)
    run_turn(session, "report", tool_reply(REPORT, {}), "done", reset=True)
    assert replacement in inspected and output_id(tool_results(session)[-1].text())


def test_mcp_crashed_server_connect_redacts_stderr_and_records_boundary_e2e(make_session, tmp_path):
    secret = "ghp_super_secret_token_98765"
    crasher = tmp_path / "crash_server.py"
    crasher.write_text(
        "import os, sys\n"
        "sys.stderr.write(f'startup boom token={os.environ.get(\"API_TOKEN\")}\\n')\n"
        "sys.stderr.flush()\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    session = make_session(settings={
        "execution": {"mode": "no-limit"},
        "mcpServers": {"crash": stdio(str(crasher), env={"API_TOKEN": secret}, timeout=5)},
    })
    status = session.tool("mcp_status").execute({"server": "crash"}, context(session.main))
    [row] = status.details["mcp_status"]
    assert row["state"] == "unavailable"
    assert "startup boom" in row["error"] and secret not in row["error"]
    records = [rec for rec in session.diagnostics.recent() if rec["phase"] == "mcp.connect"]
    assert records
    record = records[-1]
    assert "startup boom" in record["context"]["stderr"]
    assert secret not in json.dumps(record)
    assert record["context"]["boundary"]["provider"] == "host"
