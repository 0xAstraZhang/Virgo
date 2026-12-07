"""Cross-cutting built-in tool contracts: strict schemas, line budgets, batch ordering, and locks."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict
from pathlib import Path

from virgo import paths as paths_mod
from virgo.agent import AgentTool, ToolContext, ToolResult
from virgo.ai.providers import faux
from virgo.tools.output import MAX_LINES

from tests.support.harness import run_turn, tool_reply, tool_results


def test_default_main_tool_schema_budget(make_session):
    session = make_session(settings={"execution": {}})  # Use the product default mode.
    shell = session.services["shell"].current.tool_name
    assert shell in {"bash", "powershell"}
    tools = session.tools_for("main")
    assert len(tools) == 13
    assert {t.name for t in tools} == {
        "read", "write", "edit", "glob", "grep",
        shell,
        "ask_user", "job_output", "job_kill", "job_list", "agent", "web_search", "web_fetch",
    }
    assert len(json.dumps([asdict(t.spec()) for t in tools], ensure_ascii=False).encode()) < 12_500


def test_all_builtin_tools_reject_unknown_arguments(make_session):
    session = make_session()
    tools = {t.name: t for t in session.tools_for("main")}
    expected = {
        "read", "write", "edit", "glob", "grep",
        "ask_user", "job_output", "job_kill", "job_list", "agent",
        "web_search", "web_fetch",
    }
    shell_names = {n for n in ("bash", "powershell") if n in tools}
    assert shell_names
    for name in expected | shell_names:
        assert name in tools, f"missing expected built-in tool {name}"
        assert tools[name].parameters.get("additionalProperties") is False, (
            f"built-in tool {name!r} must set additionalProperties=False"
        )


def test_after_tool_enforces_line_budget_for_short_lines(make_session):
    session = make_session()
    many_short_lines = "a\n" * (MAX_LINES + 500)
    assert len(many_short_lines.encode("utf-8")) < 50 * 1024

    session.register_tool(
        AgentTool(
            "many_lines",
            "Emit many short lines.",
            {"type": "object", "properties": {}, "additionalProperties": False},
            lambda _args, _ctx: ToolResult.text(many_short_lines),
            side_effect="read",
            execution_scope="broker",
        ),
        owner="test",
    )
    session.main.refresh_tools()
    run_turn(session, "emit lines", tool_reply("many_lines", {}), "done")
    res = tool_results(session)[-1]
    assert not res.is_error
    assert len(res.text().splitlines()) <= MAX_LINES
    assert "Output truncated" in res.text()


def test_file_batch_orders_directory_search_after_write_in_subtree(make_session, monkeypatch):
    session = make_session()
    (session.cwd / "sub").mkdir()
    release = threading.Event()
    write_started = threading.Event()
    write = session.tool("write")
    orig_write = write.execute

    def slow_write(args, ctx):
        write_started.set()
        assert release.wait(5)
        return orig_write(args, ctx)

    monkeypatch.setattr(write, "execute", slow_write)
    faux.script(
        "test",
        faux.reply(tools=[
            ("write", {"path": "sub/fresh.py", "content": "UNIQUE_BATCH_TOKEN = 1\n"}),
            ("grep", {"path": "sub", "pattern": "UNIQUE_BATCH_TOKEN"}),
            ("glob", {"path": ".", "pattern": "sub/*.py"}),
        ]),
        faux.reply("done"),
    )
    worker = threading.Thread(target=session.prompt, args=("write then search",))
    worker.start()
    try:
        assert write_started.wait(4)
        release.set()
    finally:
        release.set()
        worker.join(6)
    results = tool_results(session)
    assert len(results) == 3
    assert all(not r.is_error for r in results), [r.text() for r in results]
    assert "UNIQUE_BATCH_TOKEN" in results[1].text()
    assert "fresh.py" in results[2].text()


def test_file_lock_releases_entries_after_use_and_serializes_same_path(tmp_path):
    target = tmp_path / "locked.txt"
    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def holder():
        with paths_mod.file_lock(target):
            order.append("first_in")
            entered.set()
            assert release.wait(5)
            order.append("first_out")

    t = threading.Thread(target=holder)
    t.start()
    assert entered.wait(5)

    def waiter():
        with paths_mod.file_lock(target):
            order.append("second")

    t2 = threading.Thread(target=waiter)
    t2.start()
    release.set()
    t.join(5)
    t2.join(5)
    assert order == ["first_in", "first_out", "second"]
    assert str(target) not in paths_mod._locks


def test_tool_context_has_no_dead_on_update_field():
    assert not hasattr(ToolContext("c1", paths_mod.Path("."), threading.Event()), "on_update")


def test_walk_files_supports_need_stat_false_dir_pruner_and_cancellation(tmp_path):
    from virgo.execution_policy import WORKSPACE_EDIT_MODE
    from virgo.file_access import walk_files

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("a")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "b.py").write_text("b")
    policy = WORKSPACE_EDIT_MODE.resolve(tmp_path).policy

    # need_stat=False omits stat calls, and dir_pruner skips unrelated directories.
    pruned = list(walk_files(
        tmp_path, policy, {".git"}, need_stat=False,
        dir_filter=lambda rel: rel == "src" or rel.startswith("src/"),
    ))
    assert [(p.relative_to(tmp_path).as_posix(), info) for p, info in pruned] == [("src/a.py", None)]

    # Pre-set cancellation stops immediately.
    sig = threading.Event()
    sig.set()
    assert list(walk_files(tmp_path, policy, {".git"}, signal=sig)) == []


def test_core_tools_have_core_owner_and_shell_diagnostics_module_exists(make_session):
    from virgo.tools import shell_diagnostics

    assert callable(shell_diagnostics.sandbox_failure_details)
    assert callable(shell_diagnostics.sandbox_failure_hint)

    session = make_session()
    owners = {
        tool.name: owner
        for (owner, _ns), entries in session._tools._groups.items()
        for tool, _roles in entries
    }
    for name in ("read", "write", "edit", "glob", "grep"):
        assert owners[name] == "core"
    assert {"compact_context", "todo_write"}.isdisjoint(owners)


def test_foreground_short_command_avoids_disk_spool_and_registry_rewrite(make_session, python_command):
    from tests.support.shell import selected

    session = make_session(persist=True)
    outputs = session.output_store_for(session.store)
    registry = outputs.directory / "registry.json"
    assert not registry.exists()

    shell = selected(session)
    run_turn(session, "short", tool_reply(shell.tool_name, {"command": python_command("print('ok')", shell=shell)}), "done")
    res = tool_results(session)[-1]
    assert not res.is_error and "ok" in res.text()
    assert res.details["output_path"] is None
    assert not registry.exists()
    assert not list(outputs.directory.glob("*.log"))

    # Oversized (> MAX_LINES) foreground command still spills to disk and stays readable.
    big_cmd = python_command("print('\\n'.join(['x'] * 2100))", shell=shell)
    run_turn(session, "big", tool_reply(shell.tool_name, {"command": big_cmd}), "done")
    big = tool_results(session)[-1]
    assert not big.is_error and big.details["truncated"] and big.details["output_path"]
    assert registry.exists()
    assert Path(big.details["output_path"]).is_file()


def test_invalid_edit_arguments_reject_before_writing(make_session, project):
    from tests.support.harness import run_tool

    target = project / "config"
    original = b"alpha=1\nbeta=1\n"
    target.write_bytes(original)
    session = make_session()
    for bad in (
        {"path": "config", "old_string": "", "new_string": "change"},
        {"path": "config", "edits": [{"start": "1:01", "content": "change"}]},
    ):
        result = run_tool(session, "edit", "edit", bad)
        assert result.is_error and target.read_bytes() == original


def test_read_distinguishes_empty_and_out_of_range(make_session, project):
    from tests.support.harness import run_tool

    session = make_session()
    (project / "empty").touch()
    assert "empty file" in run_tool(session, "read", "read", {"path": "empty"}).text()
    result = run_tool(session, "read", "read", {"path": "empty", "offset": 100})
    assert result.is_error and "100" in result.text() and "0 lines" in result.text()


def test_declined_sequential_shell_leaves_independent_batch_calls_runnable(broker_session, monkeypatch):
    from tests.support.harness import RecordingUI
    from tests.support.shell import selected

    session = broker_session(ui=RecordingUI(["n"]))
    shell = session.tool(selected(session).tool_name)
    assert shell.sequential
    started = []
    monkeypatch.setattr(shell, "execute", lambda *_: started.append(True) or "ran")
    run_turn(session, "write and read the note", faux.reply(tools=[
        (shell.name, {"command": "echo marker", "unsandboxed": True}),
        ("write", {"path": "note", "content": "done"}),
        ("read", {"path": "note"}),
    ]), "done")
    command, create, read = tool_results(session)
    assert command.is_error and command.details["boundary"]["reason"] == "user_declined"
    assert len(session.ui.questions) == 1 and not started
    assert not create.is_error and not read.is_error and "done" in read.text()


def test_explicit_saved_byte_units_and_preview_budget(make_session, project):
    from virgo.ai.types import TextContent
    from virgo.tools.output import MAX_BYTES, budget_result_text, save_output_bytes

    from tests.support.harness import run_tool

    session = make_session()
    access = session.main.execution_context
    record = save_output_bytes(b"\xff" * 12, project, "test", execution_context=access)
    page = run_tool(session, "lines", "read", {"path": str(record), "limit": 1})
    assert not page.is_error and page.text() == "1|" + "\ufffd" * 12 + "\n[End of file (1 lines).]"

    result = ToolResult([TextContent("tag"), TextContent("x" * (2 * MAX_BYTES)), TextContent("end")])
    budget_result_text(result, project, "long", access)
    assert result.as_text().count("x") > MAX_BYTES - 1024
    assert len(result.as_text().encode()) <= MAX_BYTES


def test_reject_conflicting_or_empty_tool_arguments(make_session):
    from tests.support.harness import run_tool

    session = make_session()
    for name, args in (
        ("grep", {"pattern": ""}), ("grep", {"pattern": "x", "mode": "count", "context": 1}),
        ("glob", {"pattern": "{" + ",".join(map(str, range(65))) + "}"}),
    ):
        assert run_tool(session, "check arguments", name, args).is_error


def test_host_revalidates_arguments_changed_by_a_hook(make_session, project):
    from tests.support.harness import run_tool

    session = make_session()
    def mutate(event, _session):
        event.args["unexpected"] = True
    session.bus.on("tool_call", mutate)
    result = run_tool(session, "write", "write", {"path": "example", "content": "test"})
    assert result.is_error and "unexpected" in result.text()
    assert not (project / "example").exists()


def test_large_tail_and_image_metadata_are_visible(make_session, project):
    import struct

    from tests.support.harness import run_tool

    session = make_session()
    with (project / "log").open("wb") as stream:
        stream.write(b"a" * (11 * 1024 * 1024) + b"\nfinal\xff\n")
    result = run_tool(session, "tail", "read", {"path": "log", "tail": True, "limit": 1})
    assert result.text().startswith("final�\n") and "Line numbers unavailable" in result.text()
    png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 201, 102)
    (project / "fixture.png").write_bytes(png)
    image = run_tool(session, "read", "read", {"path": "fixture.png"})
    assert "image/png" in image.text() and "24 bytes" in image.text()


def test_child_contract_is_local_to_its_own_conversation(make_session):
    from tests.support.execution import child_runtime

    session = make_session(settings={"execution": {"mode": "no-limit"}})
    with child_runtime(session, "child", parent=session.main) as child:
        tools = {tool.name: tool for tool in child.tools}
        assert {"agent", "job_list", "job_output", "job_kill"}.isdisjoint(tools)
        shell = session.services["shell"].current.tool_name
        assert set(tools[shell].parameters["properties"]) == {"command", "timeout", "workdir", "unsandboxed"}
        schema = next(t.parameters for t in child.request_context([]).tools if t.name == shell)
        assert "unsandboxed" not in schema["properties"] and schema["additionalProperties"] is False


def test_invalid_image_and_malformed_byte_page(project):
    from virgo.tools import READ

    ctx = ToolContext("read", project, threading.Event())
    (project / "broken.png").write_bytes(b"not an image")
    assert READ.execute({"path": "broken.png"}, ctx).is_error
    (project / "text").write_bytes(b"\xff" * 20)
    page = READ.execute({"path": "text", "limit": 1}, ctx)
    assert page.as_text() == "1|" + "\ufffd" * 20 + "\n[End of file (1 lines).]"


def test_large_line_page_displays_known_file_size(project):
    from virgo.tools import READ

    (project / "rows").write_bytes(b"hello\n" * 2000)
    result = READ.execute({"path": "rows", "limit": 2}, ToolContext("page", project, threading.Event()))
    assert "1-2 (12000 bytes total)" in result.as_text() and result.details["total_bytes"] == 12000


def test_new_bounds_and_job_receipt_schema(make_session):
    from virgo.ai.validate import validate

    tools = {tool.name: tool for tool in make_session().tools_for("main")}
    for name, args in (("job_output", {"id": []}), ("grep", {"pattern": "q", "context": 999999}),
                       ("glob", {"pattern": "*", "path": ""})):
        assert validate(args, tools[name].parameters)[1]
    for name in {"bash", "powershell"} & tools.keys():
        assert "maximum" not in tools[name].parameters["properties"]["timeout"]
    assert "maximum" not in tools["job_output"].parameters["properties"]["wait"]
    assert not validate({"id": ["job"], "wait": 0.01}, tools["job_output"].parameters)[1]
