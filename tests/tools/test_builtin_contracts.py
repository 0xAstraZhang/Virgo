"""Cross-cutting built-in tool contracts: strict schemas, line budgets, batch ordering, and locks."""

from __future__ import annotations

import threading

from virgo import paths as paths_mod
from virgo.agent import AgentTool, ToolContext, ToolResult
from virgo.ai.providers import faux
from virgo.tools.output import MAX_LINES

from tests.support.harness import run_turn, tool_reply, tool_results


def test_all_builtin_tools_reject_unknown_arguments(make_session):
    session = make_session()
    tools = {t.name: t for t in session.tools_for("main")}
    expected = {
        "read", "write", "edit", "glob", "grep", "present_file", "read_output",
        "current_time", "compact_context", "session_info", "history_search", "history_read",
        "ask_user", "job_output", "job_kill", "job_input", "job_list", "agent", "agent_send",
        "agent_list", "todo_write", "diagnostic_get", "web_search", "web_fetch",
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
    for name in ("current_time", "compact_context", "session_info", "history_search", "history_read"):
        assert owners.get(name) == "core", f"{name} should be owned by 'core', got {owners.get(name)!r}"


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
    assert res.details["output_id"] is None
    assert not registry.exists()
    assert not list(outputs.directory.glob("*.log"))

    # Oversized (> MAX_LINES) foreground command still spills to disk and stays readable.
    big_cmd = python_command("print('\\n'.join(['x'] * 2100))", shell=shell)
    run_turn(session, "big", tool_reply(shell.tool_name, {"command": big_cmd}), "done")
    big = tool_results(session)[-1]
    assert not big.is_error and big.details["truncated"] and big.details["output_id"]
    assert registry.exists()
    assert outputs.lookup(big.details["output_id"])._path.is_file()


def test_mixed_edit_forms_reject_before_writing(make_session, project):
    from tests.support.harness import run_tool

    target = project / "config"
    original = b"alpha=1\nbeta=1\n"
    target.write_bytes(original)
    session = make_session()
    for old, new in (("old_text", "new_text"), ("oldText", "newText")):
        result = run_tool(session, "edit", "edit", {
            "path": "config", "edits": [{"old_text": "alpha=1", "new_text": "alpha=2"}],
            old: "beta=1", new: "beta=2",
        })
        assert result.is_error and old in result.text() and "edits" in result.text()
        assert target.read_bytes() == original


def test_byte_read_distinguishes_empty_eof_and_out_of_range(make_session, project):
    from tests.support.harness import run_tool

    session = make_session()
    (project / "data").write_bytes(b"abcdef")
    (project / "empty").touch()
    empty = run_tool(session, "read", "read", {"path": "empty", "byte_offset": 0})
    assert not empty.is_error and "empty file" in empty.text()
    assert "0 bytes" in empty.text()
    (project / "unicode").write_bytes("界".encode())
    aligned = run_tool(session, "read", "read", {"path": "unicode", "byte_offset": 1})
    assert not aligned.is_error and "End of file" in aligned.text() and "3 bytes" in aligned.text()
    for offset, failed in ((6, False), (100, True)):
        result = run_tool(session, "read", "read", {"path": "data", "byte_offset": offset})
        assert result.is_error is failed
        assert "6" in result.text() and "empty file" not in result.text()
        assert str(offset) in result.text()
