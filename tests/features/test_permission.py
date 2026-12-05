"""Explicit authorization checks retain workspace, origin and execution boundaries."""
from __future__ import annotations

import pytest

from virgo.ai.providers import faux
from virgo.execution_policy import APPROVAL_POLICIES, normalize_approval_policy

from tests.support.execution import child_runtime, request_permission
from tests.support.harness import RecordingUI, run_tool, run_turn, tool_results


def test_public_modes_and_legacy_config_aliases():
    assert APPROVAL_POLICIES == ("ask", "never")
    assert [normalize_approval_policy(value) for value in APPROVAL_POLICIES] == ["ask", "never"]
    for retired in ("default", "accept-edits", "yolo", "auto-review", "accept-all", "plan", "unknown"):
        with pytest.raises(ValueError, match="approval policy"):
            normalize_approval_policy(retired)


def test_workspace_writes_execute_without_asking(broker_session, project):
    ui = RecordingUI()
    session = broker_session(
        faux.reply(tools=[("write", {"path": "a.txt", "content": "1"}), ("write", {"path": "b.txt", "content": "2"})]),
        "done", ui=ui, first_prompt="create the files",
    )
    assert (project / "a.txt").read_text() == "1"
    assert (project / "b.txt").read_text() == "2"
    assert not ui.questions and all(not result.is_error for result in tool_results(session))
    assert not session.store.custom("permission_decision")
    assert not session.store.custom("model_call") or all(row["purpose"] != "permission" for row in session.store.custom("model_call"))


def test_session_approval_persists_across_edits_until_revoked_and_isolates_siblings(broker_session, tmp_path):
    ui = RecordingUI(answers=["y", "n", "a"])
    session = broker_session(ui=ui)
    outside = tmp_path / "outside.txt"
    sibling = tmp_path / "sibling.txt"
    args = {"path": str(outside), "content": "one"}
    changed = {"path": str(outside), "content": "two"}
    sibling_args = {"path": str(sibling), "content": "blocked"}
    operations = [
        ("write", args),          # Prompts #1 -> 'y' (session grant for outside.txt)
        ("write", changed),       # Reuses session grant without prompting!
        ("write", sibling_args),  # Unapproved sibling prompts #2 -> 'n' (denied)
    ]
    faux.script("test", *(faux.reply(tools=[op]) for op in operations), faux.reply("done"))
    session.prompt("Exercise session-scoped path prefix permissions")
    results = tool_results(session)
    assert [result.is_error for result in results] == [False, False, True]
    assert len(ui.questions) == 2
    assert outside.read_text() == "two"
    assert not sibling.exists()

    # Revoking clears session grants; next write prompts #3 -> 'a' (persistent grant).
    session.services["execution"].revoke()
    faux.script("test", faux.reply(tools=[("write", {"path": str(outside), "content": "three"})]), faux.reply("done"))
    session.prompt("Write after revoke")
    assert not tool_results(session)[-1].is_error
    assert len(ui.questions) == 3
    assert outside.read_text() == "three"
    assert set(session.services["execution"].mode_for(session.main).write_paths) == {
        str(session.cwd), str(session.paths.session_cache(session.store.id).resolve()),
    }


def test_search_review_matches_actual_ignored_and_filtered_files(broker_session, tmp_path):
    session = broker_session()
    hidden = session.cwd / ".venv"
    hidden.mkdir()
    (tmp_path / "outside").write_text("value OUTSIDE_SECRET")
    (hidden / "python").symlink_to(tmp_path / "outside")
    (session.cwd / "secret.txt").symlink_to(tmp_path / "outside")
    outside_directory = tmp_path / "outside-directory"
    outside_directory.mkdir()
    (outside_directory / "hidden.py").write_text("value OUTSIDE_SECRET")
    (session.cwd / "linked-directory").symlink_to(outside_directory, target_is_directory=True)
    faux.script("test", faux.reply(tools=[
        ("grep", {"pattern": "value", "glob": "*.py"}),
        ("glob", {"pattern": "**/*.py"}),
        ("grep", {"pattern": "value"}),
    ]), faux.reply("done"))
    session.prompt("Search without following outside aliases")
    results = tool_results(session)
    assert not results[0].is_error and not results[1].is_error
    assert "linked-directory" not in results[1].text()
    assert not results[2].is_error and results[2].text() == "(no matches)"
    assert "OUTSIDE_SECRET" not in repr(results)
    assert not session.ui.questions


def test_search_review_selects_the_same_files_as_the_glob_tools(broker_session, tmp_path):
    session = broker_session()
    (session.cwd / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "outside").write_text("value OUTSIDE_SECRET")
    (session.cwd / "src" / "link.py").symlink_to(tmp_path / "outside")
    (session.cwd / "src" / "pkg" / "inside.py").write_text("value = 1")
    faux.script("test", faux.reply(tools=[
        ("glob", {"pattern": "src/**/*.py"}),
        ("grep", {"pattern": "value", "glob": "src/**/*.py"}),
        ("glob", {"pattern": "src/pkg/*.py"}),
        ("grep", {"pattern": "value", "glob": "src/*/*.py"}),
    ]), faux.reply("done"))
    session.prompt("Keep glob selection and content reads distinct")
    results = tool_results(session)
    assert not results[0].is_error
    assert results[0].text().splitlines() == ["src/pkg/inside.py"]
    assert not results[1].is_error and "link.py" not in results[1].text()
    assert "src/pkg/inside.py:1:value = 1" in results[1].text().splitlines()
    assert not results[2].is_error
    assert results[2].text().splitlines() == ["src/pkg/inside.py"]
    assert not results[3].is_error and "value = 1" in results[3].text()
    assert "OUTSIDE_SECRET" not in repr(results)


def test_children_inherit_permission_ceilings_e2e(broker_session, project):
    session = broker_session()
    session.services["execution"].select_mode("read-only")
    with (
        child_runtime(session, "child", parent=session.main) as child,
        child_runtime(session, "grandchild", parent=child) as grandchild,
    ):
        for runtime in (child, grandchild):
            assert runtime.execution_context is session.main.execution_context
            faux.script("test", faux.reply(tools=[("write", {"path": "a.txt", "content": "x"})]), faux.reply("done"))
            runtime.agent.prompt("try writing")
            results = [m for m in runtime.messages if getattr(m, "role", None) == "toolResult"]
            assert len(results) == 1 and results[0].is_error
            assert not (project / "a.txt").exists()


def test_unattended_review_fallback_denied_e2e(broker_session, tmp_path):
    class Headless(RecordingUI):
        def confirm(self, question, agent="main"):
            return None

    session = broker_session(ui=Headless())
    args = {"path": str(tmp_path / "x"), "content": ""}
    result = request_permission(session, "write", args)
    assert result.is_error and "not granted" in result.content[0].text
    blocked = run_tool(session, "Write outside", "write", args)
    assert blocked.is_error and "not granted" in blocked.text()
    assert not (tmp_path / "x").exists()


def test_review_approval_rechecks_changed_mode_e2e(broker_session, tmp_path):
    class ModeSwitchUI(RecordingUI):
        def confirm(self, question, agent="main"):
            session.services["execution"].select_mode("read-only")
            return "y"

    session = broker_session(ui=ModeSwitchUI())
    args = {"path": str(tmp_path / "outside"), "content": "x"}
    result = request_permission(session, "write", args)
    assert result.is_error and "expired" in result.content[0].text
    assert session.main.execution_context.resources.write_paths == (
        str(session.paths.session_cache(session.store.id).resolve()),
    )
    # Expired approval must not leave a grant behind; with approval='never' the write is blocked.
    session.approval_policy = "never"
    blocked = run_tool(session, "Write outside", "write", args)
    assert blocked.is_error
    assert not (tmp_path / "outside").exists()


def test_execution_rechecks_mode_arguments_and_symlink_boundary_e2e(broker_session, tmp_path):
    session = broker_session()
    manager = session.services["execution"]
    phase = {"action": None}

    def mutate_after_preflight(ev, _session):
        if ev.tool_name != "write":
            return None
        if phase["action"] == "mode":
            manager.select_mode("read-only")
            session.main.refresh_permission_snapshot()
        elif phase["action"] == "symlink":
            (session.cwd / "new").symlink_to(tmp_path, target_is_directory=True)
        elif phase["action"] == "rewrite":
            ev.args["path"] = str(tmp_path / "external")
        return None

    # priority=0 runs after permission preflight boundary(100) and before before_execute.
    session.bus.on("tool_call", mutate_after_preflight, priority=0)

    phase["action"] = "mode"
    mode_blocked = run_tool(session, "write", "write", {"path": "new/file", "content": "x"})
    assert mode_blocked.is_error and mode_blocked.details["execution"]["started"] is False
    assert not (session.cwd / "new" / "file").exists()

    manager.select_mode("workspace-edit")
    session.main.refresh_permission_snapshot()
    phase["action"] = "symlink"
    symlink_blocked = run_tool(session, "write", "write", {"path": "new/file", "content": "x"})
    assert symlink_blocked.is_error and symlink_blocked.details["execution"]["started"] is False
    assert not (tmp_path / "file").exists()
    (session.cwd / "new").unlink()

    phase["action"] = "rewrite"
    rewrite_blocked = run_tool(session, "write", "write", {"path": "new/file", "content": "x"})
    assert rewrite_blocked.is_error and rewrite_blocked.details["execution"]["started"] is False
    assert not (tmp_path / "external").exists()


def test_external_tools_approval_lifecycle_e2e(broker_session, make_session):
    from virgo.agent.types import AgentTool, ToolResult

    def register(session, name, *, read_only, executed):
        tool = AgentTool(
            name, "External extension operation",
            {"type": "object", "properties": {"path": {"type": "string"}}, "additionalProperties": False},
            lambda args, _ctx: (executed.append(args), ToolResult.text("done"))[1],
            side_effect="read" if read_only else "write",
        )
        session.register_tool(tool, roles=("main",), owner="test")

    ran = []
    ro_session = broker_session(ui=RecordingUI())
    register(ro_session, "external_read", read_only=True, executed=ran)
    assert not run_tool(ro_session, "read ext", "external_read", {}).is_error
    assert ran == [{}] and not ro_session.ui.questions

    ran = []
    ui = RecordingUI(answers=["y"])
    rw_session = broker_session(ui=ui)
    register(rw_session, "external_write", read_only=False, executed=ran)
    run_turn(rw_session, "write ext twice",
             ("external_write", {"path": "result.txt"}),
             ("external_write", {"path": "result.txt"}), "done")
    results = tool_results(rw_session)
    assert len(results) == 2 and all(not r.is_error for r in results)
    assert len(ran) == 2 and len(ui.questions) == 1 and "External tool" in ui.questions[0]

    ran = []
    denied_session = broker_session(ui=RecordingUI(answers=["n"]))
    register(denied_session, "external_write_denied", read_only=False, executed=ran)
    blocked = run_tool(denied_session, "denied ext", "external_write_denied", {})
    assert blocked.is_error and "not approved" in blocked.text() and not ran

    ran = []
    host_session = make_session(ui=RecordingUI(), settings={"execution": {"mode": "no-limit"}})
    register(host_session, "external_write_host", read_only=False, executed=ran)
    assert not run_tool(host_session, "host ext", "external_write_host", {}).is_error
    assert ran == [{}] and not host_session.ui.questions
