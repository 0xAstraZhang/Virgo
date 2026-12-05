"""Harness: persistence, append-only requests, commands, hooks, extensions, notifications."""

from __future__ import annotations

import builtins
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import textwrap
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from virgo.agent import AgentTool, ToolResult
from virgo.ai.providers import faux
from virgo.ai.types import (
    AssistantMessage,
    ImageContent,
    Model,
    TextContent,
    ToolResultMessage,
    UserMessage,
    message_from_dict,
    message_to_dict,
)
from virgo.cli import main as cli
from virgo.harness.session import AgentSession, Runtime
from virgo.harness.settings import Paths
from virgo.harness.store import SessionSaveError, SessionStore
from virgo.paths import locked_file

from tests.support import REPO_ROOT
from tests.support.harness import (
    TORN_MESSAGE,
    RecordingUI,
    calls,
    run_turn,
    tool_results,
    write_legacy_session,
    write_session_records,
)
from tests.support.http import bypass_proxies, fake_api
from tests.support.sdk_streams import text_reply
from tests.support.shell import selected


def test_offline_session_runs_without_loading_http_transport(project):
    script = textwrap.dedent("""
        import sys
        from virgo.harness import AgentSession

        session = AgentSession(model="faux/offline", session=None, refresh_models=False)
        try:
            assert "virgo.ai.providers._http" not in sys.modules
            assert "send2trash" not in sys.modules
            session.prompt("hello")
            assert session.main.messages[-1].text() == "(faux) You said: hello"
            assert "httpx" not in sys.modules
        finally:
            session.shutdown()
    """)
    subprocess.run([sys.executable, "-c", script], cwd=project, check=True, timeout=30)


def test_session_persists_and_resumes(make_session, project):
    s = make_session(
        ("read", {"path": "nope.txt"}), "first answer", persist=True
    )
    s.prompt("hello")
    path = s.store.path
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert lines[0]["type"] == "session" and all(
        e["parent_id"] == lines[i]["id"] for i, e in enumerate(lines[2:], 1)
    )
    faux.script("test", faux.reply("second answer"))
    s2 = AgentSession(project, ui=RecordingUI(), model="faux/test", session=path, approval_policy="never")
    assert [type(m).__name__ for m in s2.main.messages] == [type(m).__name__ for m in s.main.messages]
    s2.prompt("again")
    assert s2.main.agent.last_text == "second answer"
    assert SessionStore.list(path.parent.parent)[0]["title"] == "hello"
    s2.shutdown()


@pytest.mark.parametrize("api", ["anthropic", "openai", "openai-responses", "openai-codex"])
def test_resumed_image_read_reaches_destination(make_session, pixel_png, monkeypatch, api):
    session = make_session(("read", {"path": "pixel.png"}, "read-1"), "done", persist=True)
    session.prompt("inspect")
    resumed = make_session(session=session.store.path)
    before = deepcopy(resumed.main.messages)
    bypass_proxies(monkeypatch)
    protocol = "responses" if api in ("openai-responses", "openai-codex") else api
    with fake_api(body=b"".join(text_reply(protocol, "seen"))) as server:
        resumed.model = resumed.main.model = Model(
            "wire-test", "reader", api, base_url=server["url"],
            options={"apiKey": "test", "authMetadata": {"accountId": "test"}},
        )
        resumed.prompt("continue")
        assert resumed.main.agent.last_text == "seen"
        [request] = server["requests"]

    assert resumed.main.messages[:-2] == before
    _, _, result, _ = before
    assert result.content == session.main.messages[2].content == [TextContent("Image: pixel.png (image/png, 67 bytes)"), ImageContent(pixel_png, "image/png")]
    entries = SessionStore.load(session.store.path).entries
    stored_users = [e["message"]["content"] for e in entries if e["type"] == "message" and e["message"]["role"] == "user"]
    assert stored_users == ["inspect", "continue"]
    url = f"data:image/png;base64,{pixel_png}"
    if api == "anthropic":
        _, call, reply, _, _ = request["json"]["messages"]
        assert call["content"][0]["id"] == reply["content"][0]["tool_use_id"] == "read-1"
        assert reply["content"][0]["content"] == [
            {"type": "text", "text": "Image: pixel.png (image/png, 67 bytes)"},
            {"type": "image", "source": {"type": "base64", "data": pixel_png, "media_type": "image/png"}},
        ]
    elif api == "openai":
        tail = request["json"]["messages"][-5:]
        assert [m["role"] for m in tail] == ["assistant", "tool", "user", "assistant", "user"]
        call, reply, attachment, _, _ = tail
        assert call["tool_calls"][0]["id"] == reply["tool_call_id"] == "read-1"
        assert reply["content"] == "Image: pixel.png (image/png, 67 bytes)"
        assert attachment == {"role": "user", "content": [
            {"type": "text", "text": "Image from tool call read-1."}, {"type": "image_url", "image_url": {"url": url}},
        ]}
    else:
        _, call, reply, _, _ = request["json"]["input"]
        assert call["call_id"] == reply["call_id"] == "read-1"
        assert reply["output"] == [
            {"type": "input_text", "text": "Image: pixel.png (image/png, 67 bytes)"}, {"type": "input_image", "image_url": url, "detail": "auto"},
        ]


def test_tool_completion_order_survives_reload_without_changing_model_history(make_session):
    release_slow = threading.Event()

    def slow(args, ctx):
        assert release_slow.wait(2), "fast completion must reach the transcript before the slow one"
        return ToolResult([TextContent("slow result"), ImageContent("aGVsbG8=", "image/png")])

    session = make_session(
        faux.reply(tools=[("slow", {}, "slow-id"), ("fast", {}, "fast-id")]),
        "done",
        persist=True,
    )
    runtime = Runtime(
        session, "main", "main", store=session.store,
        tools=[
            AgentTool("slow", "slow", {"type": "object"}, slow),
            AgentTool("fast", "fast", {"type": "object"}, lambda args, ctx: "fast result"),
        ],
    )

    def release_on_fast_result(event):
        if event.type == "tool_execution_end" and event.tool_call_id == "fast-id":
            release_slow.set()

    runtime.agent.subscribe(release_on_fast_result)
    runtime.agent.prompt("go")
    restored = SessionStore.load(session.store.path)
    records = restored.custom("transcript_tool_result")
    assert [record["tool_call_id"] for record in records] == ["fast-id", "slow-id"]
    assert all(record["agent"] == "main" and record["args"] == {} for record in records)
    result = message_from_dict(records[1]["message"])
    assert result.tool_name == "slow" and result.text() == "slow result"
    assert isinstance(result.content[1], ImageContent)
    assert result.details["duration"] >= 0 and not result.is_error
    context, ids = restored.build_context()
    assert context == runtime.messages
    assert ids == runtime.ids
    assert [message.tool_call_id for message in context if isinstance(message, ToolResultMessage)] == [
        "slow-id", "fast-id",
    ]


def test_sandbox_boundaries_are_compact_only_on_disk(project, tmp_path):
    store = SessionStore.new(tmp_path / "sessions", project)
    grants = {
        "read_paths": ["/project", "/shared/docs"], "write_paths": ["/project"],
        "network_allowed": False, "unrestricted": False, "web_allowed": True,
    }
    denied = [f"/home/user/.config/credentials/private-{i}" for i in range(13)]
    policy = {**grants, "read_deny_paths": denied, "write_deny_paths": denied}
    audit = {
        "provider": "sandbox", "backend": "seatbelt", "workspace": "/project", "revision": 3,
        "state": "established", "payload_started": True, "side_effects": "possible",
        "cleanup": "executor_completed", "native_support": "checked_at_launch", "windows_network": None,
    }
    result = ToolResult.text("ok", details={"duration": 0.5, "boundary": {
        **audit, "requested": policy, "effective": {"file_tools": policy, "native_process": {
            **policy, "runtime_read_dependencies": ["/usr/bin"], "ambient_read_access": "POSIX read-only",
        }},
        "runtime_read_dependencies": ["/usr/bin"], "unmanaged": ["broker", "hooks", "MCP services"],
    }})
    original = deepcopy(result.details)
    ids = []
    for i in range(12):
        message = ToolResultMessage(str(i), "bash", result.content, details=result.details)
        data = {"tool_call_id": str(i), "message": message_to_dict(message)}
        store.append("custom", kind="transcript_tool_result", data=data)
        ids.append(store.append_message(message))
        assert data["message"]["details"] == message.details == result.details == original

    assert all(m.details == original for m in store.build_context()[0])
    assert all(r["message"]["details"] == original for r in store.custom("transcript_tool_result"))
    rows = [json.loads(line) for line in store.path.read_text(encoding="utf-8").splitlines()[1:]]
    boundaries = [row.get("data", row)["message"]["details"]["boundary"] for row in rows]
    assert len(boundaries) == 24
    before = len(json.dumps(original["boundary"], ensure_ascii=False).encode()) * len(boundaries)
    after = sum(len(json.dumps(b, ensure_ascii=False).encode()) for b in boundaries)
    assert after <= 0.30 * before, f"Persisted boundary bytes: {before} -> {after}"

    restored = SessionStore.load(store.path)
    messages, message_ids = restored.build_context()
    assert (messages, message_ids) == restored.build_full_context() and message_ids == ids
    transcript = [r["message"]["details"] for r in restored.custom("transcript_tool_result")]
    assert len(messages) == len(transcript) == 12
    assert transcript == [{"duration": 0.5, "boundary": audit}] * 12
    for message in messages:
        assert message.details == {"duration": 0.5, "boundary": {**audit, "effective": {"native_process": grants}}}


def test_store_preserves_extension_result_payloads(project, tmp_path):
    store = SessionStore.new(tmp_path / "sessions", project)
    for details in (["extension", {"requested": [1]}], {"boundary": ["custom"]}, {"custom": {"effective": 3}}):
        message = ToolResultMessage("id", "extension", [], details=details)
        store.append_message(message)
        store.append("custom", kind="transcript_tool_result", data={"message": message_to_dict(message)})
    store.append("custom", kind="extension", data={"message": {"details": {"boundary": {"requested": [1]}}}})
    assert SessionStore.load(store.path).entries == store.entries


def test_run_boundaries_preserve_notification_runs_without_entering_context(make_session):
    session = make_session("First answer", "Notification answer", persist=True, first_prompt="First request")
    session.notify("Background task finished", source="jobs")
    assert session.run_pending()
    restored = SessionStore.load(session.store.path)
    assert [entry.get("kind", entry["type"]) for entry in restored.branch()] == [
        "transcript_run_start", "message", "model_attempt_start", "request_header", "transcript_stream",
        "model_attempt_end", "message", "transcript_run_end",
        "transcript_run_start", "message", "model_attempt_start", "transcript_stream",
        "model_attempt_end", "message", "transcript_run_end",
    ]
    assert restored.custom("transcript_run_start") == [{"agent": "main"}, {"agent": "main"}]
    assert restored.custom("transcript_run_end") == [{"agent": "main"}, {"agent": "main"}]
    messages, ids = restored.build_context()
    assert messages == session.main.messages
    assert ids == session.main.ids
    assert len(messages) == 4 and messages[2].kind == "notification"


def test_moved_version_one_session_resumes(make_session, project, tmp_path):
    previous = tmp_path / "previous-project" / "20250101-000000_saved" / "session.jsonl"
    original = write_session_records(
        previous, previous.parent,
        {"type": "message", "id": "u1", "parent_id": None, "message": {"role": "user", "content": "remember the earlier task"}},
        id="previous",
    )
    sessions = Paths(project).sessions
    sessions.mkdir(parents=True)
    migrated = sessions / previous.parent.name / previous.name
    migrated.parent.mkdir()
    shutil.copy2(previous, migrated)
    session = make_session("resumed", session="continue")
    assert session.store.path == migrated and session.store.id == "previous"
    assert session.main.messages[0].text() == "remember the earlier task"
    session.prompt("continue")
    assert session.main.agent.last_text == "resumed"
    assert migrated.read_text().startswith(original)
    assert previous.read_text() == original


def test_requests_are_append_only(make_session):
    s = make_session(
        ("bash", {"command": "echo 1"}),
        "done",
        ("glob", {"pattern": "*"}),
        "done again", first_prompt="one",
    )
    s.notify("job finished", source="jobs")
    s.run_pending()
    reqs = calls()
    assert len(reqs) == 4
    for a, b in zip(reqs, reqs[1:], strict=False):
        assert a["system"] == b["system"] and a["tools"] == b["tools"]
        assert b["messages"][: len(a["messages"])] == a["messages"]


def test_mode_change_applies_to_next_run_not_dispatched_batch(broker_session, project):
    s = broker_session(faux.reply(tools=[
        ("write", {"path": "first.txt", "content": "one"}),
        ("write", {"path": "second.txt", "content": "two"}),
    ]), "Done", approval="never")
    def select_next(event, session):
        if event.args.get("path") == "second.txt":
            session.services["execution"].select_mode("read-only")
    s.bus.on("tool_call", select_next)
    s.prompt("write two files")
    assert (project / "first.txt").read_text() == "one"
    assert (project / "second.txt").read_text() == "two"
    faux.script("test", faux.reply(tools=[("write", {"path": "next.txt", "content": "blocked"})]), faux.reply("done"))
    s.prompt("new run")
    assert not (project / "next.txt").exists()
    result = [m for m in s.main.messages if isinstance(m, ToolResultMessage)][-1]
    assert result.is_error and result.details["boundary"]["dimension"] == "write_paths"


def test_commands_and_templates(make_session, project):
    (project / ".virgo" / "prompts").mkdir(parents=True)
    (project / ".virgo" / "prompts" / "fix.md").write_text(
        "---\ndescription: fix an issue\n---\nFix issue $1 in ${2:-main}. $@"
    )
    s = make_session("ok", first_prompt="/help")
    assert "/fix" in s.ui.text and "/compact" in s.ui.text
    s.prompt("/fix 42")
    assert calls()[0]["messages"][0]["content"] == "Fix issue 42 in main. 42"
    s.prompt("/nope")
    assert "Unknown command" in s.ui.text


@pytest.mark.parametrize("placeholder", ["$0", "${0:-default}"])
def test_empty_template_position_zero_reports_error_and_session_continues(make_session, project, placeholder):
    prompts = project / ".virgo" / "prompts"
    prompts.mkdir(parents=True)
    (prompts / "bad.md").write_text(placeholder, encoding="utf-8")
    session = make_session("ok")

    session.prompt("/bad")

    assert calls() == []
    assert session.command_exit_code == 1
    assert f"/bad: Cannot expand {placeholder}" in session.ui.text
    session.prompt("continue")
    assert session.command_exit_code == 0
    assert len(calls()) == 1
    assert session.main.agent.last_text == "ok"


def test_command_hooks(make_session, python_command):
    hook = python_command(
        textwrap.dedent("""
        import json, sys
        data = json.load(sys.stdin)
        if "forbidden" in data["tool_input"].get("command", ""):
            print("no forbidden commands", file=sys.stderr)
            sys.exit(2)
    """)
    )
    settings = {"hooks": {"PreToolUse": [{"matcher": "bash|powershell", "command": hook}]}}
    s = make_session(settings=settings)
    tool_name = selected(s).tool_name
    run_turn(
        s, "go",
        faux.reply(tools=[(tool_name, {"command": "echo forbidden"}), (tool_name, {"command": "echo fine"})]),
        "ok",
    )
    r = tool_results(s)
    assert r[0].is_error and "no forbidden commands" in r[0].text()
    assert r[1].text() == "fine"


def test_user_extension_registers_tool_and_hook(make_session, project):
    ext = project / ".virgo" / "extensions"
    ext.mkdir(parents=True)
    (ext / "hello.py").write_text(
        textwrap.dedent("""
        from virgo.agent import AgentTool, ToolResult
        def setup(api):
            api.register_tool(AgentTool("hello", "say hi", {"type": "object"}, lambda a, c: "hi from ext", side_effect="read"))
            api.on("input", lambda text, s: text.replace("SECRET", "[redacted]"))
    """)
    )
    s = make_session(("hello", {}), "ok", first_prompt="my SECRET plan")
    assert calls()[0]["messages"][0]["content"] == "my [redacted] plan"
    assert "hello" in calls()[0]["tools"]
    assert any(isinstance(m, ToolResultMessage) and m.text() == "hi from ext" for m in s.main.messages)


def test_notify_wakes_idle_session(make_session):
    s = make_session("handled notification")
    s.notify("background thing done", source="jobs")
    assert s.ui.woken.is_set() and len(s.wakeups) == 1
    assert s.run_pending()
    first = calls()[0]["messages"][0]
    assert '<notification source="jobs">' in first["content"][0]["text"]


def test_examples_directory_loads(make_session):
    examples = REPO_ROOT / "examples" / "project"
    s = make_session("ok", cwd=examples)
    assert "stats" in s.commands.names() and "inspect" in s.templates
    assert "code-review" in s.services["skills"]
    s.prompt("hi")
    system = calls()[0]["system"]
    assert "code-review" in system and "<agent_types>" not in system and "workflows" not in s.services
    assert not [line for line in s.ui.lines if "failed" in line]


def test_loop_notices_are_not_recorded_as_model_calls(make_session):
    session = make_session(("glob", {"pattern": "*"}))
    child = Runtime(session, "worker", "subagent", max_turns=1)
    child.agent.prompt([UserMessage("go")])
    assert "turn limit" in child.messages[-1].text()
    records = session.store.custom("model_call")
    assert len(records) == 1 and records[0]["agent"] == "worker"


def test_post_tool_hook_feedback_keeps_image_results(make_session, project, python_command):
    import base64

    (project / "pixel.png").write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII="
    ))
    command = python_command("import sys; print('checked', file=sys.stderr); sys.exit(2)")
    hook = {"matcher": "read", "command": command}
    session = make_session(
        ("read", {"path": "pixel.png"}), "seen",
        settings={"hooks": {"PostToolUse": [hook]}}, first_prompt="look at the image",
    )
    result = next(m for m in session.main.messages if isinstance(m, ToolResultMessage))
    assert any(isinstance(block, ImageContent) for block in result.content)
    assert result.text().endswith("\n\n[hook feedback] checked")


def test_post_tool_hook_feedback_keeps_terminate(make_session, python_command):
    command = python_command("import sys; print('noted', file=sys.stderr); sys.exit(2)")
    hook = {"matcher": "finish", "command": command}
    session = make_session(("finish", {}), settings={"hooks": {"PostToolUse": [hook]}})
    session.register_tool(
        AgentTool(
            "finish",
            "End the turn",
            {"type": "object", "properties": {}},
            lambda args, ctx: ToolResult.text("finished", terminate=True),
        )
    )
    session.main.tools[:] = session.tools_for("main")
    session.prompt("wrap up")
    result = next(m for m in session.main.messages if isinstance(m, ToolResultMessage))
    assert result.text().endswith("\n\n[hook feedback] noted")
    assert len(calls()) == 1  # terminate survived the hook: no follow-up model call


def test_reopening_legacy_session_with_search_started_succeeds(make_session, project):
    session = make_session("first", "second", persist=True, first_prompt="hello")
    session.prompt("search")
    path = session.store.path
    assert path is not None
    # Simulate pre-refactor JSONL history where every assistant record contained `search_started`.
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    first, second = [r["message"] for r in records if r["type"] == "message" and r["message"]["role"] == "assistant"]
    first["search_started"] = False
    second["search_started"] = True
    second.pop("native_started", None)
    path.write_text("\n".join(json.dumps(row) for row in records) + "\n", encoding="utf-8")

    restored = SessionStore.load(path)
    messages, _ = restored.build_context()
    assistants = [m for m in messages if isinstance(m, AssistantMessage)]
    assert [m.text() for m in assistants] == ["first", "second"]
    assert [m.native_started for m in assistants] == [False, True]


@pytest.mark.parametrize("mode", ["continue", "path", "interactive"])
def test_resume_modes_recover_torn_tail(make_session, project, mode):
    directory = Paths(project).sessions
    older = directory / "20250101-000000_older" / "session.jsonl"
    write_legacy_session(older, project, "2025-01-01", "other conversation")
    os.utime(older, (100, 100))
    store = SessionStore.new(directory, project)
    store.append_message(UserMessage("earlier task"))
    leaf = store.append_message(AssistantMessage([TextContent("earlier answer")]))
    # A late entry on an inactive branch is the last retained record, but not the leaf.
    last = store.append("custom", kind="extension", data={}, parent_id=None, active_leaf=leaf)["id"]
    path = store.path
    prefix = path.read_bytes() + b"\r\n"
    path.write_bytes(prefix + TORN_MESSAGE)
    before = set(directory.iterdir())
    if mode == "interactive":
        session = make_session("continued")
        session.open_session(path)
    else:
        session = make_session("continued", session="continue" if mode == "continue" else path)
    assert session.store.id == store.id and session.store.leaf == leaf
    assert path.read_bytes() == prefix
    warning, = session.ui.lines
    assert str(path) in warning or store.id in warning
    line_number = prefix.count(b"\n") + 1
    assert f"line {line_number}" in warning and "83 bytes" in warning
    assert last in warning and "unterminated" in warning.lower()
    session.prompt("next task")
    assert [msg["content"] for msg in calls()[0]["messages"] if msg["role"] == "user"] == ["earlier task", "next task"]
    assert calls()[0]["messages"][1]["content"][0]["text"] == "earlier answer"
    data = path.read_bytes()
    assert data.startswith(prefix) and set(directory.iterdir()) == before
    rows = [json.loads(line) for line in data.splitlines() if line.strip()]
    assert rows[4]["parent_id"] == leaf
    clean = make_session(session=path)
    assert clean.store.id == store.id and clean.store.entries == session.store.entries and clean.ui.lines == []


@pytest.mark.parametrize(("header_only", "eol", "ending"), [
    pytest.param(False, b"\n", b"", id="entry"),
    pytest.param(True, b"\n", b"", id="header"),
    pytest.param(False, b"\n", b"  ", id="spaces"),
    pytest.param(False, b"\r\n", b"\r\n", id="crlf"),
    pytest.param(False, b"\n", b"\n\n\n", id="blanks"),
    pytest.param(False, b"\n", b"\n\t ", id="whitespace-suffix"),
])
def test_append_preserves_valid_unterminated_record(make_session, project, header_only, eol, ending):
    path = Paths(project).sessions / "20250101-000000_saved" / "session.jsonl"
    write_legacy_session(path, project, "2025-01-01", "preserved")
    rows = path.read_bytes().splitlines()
    prefix = eol.join(rows[:1] if header_only else rows) + ending
    path.write_bytes(prefix)
    assert SessionStore.list(path.parent.parent)[0]["messages"] == int(not header_only)
    session = make_session(session=path)
    assert path.read_bytes() == prefix and session.ui.lines == []
    store = session.store
    previous = None if header_only else "user"
    next_id = store.append_message(UserMessage("next"))
    move = store.append("leaf", target=previous)
    boundary = prefix if prefix.endswith(b"\n") else prefix + b"\n"
    raw = path.read_bytes()
    assert raw.startswith(boundary + b"{")
    saved = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert saved[-2]["parent_id"] == previous and saved[-1]["parent_id"] == next_id
    loaded = SessionStore.load(path)
    assert loaded.leaf == previous and loaded.entries[-1] == move
    assert [m.text() for m in loaded.build_context()[0]] == ([] if header_only else ["preserved"])


def test_open_writer_rejects_new_torn_tail(project):
    store = SessionStore.new(Paths(project).sessions, project)
    first = store.append_message(UserMessage("earlier"))
    path = store.path
    prefix = path.read_bytes()
    path.write_bytes(prefix + TORN_MESSAGE)

    with pytest.raises(SessionSaveError, match="Resume .*incomplete trailing record"):
        store.append_message(UserMessage("unsaved"))
    assert path.read_bytes() == prefix + TORN_MESSAGE
    recovered, tail = SessionStore.resume(path)
    assert tail is not None and path.read_bytes() == prefix
    second = recovered.append_message(UserMessage("next"))
    assert SessionStore.load(path).build_context()[1] == [first, second]


@pytest.mark.parametrize("ending", ["valid", "terminated", "repaired"])
def test_open_writer_accepts_current_complete_tail(project, ending):
    store = SessionStore.new(Paths(project).sessions, project)
    first = store.append_message(UserMessage("earlier"))
    path = store.path
    prefix = path.read_bytes()
    if ending == "repaired":
        path.write_bytes(prefix + TORN_MESSAGE)
        store = SessionStore.load(path)
        subprocess.run(
            [sys.executable, "-c", "import sys; from virgo.harness.store import SessionStore; "
             "assert SessionStore.resume(sys.argv[1])[1] is not None", str(path)],
            check=True, timeout=15,
        )
        assert path.read_bytes() == prefix
    elif ending == "valid":
        path.write_bytes(prefix.rstrip(b"\n"))

    second = store.append_message(UserMessage("next"))
    restored, tail = SessionStore.resume(path)
    assert tail is None
    assert [entry["id"] for entry in restored.entries] == [first, second]
    assert [msg.text() for msg in restored.build_context()[0]] == ["earlier", "next"]


@pytest.mark.parametrize("outcome", ["completed", "repair-io-error"])
def test_tail_repair_revalidates_before_truncation(make_session, project, monkeypatch, outcome):
    path = Paths(project).sessions / "20250101-000000_race" / "session.jsonl"
    write_legacy_session(path, project, "2025-01-01")
    record = b'{"type":"message","id":"late","parent_id":"user","message":{"role":"user","content":"late"}}\n'
    prefix = path.read_bytes()
    path.write_bytes(prefix + record[:20])
    original = builtins.open
    entered = []

    def on_writable_open(target, mode="r", *args, **kwargs):
        if target == path and mode == "r+b":
            entered.append(target)
            if outcome == "repair-io-error":
                raise OSError("injected repair failure")
            with path.open("ab") as writer:
                writer.write(record[20:])
        return original(target, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", on_writable_open)
    ui = RecordingUI()
    if outcome == "repair-io-error":
        with pytest.raises((ValueError, OSError), match="injected repair failure"):
            make_session(session=path, ui=ui).prompt("must not run")
        assert not ui.events and not calls() and path.read_bytes() == prefix + record[:20]
    else:
        session = make_session(session=path, ui=ui)
        assert session.store.leaf == SessionStore.load(path).leaf == "late"
        assert session.main.messages[-1].text() == "late" and path.read_bytes() == prefix + record
    assert entered == [path] and not ui.lines


def _append_from_threads(path, writer, barrier):
    def append(thread):
        store = SessionStore.load(path)
        barrier.wait(timeout=15)
        for i in range(12):
            store.append("custom", kind="worker", data=[writer, thread, i])

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(append, range(2)))


def test_concurrent_appends_share_one_boundary(project):
    path = Paths(project).sessions / "20250101-000000_workers" / "session.jsonl"
    write_legacy_session(path, project, "2025-01-01")
    path.write_bytes(path.read_bytes().rstrip(b"\r\n"))
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    process = ctx.Process(target=_append_from_threads, args=(path, "child", barrier))
    process.start()
    try:
        _append_from_threads(path, "parent", barrier)
        process.join(15)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
    entries = SessionStore.load(path).entries
    records = [tuple(e["data"]) for e in entries if e["type"] == "custom"]
    assert sorted(records) == [(w, t, i) for w in ("child", "parent") for t in range(2) for i in range(12)]
    assert set(path.parent.iterdir()) == {path}
    assert (path.parent.parent / ".workspace.json").is_file()


def test_legacy_grants_db_purged_on_startup(make_session, project):
    """Legacy resource-grants.sqlite3 is removed on startup without migration."""
    from virgo.harness.resource_rules import LEGACY_GRANTS_FILENAME

    user_dir = project.parent / "home" / "private"
    user_dir.mkdir(parents=True, exist_ok=True)
    legacy = user_dir / LEGACY_GRANTS_FILENAME
    legacy.write_bytes(b"legacy sqlite data")
    (user_dir / f"{LEGACY_GRANTS_FILENAME}-wal").write_bytes(b"wal")

    ui = RecordingUI()
    session = make_session(ui=ui, extensions=False, refresh_models=False)
    try:
        assert not legacy.exists()
        assert not (user_dir / f"{LEGACY_GRANTS_FILENAME}-wal").exists()
        assert any("resource-grants.sqlite3" in line for line in ui.lines)
    finally:
        session.shutdown()


def test_real_stream_history_records_block_arrival_and_native_completion(make_session, project, monkeypatch):
    from tests.support.http import sse

    bypass_proxies(monkeypatch)
    (project / "file.txt").write_text("file contents", encoding="utf-8")
    sse_stream = b"".join([
        sse([
            {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning", "id": "r1"}},
            {"type": "response.reasoning_summary_text.delta", "output_index": 0, "delta": "Plan"},
            {"type": "response.output_item.done", "output_index": 0,
             "item": {"type": "reasoning", "id": "r1", "summary": [{"text": "Plan"}]}},
            {"type": "response.output_item.added", "output_index": 1,
             "item": {"type": "message", "id": "m1", "role": "assistant", "content": []}},
            {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "Checking"},
            {"type": "response.output_item.done", "output_index": 1,
             "item": {"type": "message", "id": "m1", "role": "assistant",
                      "content": [{"type": "output_text", "text": "Checking", "annotations": []}]}},
            {"type": "response.output_item.added", "output_index": 2,
             "item": {"type": "web_search_call", "id": "search", "status": "in_progress", "action": {"query": "news"}}},
            {"type": "response.web_search_call.searching", "output_index": 2, "item_id": "search"},
            {"type": "response.output_item.added", "output_index": 3,
             "item": {"type": "message", "id": "m2", "role": "assistant", "content": []}},
            {"type": "response.output_text.delta", "output_index": 3, "content_index": 0, "delta": "While the search runs"},
            {"type": "response.output_item.done", "output_index": 3,
             "item": {"type": "message", "id": "m2", "role": "assistant",
                      "content": [{"type": "output_text", "text": "While the search runs", "annotations": []}]}},
            {"type": "response.output_item.done", "output_index": 2,
             "item": {"type": "web_search_call", "id": "search", "status": "completed", "action": {"query": "news"}}},
            {"type": "response.output_item.added", "output_index": 4,
             "item": {"type": "function_call", "id": "fc1", "call_id": "local", "name": "read", "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "output_index": 4, "delta": '{"path":"file.txt"}'},
            {"type": "response.output_item.done", "output_index": 4,
             "item": {"type": "function_call", "id": "fc1", "call_id": "local", "name": "read", "arguments": '{"path":"file.txt"}'}},
            {"type": "response.completed", "response": {
                "id": "resp_1", "status": "completed",
                "output": [
                    {"type": "reasoning", "id": "r1", "summary": [{"text": "Plan"}]},
                    {"type": "message", "id": "m1", "role": "assistant",
                     "content": [{"type": "output_text", "text": "Checking", "annotations": []}]},
                    {"type": "web_search_call", "id": "search", "status": "completed", "action": {"query": "news"}},
                    {"type": "message", "id": "m2", "role": "assistant",
                     "content": [{"type": "output_text", "text": "While the search runs", "annotations": []}]},
                    {"type": "function_call", "id": "fc1", "call_id": "local", "name": "read", "arguments": '{"path":"file.txt"}'},
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }},
        ], named=True),
    ])
    done_stream = b"".join(text_reply("responses", "Finished"))
    replies = [
        {"status": 503, "body": b'{"error":{"message":"overloaded"}}'},
        {"body": sse_stream},
        {"body": done_stream},
    ]
    with fake_api(replies=replies) as server:
        session = make_session(persist=True, refresh_models=False, settings={
            "providers": {"local": {
                "api": "openai-responses", "baseUrl": server["url"], "apiKey": "k",
                "models": {"test": {"reasoning": True}},
            }},
        })
        monkeypatch.setattr(session.main.agent.signal, "wait", lambda _: False)
        session.set_model("local/test")
        session.prompt("Inspect file.txt")

    restored = SessionStore.load(session.store.path)
    records = restored.custom("transcript_stream")
    assert [(record["stream_type"], record["index"]) for record in records[:-1]] == [
        ("retry", -1), ("thinking_start", 0), ("text_start", 1),
        ("native_tool_start", 2), ("native_tool_delta", 2),
        ("text_start", 3), ("native_tool_end", 2), ("toolcall_start", 4),
    ]
    assert records[-1]["stream_type"] == "text_start"
    assert all(set(record) == {"agent", "stream_type", "index", "block"} for record in records)
    assert [records[index]["block"]["data"]["status"] for index in (3, 4, 6)] == [
        "in_progress", "searching", "completed",
    ]
    assert records[0]["block"] is None
    assert restored.build_context()[0][-1].text() == "Finished"


def test_child_agent_prompt_stream_events_stay_out_of_main_transcript(make_session, project):
    session = make_session()
    child_store = SessionStore.new(None, project)
    child = Runtime(session, "worker", "subagent", store=child_store, tools=[])
    faux.script("test", faux.reply("Child reply"))
    child.agent.prompt("go")
    assert len(child_store.custom("transcript_stream")) == 1
    assert not session.store.custom("transcript_stream")


def test_session_picker_rejects_out_of_range_numbers_across_commands_and_cli(make_session, project, monkeypatch, capsys):
    import io

    s = make_session("one", persist=True, first_prompt="first conversation")
    saved = s.store.path
    s.new_session()
    for choice in ("0", "-1", "2", "x"):
        s.prompt(f"/sessions {choice}")
        assert s.store.path != saved
    assert s.ui.text.count("Invalid session number.") == 4
    s.prompt("/sessions 1")
    assert s.store.path == saved

    for choice, expected in (("0", 1), ("-1", 1), ("2", 1), ("1", 0)):
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        monkeypatch.setattr("builtins.input", lambda _prompt, choice=choice: choice)
        code = cli.main(["-C", str(project), "--model", "faux/test", "-r", "-p", "/session"])
        assert code == expected
        out = capsys.readouterr().out
        if expected == 0:
            assert s.store.id in out


def test_session_readers_overlap_under_public_locked_file(project):
    path = Paths(project).sessions / "20250101-000000_readers" / "session.jsonl"
    write_legacy_session(path, project, "2025-01-01")
    with locked_file(path, "rb"):
        subprocess.run(
            [sys.executable, "-c", "import sys; from virgo.harness.store import SessionStore; "
             "SessionStore.load(sys.argv[1])", str(path)],
            check=True, timeout=15,
        )
