"""Execution profiles and one-operation exceptions through the existing Agent Loop."""
from __future__ import annotations

import json
import threading

import pytest

from virgo.agent import ToolCallEvent
from virgo.agent.types import AgentEvent, AgentTool, ToolContext
from virgo.ai.providers import faux
from virgo.cli.console import ConsoleBroker, TerminalUI
from virgo.execution import default_execution_mode
from virgo.execution_types import InvalidWorkingDirectory
from virgo.harness.high_risk import detect_high_risk_command
from virgo.harness.resource_rules import ResourceRules
from virgo.harness.ui import UI

from tests.support.execution import child_runtime, profile_session
from tests.support.harness import RecordingUI, run_tool, run_turn, tool_results


def shell_schema(session):
    name = session.services["shell"].current.tool_name
    return next(tool.parameters for tool in session.main.request_context([]).tools if tool.name == name)


@pytest.mark.parametrize("ui_adapter", ["recording", "terminal"])
def test_direct_file_approval_persists_in_session_and_preserves_the_mode(
    broker_session, tmp_path, monkeypatch, ui_adapter,
):
    if ui_adapter == "recording":
        ui = RecordingUI(["y", "n"])
        questions = ui.questions
    else:
        broker = ConsoleBroker()
        ui = TerminalUI(broker)
        questions, answers = [], iter(["y", "n"])
        monkeypatch.setattr(broker, "read_value", lambda q, _: (questions.append(q) or next(answers)))
    target, other = tmp_path / "result.txt", tmp_path / "other.txt"
    session = broker_session(
        ("write", {"path": str(target), "content": "one"}),
        ("write", {"path": str(target), "content": "two"}),
        ("write", {"path": str(other), "content": "blocked"}),
        "done", preset="read-only", ui=ui, first_prompt="Write the requested result",
    )
    assert [result.is_error for result in tool_results(session)] == [False, False, True]
    assert target.read_text() == "two" and not other.exists()
    assert session.main.agent.last_text == "done" and len(questions) == 2
    for question, path in zip(questions, (target, other), strict=True):
        assert f"Write access: {path.resolve()}" in question.removeprefix("? ").splitlines()
        assert str(session.cwd) in question and "Reason:" in question
    assert session.main.permission_snapshot.mode.id == "read-only"
    assert session.services["execution"].mode_for(session.main).write_paths == (
        str(session.paths.session_cache(session.store.id).resolve()),
    )
    assert tool_results(session)[-1].details["boundary"]["dimension"] == "write_paths"


def test_mid_task_mode_selection_defers_to_next_task(broker_session, monkeypatch):
    session = broker_session(("write", {"path": "result.txt", "content": "initial"}), "done", preset="read-only")
    manager = session.services["execution"]

    def confirm(*_):
        manager.select_mode("workspace-edit")
        manager.status(session, "")
        return "y"

    monkeypatch.setattr(session.ui, "confirm", confirm)
    session.prompt("Request extra permission")
    status = json.loads(session.ui.lines[-1].split("\n", 1)[1])
    assert status["current_mode"] == "Read-Only" and status["shell_network"] is False
    assert status["next_mode"] == "Workspace-Edit" and status["web_allowed"] is True
    assert not tool_results(session)[0].is_error
    assert manager.mode_for(session.main).write_paths == (
        str(session.paths.session_cache(session.store.id).resolve()),
    )
    assert manager.selected_mode.write_paths and session.main.permission_snapshot.mode.id == "read-only"
    run_turn(session, "Continue with the selected preset", "done")
    assert session.main.permission_snapshot.mode.id == "workspace-edit"


def test_default_and_builtin_mode_profiles_and_switching(project, broker_session):
    expected = default_execution_mode()
    with profile_session(project, ui=RecordingUI()) as session:
        manager = session.services["execution"]
        assert manager.selected_mode_id == expected
        assert list(manager.modes) == ["read-only", "workspace-edit", "no-limit"]
        assert (manager.name == "host") is (expected == "no-limit")
        assert ("unsandboxed" in shell_schema(session)["properties"]) is (expected != "no-limit")

        manager.select_mode("read-only")
        flags = manager.mode_for(session.main).flags()
        assert str(session.cwd) in flags["read_paths"]
        assert flags["write_paths"] == [str(session.paths.session_cache(session.store.id).resolve())]
        assert flags["network_allowed"] is False and flags["web_allowed"] is True and flags["unrestricted"] is False
        assert str(session.paths.private.resolve()) in flags["read_deny_paths"]

        manager.select_mode("no-limit")
        assert session.main.execution_context.provider == "host"
        manager.select_mode("workspace-edit")
        assert session.main.permission_snapshot.mode == manager.modes["workspace-edit"]

    ro = broker_session(preset="read-only")
    web_fetch = ro.tool("web_fetch")
    ev = ToolCallEvent("web", web_fetch.name, {"url": "https://example.test"}, web_fetch,
                       "main", ro.cwd, origin=ro.main.origin)
    assert ro._before_tool(ev) is None and not ro.ui.questions
    with pytest.raises(ValueError, match="execution_scope"):
        AgentTool("bad", "desc", {"type": "object"}, lambda *_: "ok", execution_scope="network")


def test_mode_change_isolates_inactive_conversations_and_prior_children(broker_session):
    session = broker_session(persist=True, preset="read-only")
    manager, previous = session.services["execution"], session.main
    with child_runtime(session, "queued-child", parent=previous) as child:
        session.new_session()
        manager.select_mode("workspace-edit")
        previous.prepare_run()
        assert str(session.cwd) not in manager.mode_for(previous).write_paths
        assert str(session.cwd) in manager.mode_for(session.main).write_paths
        faux.push("test", faux.reply(tools=[("write", {"path": "child.txt", "content": "bad"})]), faux.reply("done"))
        child.agent.prompt("Inspect the workspace")
        assert str(session.cwd) not in manager.mode_for(child).write_paths
        assert not (session.cwd / "child.txt").exists()


def test_no_limit_sandbox_switch_preserves_the_active_host_and_child(broker_session):
    session = broker_session(preset="no-limit")
    router, main = session.services["execution"], session.main
    assert router.sandbox is None
    main.prepare_run()
    with child_runtime(session, "host-worker", parent=main) as child:
        router.select_mode("read-only")
        assert main.execution_context.provider == "host" and router.selected_mode_id == "read-only"
        child.prepare_run()
        assert child.execution_context.provider == "host"
        main.prepare_run()
        main.refresh_tools()
        assert "unsandboxed" in shell_schema(session)["properties"]
        assert main.permission_snapshot.mode.id == "read-only"
        router.select_mode("no-limit")
        main.prepare_run()
        assert main.execution_context.provider == "host" and "unsandboxed" not in shell_schema(session)["properties"]


@pytest.mark.parametrize("operation", ["select", "save"])
def test_failed_preset_change_preserves_effective_and_saved_state(broker_session, operation):
    session = broker_session()
    provider, active = session.services["execution"], session.main.execution_context
    revision = session.main.origin.root.preset_revision
    settings_file = session.paths.private / "settings.json"
    previous = settings_file.read_bytes() if settings_file.exists() else None
    with pytest.raises(ValueError, match="Choose"):
        provider.command(session, "subdir" if operation == "select" else "save workspace-edit {}")
    assert provider.selected_mode_id == "workspace-edit" and session.main.origin.root.preset_revision == revision
    assert session.main.execution_context is active
    assert (settings_file.read_bytes() if settings_file.exists() else None) == previous
    (session.cwd / "note.txt").write_text("ready")
    assert not run_tool(session, "Read note.txt", "read", {"path": "note.txt"}, reset=False).is_error


def test_child_approval_ceiling_survives_nested_creation_and_new_runs(broker_session):
    session = broker_session(ui=RecordingUI(["n"]), preset="read-only", approval="ask")
    with (
        child_runtime(session, "child", parent=session.main, approval_policy="never") as child,
        child_runtime(session, "grandchild", parent=child, approval_policy="ask") as grandchild,
    ):
        for runtime in (child, grandchild):
            faux.push("test", faux.reply(tools=[("write", {"path": "result.txt", "content": "initial"})]), faux.reply("done"))
            runtime.agent.prompt("Request permission for the next operation")
            assert runtime.permission_snapshot.approval == "never"
            assert not (session.cwd / "result.txt").exists() and not session.ui.questions


def test_queued_child_uses_submitting_runs_approval_and_resources(broker_session, monkeypatch):
    session = broker_session(ui=RecordingUI(["n"]), preset="read-only", approval="never")
    owner, jobs = session.main, session.services["jobs"]
    release, waiting, captured = threading.Event(), threading.Event(), []
    start_callable = jobs.start_callable
    session.bus.on("runtime_created", lambda rt: captured.append(rt) if rt.role == "subagent" else None)
    monkeypatch.setattr(jobs, "start_callable", lambda label, fn, **opts: start_callable(
        label, lambda sig: (waiting.set(), release.wait(10), fn(sig))[2], **opts,
    ))
    ctx = ToolContext("queued", session.cwd, threading.Event(), origin=owner.origin)
    session.tool("agent").execute({"description": "inspect", "prompt": "inspect", "background": True}, ctx)
    job = next(iter(jobs.jobs.values()))
    try:
        assert waiting.wait(10)
        session.approval_policy = "ask"
        session.services["execution"].select_mode("workspace-edit")
        owner.refresh_permission_snapshot()
        session.new_session()
        faux.push("test", faux.reply(tools=[("write", {"path": "result.txt", "content": "initial"})]), faux.reply("done"))
        release.set()
        assert job.done.wait(10)
        child, = captured
        assert child.origin.root is owner.origin.root and child.permission_snapshot.approval == "never"
        assert str(session.cwd) not in child.execution_context.resources.write_paths and not session.ui.questions
    finally:
        release.set()
        job.done.wait(10)


@pytest.mark.parametrize(("action", "change_at", "allowed"), [
    ("workspace-edit", "confirmation", True), ("workspace-edit", "dispatch", True),
    ("revoke", "confirmation", False), ("never", "dispatch", False),
])
def test_child_grant_respects_scope_of_changes_in_other_conversation(broker_session, monkeypatch, action, change_at, allowed):
    session = broker_session(ui=RecordingUI(["y"]), preset="read-only")
    with child_runtime(session, "worker", parent=session.main) as child:
        args = {"path": "result.txt", "content": "ok"}
        session.new_session()
        provider = session.services["execution"]

        def switch(*_):
            provider.command(session, action)
            return "y"

        def dispatch(_):
            if change_at == "dispatch":
                switch()
            return faux.reply(tools=[("write", args)])

        if change_at == "confirmation":
            monkeypatch.setattr(session.ui, "confirm", switch)
        faux.push("test", faux.reply(tools=[("write", {"path": "result.txt", "content": "initial"})]),
                  dispatch, faux.reply("done"))
        child.agent.prompt("Create the approved file")
        assert child.permission_snapshot.mode.id == "read-only"
        target = session.cwd / "result.txt"
        assert (target.read_text() == "ok") if allowed else (
            target.read_text() == "initial" if change_at == "dispatch" else not target.exists()
        )


@pytest.mark.parametrize("disabled", ["no-limit", "never", "headless"])
def test_shell_schema_and_agent_reject_forced_escalation(broker_session, disabled):
    session = broker_session(preset="no-limit" if disabled == "no-limit" else "read-only",
                             approval="never" if disabled == "never" else "ask",
                             ui=UI() if disabled == "headless" else RecordingUI(["y"]))
    schema = shell_schema(session)
    assert "unsandboxed" not in schema["properties"] and schema["additionalProperties"] is False
    system = session.main.request_context([]).system
    assert "unsandboxed=true" not in system
    if disabled != "no-limit":
        assert "escalation is disabled" in system
    for tool_name, args in (
        (session.services["shell"].current.tool_name, {"command": "echo started", "unsandboxed": True}),
        ("agent", {"description": "Implement", "prompt": "Write a file", "unsandboxed": True}),
    ):
        result = run_tool(session, "Force the parameter", tool_name, args)
        assert result.is_error and "unsandboxed" in result.text() and not result.details["execution"]["started"]
    assert not getattr(session.ui, "questions", []) and not getattr(session.services["execution"].sandbox, "_session_grants", None)


def test_status_and_permissions_report_mode_roots_and_grants(broker_session, make_session, tmp_path):
    host = make_session(settings={"execution": {"mode": "no-limit"}}, ui=RecordingUI())
    host.prompt("/status")
    host_out = host.ui.lines[-1]
    assert "Permissions: No-Limit" in host_out and "Host · OS permissions" in host_out
    assert "Read roots:" not in host_out and "Next task:" not in host_out

    target = tmp_path / "approved.txt"
    session = broker_session(("write", {"path": str(target), "content": "ok"}), "done",
                             preset="read-only", ui=RecordingUI(["y"]))
    session.ui.interactive = True
    session.prompt("Write the file")
    assert session.commands.get("status").concurrent
    session.prompt("/status")
    output = session.ui.lines[-1]
    assert session.store.id in output and session.main.model.spec in output
    assert f"Read roots: {session.cwd}" in output and str(target) in output
    assert "Read-Only" in output and "Shell network: off" in output
    assert "Token usage:" in output and "Context:" in output
    session.prompt("/permissions")
    summary = session.ui.lines[-1]
    assert str(target) in summary and summary in output and f"Session ID: {session.store.id}" not in summary


@pytest.mark.parametrize(("language", "expected"), [
    ("en", ("Permissions: Read-Only · approval: never", "Next task: Workspace-Edit",
            "Web: on · Shell network: off")),
    ("zh-CN", ("权限：Read-Only · 审批策略：never", "下一任务：Workspace-Edit",
               "受保护路径与例外规则：/permissions show", "网页访问：开 · Shell 联网：关")),
])
def test_permissions_summary_during_task_keeps_active_approval_and_mode(broker_session, language, expected):
    def during_task(_):
        for cmd in ("/permissions ask", "/permissions workspace-edit", "/permissions"):
            session.prompt(cmd)
        return faux.reply("done")

    session = broker_session(during_task, preset="read-only", approval="never", settings={"language": language})
    session.ui.interactive = True
    session.prompt("Inspect the workspace")
    for row in expected:
        assert row in session.ui.lines[-1].splitlines()


@pytest.mark.parametrize("kind", ["read_paths", "write_paths", "workdir_sandbox", "workdir_unsandboxed"])
def test_invalid_path_or_workdir_fails_atomically(broker_session, monkeypatch, kind):
    import virgo.harness.resource_approvals as approvals

    session = broker_session(preset="read-only", ui=RecordingUI(["y"]))
    if kind in {"read_paths", "write_paths"}:
        resolver = "resolve_read_path" if kind == "read_paths" else "resolve_write_path"
        real = getattr(approvals, resolver)
        monkeypatch.setattr(approvals, resolver, lambda v, *a, **kw: (
            (_ for _ in ()).throw(NotADirectoryError("component is not a directory")) if v == "unavailable" else real(v, *a, **kw)
        ))
        tool, args = ("read", {}) if kind == "read_paths" else ("write", {"content": "sample"})
        result = run_tool(session, "Use unavailable path", tool, {"path": "unavailable", **args})
        assert result.is_error and "component is not a directory" in result.text() and "error" not in result.details
        assert not session.ui.questions and not session.services["execution"].sandbox._session_grants
    else:
        (session.cwd / "report.txt").touch()
        result = run_tool(session, "Run in directory", session.services["shell"].current.tool_name,
                          {"workdir": "report.txt/page", "command": "echo started",
                           "unsandboxed": kind == "workdir_unsandboxed"})
        assert result.is_error and result.details["status"] == "invalid_workdir"
        assert result.details["boundary"]["payload_started"] is False
        assert not session.services["execution"]._once_host_grants


@pytest.mark.parametrize("high_risk", [False, True])
def test_unsandboxed_outside_workdir_prompts_once_and_audits_command(broker_session, tmp_path, monkeypatch, high_risk):
    session = broker_session(preset="read-only", ui=RecordingUI(["y", "a"]))
    shell = session.tool(session.services["shell"].current.tool_name)
    provider = session.services["execution"]
    cwd = tmp_path / "outside"
    cwd.mkdir()
    command = "git reset --hard" if high_risk else "echo report"
    launched = []
    monkeypatch.setattr(shell, "execute", lambda _a, ctx: (launched.append(provider.for_context(ctx).describe()) or "ran"))
    result = run_tool(session, "Run once", shell.name, {"command": command, "workdir": str(cwd), "unsandboxed": True})
    assert not result.is_error and launched[0]["fallback"] == "user_approved_unsandboxed"
    question, = session.ui.questions
    assert ("High-risk" in question) == high_risk
    if high_risk:
        match = detect_high_risk_command(command, cwd, session.cwd)
        assert match.category in question and match.reason in question
    assert f"Command: {command}" in question and f"Working directory: {cwd.resolve()}" in question
    assert all(t in question for t in ("outside the sandbox", "No-Limit (Host)", "Read-Only", "/permissions no-limit"))

    # Answering 'a' on unsandboxed is rejected without persisting rules, and unsandboxed grants do not open file reads.
    rejected = run_tool(session, "Try always", shell.name, {"command": "echo ok", "unsandboxed": True}, reset=False)
    assert rejected.is_error and rejected.details["boundary"]["reason"] == "confirmation_unavailable"
    assert not ResourceRules(session.paths.private).list(str(session.cwd))
    audits = session.store.custom("permission_request")
    assert audits[0]["scope"] == "once" and audits[0]["approved"] and list(map(tuple, audits[0]["permissions"])) == [("unsandboxed", command)]
    assert audits[1]["scope"] == "once" and audits[1]["approved"] is False
    assert not provider.sandbox._session_grants and not provider._once_host_grants
    ordinary = run_tool(session, "Check directory", "glob", {"pattern": "*", "path": str(cwd)}, reset=False)
    assert ordinary.is_error and ordinary.details["boundary"]["reason"] == "user_declined"


@pytest.mark.parametrize("reason", ["launch_error", "revoke"])
def test_unsandboxed_host_grant_discarded_on_launch_error_or_revoke(broker_session, monkeypatch, reason):
    session = broker_session(preset="read-only", ui=RecordingUI(["y"]))
    shell = session.tool(session.services["shell"].current.tool_name)
    provider = session.services["execution"]

    def intercept(_args, ctx):
        assert provider._once_host_grants
        if reason == "launch_error":
            raise InvalidWorkingDirectory("directory disappeared")
        session.prompt("/permissions revoke")
        assert not provider._once_host_grants
        return provider.for_context(ctx).provider

    monkeypatch.setattr(shell, "execute", intercept)
    result = run_tool(session, "Run once", shell.name, {"command": "echo report", "unsandboxed": True})
    assert not provider._once_host_grants
    assert (result.is_error and "directory disappeared" in result.text()) if reason == "launch_error" else (
        not result.is_error and result.text() == "sandbox"
    )


def test_unsandboxed_grant_is_scoped_to_originating_runtime(broker_session):
    session = broker_session(preset="read-only", ui=RecordingUI(["y"]))
    provider = session.services["execution"]
    shell = session.tool(session.services["shell"].current.tool_name)
    with child_runtime(session, "worker", parent=session.main) as child:
        assert child.execution_context is session.main.execution_context
        shared_call_id = "call_1"
        event = ToolCallEvent(
            shared_call_id, shell.name, {"command": "echo parent", "unsandboxed": True},
            shell, session.main.name, session.cwd, threading.Event(), session.main.origin,
        )
        assert session._before_tool(event) is None and session._before_tool_execute(event) is None

        # A child sharing base and the same call_id cannot consume or discard the parent's grant.
        child_ctx = ToolContext(shared_call_id, session.cwd, threading.Event(), child.name, origin=child.origin)
        assert provider.for_context(child_ctx).provider == "sandbox"
        provider.discard_finished_grant(AgentEvent("tool_execution_end", child.name, tool_call_id=shared_call_id), child)

        parent_ctx = ToolContext(shared_call_id, session.cwd, threading.Event(), session.main.name, origin=session.main.origin)
        granted = provider.for_context(parent_ctx)
        assert granted.provider == "host" and granted.fallback == "user_approved_unsandboxed"
        assert not provider._once_host_grants
