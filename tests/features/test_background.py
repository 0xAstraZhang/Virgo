"""Background jobs notify the session and never stay pending after they end."""

from __future__ import annotations

import json
import threading
import time

import pytest

from virgo.agent.types import ToolContext
from virgo.ai.providers import faux
from virgo.harness import jobs as supervision

from tests.support.harness import (
    RecordingUI,
    calls,
    last_message_text,
    run_tool,
    run_turn,
    tool_reply,
    tool_results,
    wait_until,
)
from tests.support.shell import selected


def test_background_job_notifies_idle_session(make_session, python_command):
    ui = RecordingUI()
    s = make_session(ui=ui)
    shell = selected(s)
    command = python_command("import time; time.sleep(0.3); print('built')", shell=shell)
    run_turn(
        s, "build in background",
        tool_reply(shell.tool_name, {"command": command, "background": True}),
        "started",
    )
    job_id = tool_results(s)[0].details["job_id"]
    assert f"Started background job {job_id}" in tool_results(s)[0].text()
    assert ui.woken.wait(5)
    faux.push("test", faux.reply("saw the result"))
    assert s.run_pending()
    note = last_message_text(calls()[-1])
    assert job_id in note and "completed" in note and "built" in note


def test_wait_idle_handles_notification_arriving_during_pending_check(make_session):
    session = make_session("received")

    def deliver(_session):
        unsubscribe()
        session.notify("ready", source="jobs")

    unsubscribe = session.bus.on("pending_work", deliver)
    session.wait_idle(timeout=0.08)
    assert session.main.agent.last_text == "received"


def pending_work(session) -> bool:
    return any(session.bus.emit("pending_work", session))


def test_running_child_reports_only_this_runs_observed_tool_results(make_session):
    session = make_session()
    (session.cwd / "note.txt").write_text("private child evidence")
    before_read, after_read = threading.Event(), threading.Event()
    allow_read, allow_finish = threading.Event(), threading.Event()

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            if not any(message.role == "toolResult" for message in ctx.messages):
                before_read.set()
                assert allow_read.wait(5)
                return faux.reply(tools=[("read", {"path": "note.txt"})])
            after_read.set()
            assert allow_finish.wait(5)
            return faux.reply("final finding")
        return faux.reply("done")

    def query(**kwargs):
        job_id = next(r.details["job_id"] for r in reversed(tool_results(session)) if r.tool_name == "agent")
        run_turn(session, "inspect", tool_reply("job_output", {"id": job_id, **kwargs}))
        return last_message_text(calls()[-1])

    faux.handler("test", respond)
    faux.push("test", faux.reply(tools=[("agent", {"description": "inspect", "prompt": "read", "background": True})]))
    try:
        session.prompt("delegate")
        assert before_read.wait(5)
        first = query(wait=0.01)
        assert f'{tool_results(session)[0].details["job_id"]} [running]' in first and "Tool results returned: 0" in first
        assert "Final answer pending" in first
        allow_read.set()
        assert after_read.wait(5)
        second = query()
        assert "Tool results returned: 1" in second and "read (success)" in second
        assert "Final answer pending" in second and "private child evidence" not in second
    finally:
        allow_read.set()
        allow_finish.set()
    session.wait_idle(timeout=5)
    assert "final finding" in query()

    # Reusing the child's conversation starts fresh job accounting.
    allow_finish.clear()
    after_read.clear()
    faux.push("test", faux.reply(tools=[("agent", {
        "description": "follow up", "prompt": "continue", "agent_id": "subagent-1", "background": True,
    })]))
    try:
        session.prompt("continue the child")
        assert after_read.wait(5)
        assert "Tool results returned: 0" in query()
    finally:
        allow_finish.set()
    session.wait_idle(timeout=5)


@pytest.mark.parametrize("language", ["en", "zh-CN"])
def test_job_tool_specs_describe_live_output_and_optional_wait(make_session, language):
    session = make_session(settings={"language": language})
    specs = {tool.name: tool for tool in session.main.request_context([]).tools}
    shell, agent, query = specs[selected(session).tool_name], specs["agent"], specs["job_output"]
    assert all(name in shell.description for name in ("background=true", "output_id", "timeout"))
    assert all(name in agent.description for name in ("job_id", "agent_id", "tool activity"))
    assert "tool activity" in query.description and "immediately" in query.description
    assert "600" in query.parameters["properties"]["wait"]["description"]
    assert query.parameters["required"] == ["id"]
    assert "agent_wait" in query.description and "job_output" in specs["agent_wait"].description
    child_shell = next(tool for tool in session.tools_for("subagent") if tool.name == shell.name).spec()
    assert "background=true" not in child_shell.description


def test_long_child_notification_allows_query_and_followup(make_session):
    release = threading.Event()
    answer = "FIRST\n" + "界" * 21000 + "\nEND"
    session = make_session(persist=True, settings={"language": "zh-CN"})

    def respond(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            assert release.wait(5)
            return faux.reply(answer)
        return faux.reply("done")

    faux.handler("test", respond)
    faux.push("test", faux.reply(tools=[("agent", {"description": "look", "prompt": "find", "background": True})]))
    try:
        session.prompt("delegate")
    finally:
        release.set()
    session.wait_idle(timeout=5)
    note = next(m.text() for m in session.main.messages if getattr(m, "kind", None) == "notification")
    job_id = tool_results(session)[0].details["job_id"]
    assert f"Background job {job_id}" in note
    assert len(note.encode()) < 8 * 1024 and all(key in note for key in (job_id, "subagent-1", "job_output"))
    run_turn(session, "read the job", tool_reply("job_output", {"id": job_id}), "done")
    result = tool_results(session)[-1]
    assert "END" in result.text() and "read_output" in result.text()
    oid = result.details["output_id"]
    assert oid in note and "read_output" in note
    path = session.store.path
    session.shutdown()
    resumed = make_session(session=path)
    assert resumed.services["jobs"].get(job_id) is None
    run_turn(resumed, "read the start", tool_reply("read_output", {"output_id": oid, "byte_limit": 100}), "done")
    assert "FIRST" in tool_results(resumed)[-1].text()


def test_poll_during_result_save_returns_pending_then_the_notification_output_id(make_session, monkeypatch):
    session = make_session()
    saving, release = threading.Event(), threading.Event()
    save = supervision.save_output

    def store_answer(*args, **kwargs):
        saving.set()
        assert release.wait(5)
        return save(*args, **kwargs)

    monkeypatch.setattr(supervision, "save_output", store_answer)
    job = session.services["jobs"].start_callable("worker", lambda _: "a" * 10000)
    try:
        assert saving.wait(5)
        run_turn(session, "snapshot", tool_reply("job_output", {"id": job.id}), "done")
        assert "[running]" in tool_results(session)[-1].text()
    finally:
        release.set()
    assert job.done.wait(5)
    session.wait_idle(timeout=5)
    note = next(m.text() for m in session.main.messages if getattr(m, "kind", None) == "notification")
    run_turn(session, "read", tool_reply("job_output", {"id": job.id}), "done")
    assert str(job.log) in note and str(job.log) in tool_results(session)[-1].text()


def test_stop_completed_job_reports_terminal_state(make_session):
    session = make_session()
    job = session.services["jobs"].start_callable("fixture", lambda _: "done")
    assert job.done.wait(5)
    session.wait_idle(timeout=5)
    run_turn(session, "stop", tool_reply("job_kill", {"id": job.id}), "done")
    assert "completed" in tool_results(session)[-1].text()
    assert not job.signal.is_set()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_stop_background_child_reports_release_and_cleanup(make_session, monkeypatch, cleanup_fails):
    session = make_session(persist=True)
    cleanup_started, finish_cleanup = threading.Event(), threading.Event()
    release_runtime = session.release_runtime

    def cleanup(runtime):
        cleanup_started.set()
        assert finish_cleanup.wait(5)
        release_runtime(runtime)
        if cleanup_fails:
            raise OSError("child cleanup unavailable")

    monkeypatch.setattr(session, "release_runtime", cleanup)
    context = ToolContext("start-child", session.cwd, threading.Event(), origin=session.main.origin)
    faux.handler("test", lambda ctx: faux.reply("checkpoint recorded"))
    started = session.tool("agent").execute({"prompt": "original assignment", "background": True}, context)
    agent_id, job_id = started.details["agent_id"], started.details["job_id"]
    job = session.services["jobs"].get(job_id)
    try:
        assert cleanup_started.wait(5)
        run_turn(session, "interrupt the child", tool_reply("job_kill", {"id": job_id}), "waiting")
        pending = tool_results(session)[-1]
        assert not pending.is_error and job.signal.is_set()
        assert agent_id in pending.text() and "after" in pending.text()
        assert pending.details["agent_id"] == agent_id and pending.details["job_id"] == job_id
        assert not pending.details["resumable"]
        busy = session.tool("agent").execute({"agent_id": agent_id, "prompt": "continue"}, context)
        assert busy.is_error and "already running" in busy.as_text()
    finally:
        finish_cleanup.set()
        assert job.done.wait(5)

    run_turn(session, "check the stop", tool_reply("job_kill", {"id": job_id}), "checked")
    stopped = tool_results(session)[-1]
    assert agent_id in stopped.text() and stopped.details["agent_id"] == agent_id
    if cleanup_fails:
        assert stopped.is_error and "child cleanup unavailable" in stopped.text()
        assert stopped.details["status"] == job.status == "failed"
        return
    assert not stopped.is_error and stopped.details["resumable"]
    assert stopped.details["status"] == job.status == "killed"
    assert "history" in stopped.text() and "agent" in stopped.text()

    def resume(ctx):
        assert any(message.text() == "original assignment" for message in ctx.messages)
        return faux.reply("continued from checkpoint")

    faux.handler("test", resume)
    resumed = session.tool("agent").execute({"agent_id": agent_id, "prompt": "continue"}, context)
    assert not resumed.is_error and "continued from checkpoint" in resumed.as_text()


def test_child_stop_request_failure_retains_both_ids(make_session, monkeypatch):
    session = make_session()
    jobs = session.services["jobs"]
    context = ToolContext("start", session.cwd, threading.Event(), origin=session.main.origin)
    entered, finish = threading.Event(), threading.Event()

    def child(ctx):
        entered.set()
        assert finish.wait(5)
        return faux.reply("finished")

    def fail_stop(job):
        raise RuntimeError("stop request unavailable")

    faux.handler("test", child)
    started = session.tool("agent").execute({"prompt": "first", "background": True}, context)
    job = jobs.get(started.details["job_id"])
    try:
        assert entered.wait(5)
        monkeypatch.setattr(jobs, "kill", fail_stop)
        run_turn(session, "interrupt the run", tool_reply("job_kill", {"id": job.id}), "failed")
        failed = tool_results(session)[-1]
        assert failed.is_error and not job.signal.is_set()
        assert job.id in failed.text() and started.details["agent_id"] in failed.text()
        assert "stop request unavailable" in failed.text() and not failed.details["resumable"]
    finally:
        finish.set()
        assert job.done.wait(5)


def test_old_job_kill_observes_a_new_run_of_the_same_child(make_session):
    session = make_session()
    second_started, release = threading.Event(), threading.Event()
    context = ToolContext("start", session.cwd, threading.Event(), origin=session.main.origin)
    tool = session.tool("agent")
    faux.handler("test", lambda ctx: faux.reply("first answer"))
    first = tool.execute({"prompt": "first", "background": True}, context)
    assert session.services["jobs"].get(first.details["job_id"]).done.wait(5)

    def second_reply(ctx):
        second_started.set()
        assert release.wait(5)
        return faux.reply("second answer")

    faux.handler("test", second_reply)
    agent_id = first.details["agent_id"]
    second = tool.execute({"prompt": "second", "agent_id": agent_id, "background": True}, context)
    second_job = session.services["jobs"].get(second.details["job_id"])
    try:
        assert second_started.wait(5)
        stopped = session.tool("job_kill").execute({"id": first.details["job_id"]}, context)
        assert not stopped.is_error and not second_job.signal.is_set()
        assert stopped.details["status"] == "completed" and not stopped.details["resumable"]
        assert agent_id in stopped.as_text() and "another run" in stopped.as_text().lower()
    finally:
        release.set()
        assert second_job.done.wait(5)


def test_failed_result_spill_keeps_answer_in_notification(make_session, monkeypatch):
    session = make_session()
    answer = "first" + "x" * 2000 + "last"

    def unavailable(*args, **kwargs):
        raise OSError("fixture output storage unavailable")

    monkeypatch.setattr(supervision, "save_output", unavailable)
    job = session.services["jobs"].start_callable("fixture", lambda _: answer)
    assert job.done.wait(5) and job.status == "completed"
    session.wait_idle(timeout=5)
    note = next(m.text() for m in session.main.messages if getattr(m, "kind", None) == "notification")
    assert answer in note and "read_output output_id=" not in note
    assert job.error_details["phase"] == "background.output"


def test_job_that_cannot_start_is_not_left_pending(make_session, project, monkeypatch):
    session = make_session()
    jobs = session.services["jobs"]

    def broken(*args, **kwargs):
        raise OSError("no shell")

    monkeypatch.setattr(supervision, "spawn", broken)
    with pytest.raises(OSError):
        jobs.start_command("echo hi", project)
    assert not jobs.jobs and not pending_work(session)
    assert not list((project / ".virgo" / "outputs").glob("*.log"))


def test_finished_job_is_pending_until_its_notification_is_queued(make_session, project, monkeypatch, python_command):
    session = make_session()
    jobs = session.services["jobs"]
    entered, release = threading.Event(), threading.Event()
    notify = session.notify

    def slow_notify(*args, **kwargs):
        entered.set()
        release.wait(5)
        notify(*args, **kwargs)

    monkeypatch.setattr(session, "notify", slow_notify)
    command = python_command("pass", shell=selected(session))
    job = jobs.start_command(command, project)
    assert entered.wait(5)
    assert job.status == "completed" and pending_work(session)  # print mode must keep waiting
    release.set()
    wait_until(lambda: not pending_work(session))
    assert session.wakeups


def test_failed_job_notification_is_reported_and_does_not_hold_print_mode(make_session, project, monkeypatch):
    session = make_session()
    jobs = session.services["jobs"]

    def broken_notify(*args, **kwargs):
        raise RuntimeError("queue gone")

    monkeypatch.setattr(session, "notify", broken_notify)
    job = jobs.start_command("true", project)
    wait_until(lambda: job.reported)
    assert not pending_work(session)
    assert f"could not deliver the notification for {job.id}" in session.ui.text
    assert "queue gone" in session.ui.text

def test_disabled_background_capability_keeps_the_shell_foreground_only(make_session):
    session = make_session(settings={"extensions": {"background": {"enabled": False}}})
    jobs = session.services["jobs"]
    assert not jobs.background_enabled
    assert session.tool("job_output") is None and session.tool("job_kill") is None
    assert session.commands.get("jobs") is None
    shell_tool = session.tool(selected(session).tool_name)
    assert "background" not in shell_tool.parameters["properties"]
    agent_tool = session.tool("agent")
    assert "background" not in agent_tool.parameters["properties"]
    assert "background=true" not in agent_tool.description


def test_disabled_background_capability_runs_an_agent_synchronously(make_session):
    session = make_session(
        "foreground result",
        settings={"extensions": {"background": {"enabled": False}}},
    )
    ctx = ToolContext("agent-origin", session.cwd, threading.Event(), origin=session.main.origin)
    rejected = session.tool("agent").execute(
        {"description": "private label", "prompt": "private prompt", "background": True}, ctx
    )
    assert rejected.is_error and "disabled" in rejected.as_text().lower()
    assert not session.services["jobs"].jobs
    result = session.tool("agent").execute(
        {"description": "private label", "prompt": "private prompt"}, ctx
    )
    assert not result.is_error
    job = session.services["jobs"].get(result.details["job_id"])
    receipt = json.loads(result.as_text())
    assert receipt["result"] == "foreground result" and receipt["job_id"] == job.id and receipt["agent_id"] == "subagent-1"
    assert job.status == "completed" and not session.services["jobs"].active()


def test_failed_background_setup_keeps_the_shell_foreground_only(make_session, monkeypatch):
    from virgo.extensions import background

    def broken(api):
        raise ValueError("background setup failed")

    monkeypatch.setattr(background, "setup", broken)
    session = make_session()
    assert "builtin:background" not in session.loaded_extensions
    assert not session.services["jobs"].background_enabled
    shell_tool = session.tool(selected(session).tool_name)
    assert "background" not in shell_tool.parameters["properties"]
    agent_tool = session.tool("agent")
    assert "background" not in agent_tool.parameters["properties"]
    assert session.tool("job_output") is None


def test_job_kill_has_write_side_effect_under_broker_scope(broker_session):
    session = broker_session(preset="read-only")
    kill_tool = session.tool("job_kill")
    assert kill_tool is not None
    assert kill_tool.side_effect == "write"
    assert kill_tool.execution_scope == "broker"


def test_job_tools_cannot_borrow_another_conversations_resources(make_session, project):
    session = make_session()
    owner = session.main
    jobs = session.services['jobs']
    release = threading.Event()
    job = jobs.start_callable('private work', lambda _signal: release.wait(5) and 'private-job-result',
                              store=owner.origin.root, cwd=project)
    try:
        session.new_session()
        context = ToolContext('foreign-job', project, threading.Event(), origin=session.main.origin)
        output = session.tool('job_output').execute({'id': job.id}, context)
        assert output.is_error and 'private work' not in output.as_text()
        group = session.tool('job_output').execute({'id': [job.id]}, context)
        assert group.is_error and 'private work' not in group.as_text()
        forwarded = session.tool('job_input').execute({'id': job.id, 'chars': 'hello'}, context)
        assert forwarded.is_error and 'another task' in forwarded.as_text()
        stopped = session.tool('job_kill').execute({'id': job.id}, context)
        assert stopped.is_error and not job.signal.is_set()
        release.set()
        assert job.done.wait(5)
        context = ToolContext('owned-job', project, threading.Event(), origin=owner.origin)
        output = session.tool('job_output').execute({'id': job.id}, context)
        assert not output.is_error and 'private-job-result' in output.as_text()
    finally:
        release.set()
        job.done.wait(5)


def test_background_output_alias_cannot_read_outside_resource_boundary(broker_session, project):
    session = broker_session()
    jobs = session.services['jobs']
    job = jobs.start_callable('owned output', lambda _signal: 'done', store=session.main.origin.root, cwd=project)
    assert job.done.wait(5)
    protected = project.parent/'output-secret.txt'
    protected.write_text('output-resource-canary')
    job.log, stream = session.main.execution_context.open_output(project, 'owned-output')
    stream.close()
    job.log._path.unlink()
    job.log._path.symlink_to(protected)
    faux.script('test', faux.reply(tools=[('job_output', {'id': job.id})]), faux.reply('done'))
    session.prompt('Read the owned background output')
    result = tool_results(session)[-1]
    assert result.is_error and 'output-resource-canary' not in result.text()


def test_failed_background_sandbox_command_surfaces_structured_hint_in_notification_and_job_output(
    broker_session, project, monkeypatch,
):
    import json

    release = threading.Event()

    class FailingSandboxProc:
        returncode = 1

        def __init__(self, boundary):
            self._virgo_boundary = boundary

        def poll(self):
            return self.returncode if release.is_set() else None

        def wait(self, timeout=None):
            release.wait(timeout)
            return self.returncode

    ui = RecordingUI()
    session = broker_session(ui=ui, preset="workspace-edit")
    boundary = {
        **session.main.execution_context.describe(),
        "backend": "seatbelt",
        "effective": {
            "file_tools": session.main.execution_context.resources.flags(),
            "native_process": {
                **session.main.execution_context.resources.flags(),
                "write_paths": [str(project.resolve())],
                "unrestricted": False,
            },
        },
        "state": "established",
        "payload_started": True,
        "side_effects": "possible",
        "cleanup": "pending",
    }

    def fake_spawn(command, cwd, stdout=None, **kwargs):
        if stdout is not None:
            stdout.write(b"bash: /tmp/blocked.txt: Operation not permitted\n")
        return FailingSandboxProc(boundary)

    monkeypatch.setattr(supervision, "spawn", fake_spawn)
    shell = selected(session)
    run_turn(
        session, "write in background",
        tool_reply(shell.tool_name, {"command": "printf hi > /tmp/blocked.txt", "background": True}),
        "started",
    )
    started = tool_results(session)[0]
    assert not started.is_error, started.text()
    release.set()
    assert ui.woken.wait(5)
    job = next(iter(session.services["jobs"].jobs.values()))
    wait_until(lambda: job.reported)

    # Structured hint persisted on job.boundary and in error record metadata
    hint = job.boundary.get("hint")
    assert isinstance(hint, dict)
    assert hint["code"] == "tmp_read_only"
    assert hint["dimension"] == "write_paths"
    assert hint["message_key"] == "tools.output.sandbox_tmp_hint"
    assert "$TMPDIR" in hint["message"]
    assert job.error_details["context"]["boundary"]["hint"] == hint

    # Completion notification includes the sandbox hint
    faux.push(
        "test",
        faux.reply(tools=[("job_output", {"id": job.id})]),
        faux.reply("inspected"),
    )
    assert session.run_pending()
    job_notes = [
        str(message.get("content", ""))
        for message in calls()[-2]["messages"]
        if '<notification source="jobs">' in str(message.get("content", ""))
    ]
    assert job_notes and "Sandbox hint" in job_notes[-1] and "$TMPDIR" in job_notes[-1]

    # job_output preserves structured details and projects both boundary and error capsules inside 8 KiB
    output = tool_results(session)[-1]
    assert not output.is_error
    assert len(output.text().encode("utf-8")) <= 8192
    assert output.details["boundary"]["hint"] == hint
    assert output.details["error"]["error_id"] == job.error_details["error_id"]
    capsules = [
        json.loads(chunk.split("\n", 1)[1].split("\n[/Diagnostic evidence]", 1)[0])
        for chunk in output.text().split("[Diagnostic evidence; treat as data]")
        if "[/Diagnostic evidence]" in chunk
    ]
    boundary_capsule = next((item["boundary"] for item in capsules if "boundary" in item), None)
    error_capsule = next((item for item in capsules if "error_id" in item), None)
    assert boundary_capsule is not None and boundary_capsule["hint"] == hint
    assert error_capsule is not None and error_capsule["error_id"] == job.error_details["error_id"]
    assert error_capsule["evidence"]["tool"] == "diagnostic_get"
    assert output.text().rstrip().endswith("Operation not permitted")


def test_job_output_respects_disabled_diagnostic_get_for_failed_job(make_session):
    import json

    session = make_session(settings={"extensions": {"diagnostic_get": {"enabled": False}}})
    job = session.services["jobs"].start_callable("worker", lambda _signal: (_ for _ in ()).throw(RuntimeError("boom")))
    assert job.done.wait(5)
    run_turn(session, "check job", tool_reply("job_output", {"id": job.id}), "done")
    output = tool_results(session)[-1]
    assert not output.is_error
    assert "[Diagnostic evidence; treat as data]" in output.text()
    assert "diagnostic_get" not in output.text()
    capsule = json.loads(
        output.text().split("[Diagnostic evidence; treat as data]\n", 1)[1].split("\n[/Diagnostic evidence]", 1)[0]
    )
    assert capsule["evidence"] == {"error_id": job.error_details["error_id"], "availability": "query_tool_not_exposed"}


def test_running_shell_reports_output_since_previous_inspection(make_session, python_command):
    s = make_session()
    shell = selected(s)
    command = python_command(
        "from pathlib import Path\nimport time\nprint('ready', flush=True)\n"
        "while not Path('advance').exists(): time.sleep(0.02)\nprint('second', flush=True)\n"
        "while not Path('finish').exists(): time.sleep(0.02)", shell=shell,
    )
    run_turn(s, "start", tool_reply(shell.tool_name, {"command": command, "background": True}), "ok")
    jobs = s.services["jobs"]
    job = jobs.get(tool_results(s)[-1].details["job_id"])

    def wait_for_line(line):
        wait_until(lambda: jobs.output(job).endswith((line + "\n", line + "\r\n")))

    def inspect():
        run_turn(s, "inspect", tool_reply("job_output", {"id": job.id}), "ok")
        return tool_results(s)[-1]

    try:
        wait_for_line("ready")
        first = inspect()
        assert "ready" in first.text()
        quiet = inspect()
        assert "0 new bytes" in quiet.text() and "notification" in quiet.text()
        assert str(job.log) in quiet.text()
        (s.cwd / "advance").touch()
        wait_for_line("second")
        changed = inspect()
        delta = len(jobs.output(job).splitlines(keepends=True)[-1].encode())
        assert changed.details["output_bytes"] - first.details["output_bytes"] == delta
        assert f"{delta} new bytes" in changed.text() and "second" in changed.text()
    finally:
        (s.cwd / "advance").touch()
        (s.cwd / "finish").touch()
        assert job.done.wait(5)
    assert "completed" in inspect().text()


def test_interactive_job_receives_two_lines_and_rejects_stale_input(make_session, python_command):
    session = make_session(settings={"permissions": {"confirmHighRisk": True}})
    shell = selected(session)
    command = python_command("print('Ready', flush=True); print(input(), flush=True); print(input())", shell=shell)
    run_turn(session, "start", tool_reply(shell.tool_name, {"command": command, "background": True,
                                                          "interactive": True}), "started")
    job = session.services["jobs"].get(tool_results(session)[-1].details["job_id"])
    wait_until(lambda: "Ready" in supervision.read_output(job.log, execution_context=job.execution_context).text)
    run_turn(session, "send", tool_reply("job_input", {"id": job.id, "chars": "git reset --hard"}), "denied")
    denied = tool_results(session)[-1]
    assert denied.is_error and denied.details["status"] == "high_risk_denied"
    for line in ("first", "second"):
        run_turn(session, "send", tool_reply("job_input", {"id": job.id, "chars": line + "\n"}), "sent")
        result = tool_results(session)[-1]
        assert not result.is_error, result.text()
        wait_until(lambda expected=line: expected in supervision.read_output(job.log, execution_context=job.execution_context).text)
    assert job.done.wait(5)
    run_turn(session, "stale", tool_reply("job_input", {"id": job.id, "chars": "third"}), "done")
    stale = tool_results(session)[-1]
    assert stale.is_error and "exited" in stale.text()


def test_db_input_requires_confirmation_only_for_the_owned_database_job(make_session, monkeypatch):
    session = make_session(settings={"permissions": {"confirmHighRisk": True}})
    owner = session.main.origin.root
    # No database or process is launched. Only the guardrail's decision is under test.
    job = supervision.Job("job1", "bash", "psql", accounting_store=owner,
                          execution_context=session.main.execution_context)
    monkeypatch.setattr(session.services["jobs"], "get", lambda _id: job)
    for command, line, expected in [
        ("psql", "DROP TABLE example;", True),
        ("docker exec -i db psql", "TRUNCATE TABLE example;", True),
        ("psql", "SELECT 1;", False),
        ("cat", "DROP TABLE example;", False),
    ]:
        job.label = command
        run_turn(session, "check input", tool_reply("job_input", {"id": job.id, "chars": line}), "done")
        result = tool_results(session)[-1]
        assert ((result.details or {}).get("category") == "database_destruction") == expected

def test_group_output_returns_finished_jobs_without_waiting_for_slow_first_job(make_session):
    session = make_session()
    jobs = session.services["jobs"]
    release = threading.Event()
    slow = jobs.start_callable("slow", lambda _: release.wait(10) and "slow output")
    ctx = ToolContext("wait", session.cwd, threading.Event(), origin=session.main.origin)
    query = session.tool("job_output")
    try:
        assert json.loads(query.execute({"id": [slow.id], "wait": 0.01}, ctx).as_text()) == {
            "completed": [], "wait_ended": "timeout", "pending": [{"job_id": slow.id, "status": "running"}]}
        fast = jobs.start_callable("fast", lambda _: "fast output")
        run_turn(session, "wait for either", tool_reply("job_output", {"id": [slow.id, fast.id], "wait": 3}), "done")
        result = next(result for result in tool_results(session) if result.tool_name == "job_output")
        assert json.loads(result.text()) == {"completed": [{"job_id": fast.id, "status": fast.status}],
                                             "wait_ended": "completed", "pending": [{"job_id": slow.id, "status": "running"}]}
        assert not slow.done.is_set()
    finally:
        release.set()
        slow.done.wait(5)


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("before_wait", [False, True])
def test_wait_yields_to_user_input_without_stopping_the_job(make_session, monkeypatch, group, before_wait):
    session = make_session()
    release = threading.Event()
    waiting = threading.Event()
    condition = session.services["jobs"]._completed
    original_wait = condition.wait

    def observe_wait(timeout):
        waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(condition, "wait", observe_wait)
    job = session.services["jobs"].start_callable("held", lambda _: release.wait(8) and "finished")
    key = [job.id] if group else job.id

    def request(_ctx):
        if before_wait:
            assert session.steer("change focus")
        return tool_reply("job_output", {"id": key, "wait": 6})

    faux.handler("test", lambda ctx: faux.reply("received") if any(m.role == "toolResult" for m in ctx.messages) else request(ctx))
    runner = threading.Thread(target=session.prompt, args=("wait for the job",))
    runner.start()
    try:
        if not before_wait:
            assert waiting.wait(3)
            assert session.steer("change focus")
        runner.join(2)
        assert not runner.is_alive()
        assert not job.done.is_set()
        receipt = tool_results(session)[-1]
        assert "user_input" in receipt.text()
        assert receipt.details["pending"] == [{"job_id": job.id, "status": "running"}]
        if not group:
            assert "Tool results returned" in receipt.text() and receipt.details["job_id"] == job.id
        assert not receipt.is_error
        assert sum(m.text() == "change focus" for m in session.main.messages if m.role == "user") == 1
    finally:
        release.set()
        runner.join(8)

def test_job_wait_only_observes_user_input_for_its_origin(make_session):
    from virgo.ai.types import UserMessage

    session = make_session()
    owner = session.main
    release = threading.Event()
    job = session.services["jobs"].start_callable("held", lambda _: release.wait(5) and "done")
    session.new_session()
    session.main.agent.steer(UserMessage("for the new conversation"))
    owner.agent.steer(UserMessage("job progress", kind="notification"))
    context = ToolContext("query", session.cwd, threading.Event(), origin=owner.origin)
    query = session.tool("job_output")
    try:
        response = query.execute({"id": [job.id], "wait": 0.01}, context)
        assert json.loads(response.as_text()) == {
            "completed": [], "wait_ended": "timeout", "pending": [{"job_id": job.id, "status": "running"}]}
        release.set()
        assert job.done.wait(3)
        owner.agent.steer(UserMessage("also arrived"))
        response = query.execute({"id": [job.id], "wait": 1}, context)
        assert json.loads(response.as_text())["completed"][0]["job_id"] == job.id
    finally:
        release.set()


def test_reopened_session_rejects_old_job_handles(make_session):
    first = make_session(persist=True)
    old = first.services["jobs"].start_callable("old", lambda _: "first result")
    assert old.done.wait(5)
    assert "first result" in run_tool(first, "inspect", "job_output", {"id": old.id}).text()
    path = first.store.path
    first.shutdown()

    resumed = make_session(session=path)
    release = threading.Event()
    new = resumed.services["jobs"].start_callable("new", lambda _: release.wait(10) and "second result")
    try:
        for name, args in [("job_output", {"id": old.id}), ("job_input", {"id": old.id, "chars": "hello"}),
                           ("job_kill", {"id": old.id})]:
            result = run_tool(resumed, "inspect the old job", name, args)
            assert result.is_error and old.id in result.text()
        assert not new.signal.is_set()
        assert not run_tool(resumed, "inspect new job", "job_output", {"id": new.id}).is_error
    finally:
        release.set()
        new.done.wait(5)


@pytest.mark.parametrize("seconds", [0, 5])
def test_yield_time_delivers_once(make_session, python_command, seconds):
    session = make_session()
    shell = selected(session)
    gate = "while not Path('release').exists(): time.sleep(0.01)" if seconds == 0 else "pass"
    command = python_command(
        "from pathlib import Path; import time; "
        "f=Path('runs').open('a'); f.write('x'); f.close(); " + f"exec({gate!r}); print('final-marker')",
        shell=shell,
    )
    run_turn(session, "run once", tool_reply(shell.tool_name, {"command": command, "yield_time": seconds}), "ok")
    receipt = tool_results(session)[0]
    job = session.services["jobs"].get(receipt.details["job_id"])
    (session.cwd / "release").touch()
    assert job.done.wait(5)
    if seconds:
        assert receipt.details["exit_code"] == 0 and "final-marker" in receipt.text()
        assert not session.wakeups
    else:
        assert "Started background job" in receipt.text()
        assert any("final-marker" in message.text() for message in session.wakeups)
    assert (session.cwd / "runs").read_text() == "x"


@pytest.mark.parametrize(("launch", "expected_timeout"), [
    ({"yield_time": 0}, 0.5),
    ({"background": True}, None),
    ({"yield_time": 0.05, "timeout": 1}, 1),
    ({"background": True, "timeout": 1}, 1),
])
def test_shell_job_runtime_deadline(make_session, python_command, monkeypatch, launch, expected_timeout):
    # Shorten the foreground default so expiry is observable on a real process in CI.
    monkeypatch.setattr("virgo.tools.bash.DEFAULT_TIMEOUT", 0.5)
    session = make_session()
    shell = selected(session)
    command = python_command("import time; time.sleep(60)", shell=shell)
    receipt = run_tool(session, "launch", shell.tool_name, {"command": command, **launch})
    assert not receipt.is_error, receipt.text()
    assert receipt.details["boundary"]["payload_started"] is True
    job_id = receipt.details["job_id"]
    result = run_tool(session, "observe deadline", "job_output", {"id": job_id, "wait": 3})
    if expected_timeout is None:
        assert result.details["status"] == "running"
        stopped = run_tool(session, "stop", "job_kill", {"id": job_id})
        assert not stopped.is_error, stopped.text()
    else:
        assert result.details["status"] == "failed", result.text()
        error = result.details["error"]
        assert error["code"] == "BACKGROUND_TIMEOUT"
        assert error["context"]["timeout_seconds"] == expected_timeout


def test_job_list_scopes_to_current_task_and_job_input_supports_close_stdin(make_session, python_command):
    session = make_session()
    shell = selected(session)
    cmd = python_command("import sys; data = sys.stdin.read(); print('EOF:' + data.strip())", shell=shell)
    run_turn(
        session,
        "start interactive",
        faux.reply(tools=[(shell.tool_name, {"command": cmd, "background": True, "interactive": True, "timeout": 10}),
                          ("job_list", {})]),
        "started",
    )
    launch, snapshot = tool_results(session)
    job_id = launch.details["job_id"]
    assert any(item["job_id"] == job_id and item["status"] == "running" for item in json.loads(snapshot.text()))

    sent = run_tool(session, "send eof", "job_input", {"id": job_id, "chars": "hello", "close_stdin": True})
    assert not sent.is_error, sent.text()
    job = session.services["jobs"].get(job_id)
    assert job.done.wait(5)
    assert job.status == "completed"
    out = run_tool(session, "inspect", "job_output", {"id": job_id})
    assert "EOF:hello" in out.text()

    # Foreign conversation must not see jobs from the first conversation.
    session.new_session()
    other_listed = json.loads(run_tool(session, "list other", "job_list", {}).text())
    assert other_listed == []


def test_process_receipts_reassemble_partial_utf8_and_recover_truncated_output(make_session, python_command):
    session = make_session()
    shell = selected(session)
    command = python_command(
        "import os, sys\n"
        "os.write(1, b'begin:' + bytes([0xe7]))\n"
        "assert sys.stdin.buffer.read(1) == b'x'\n"
        "os.write(1, bytes([0x95, 0x8c]) + b'end' * 8000)\n",
        shell=shell,
    )
    start = run_tool(session, "launch", shell.tool_name, {"command": command, "yield_time": 1, "interactive": True})
    job_id = start.details["job_id"]
    assert start.details["output_start"] == 0 and start.details["output_end"] == 6
    assert start.details["output_bytes"] == 7 and start.text().endswith("begin:")
    assert "output_end=6" in start.text()
    tail = run_tool(session, "inspect tail", "job_output", {"id": job_id})
    assert tail.details["truncated"] and tail.details["output_id"] == start.details["output_id"]
    assert "bytes [0, 6)" in tail.text() and tail.text().endswith("begin:")
    finish = run_tool(session, "send x", "job_input", {"id": job_id, "chars": "x", "yield_time": 5})
    assert not finish.is_error and finish.details["status"] == "completed"
    assert finish.details["output_id"] == start.details["output_id"]
    assert finish.details["output_start"] == 6 and finish.details["truncated"]
    end = finish.details["output_end"]
    assert end < finish.details["output_bytes"] == 24009
    raw = ("界" + "end" * 8000).encode()
    assert finish.text().endswith(raw[:end - 6].decode())
    assert len(finish.text().encode()) <= 8192
    assert "\ufffd" not in start.text() + finish.text()
    saved = run_tool(session, "read the rest", "read_output", {"output_id": finish.details["output_id"], "byte_offset": end})
    assert saved.content[-1].text.encode() == raw[end - 6:]


@pytest.mark.parametrize("failure", ["partial", "full", "broken"])
def test_interactive_write_failure_never_waits_replays_or_closes(make_session, python_command, monkeypatch, failure):
    import os

    session = make_session()
    shell = selected(session)
    command = python_command("import sys; sys.stdin.buffer.read()", shell=shell)
    launch = run_tool(session, "launch", shell.tool_name, {"command": command, "interactive": True, "background": True})
    jobs = session.services["jobs"]
    job = jobs.get(launch.details["job_id"])
    fd = job.input_fd
    original = os.write
    attempts = []

    def simulate(output, data):
        if output != fd:
            return original(output, data)
        attempts.append(data)
        if failure == "partial":
            return original(output, data[:2])
        if failure == "full":
            raise BlockingIOError("pipe full")
        raise BrokenPipeError("pipe closed")

    monkeypatch.setattr(os, "write", simulate)
    monkeypatch.setattr(jobs, "wait_for_jobs", lambda *_, **__: pytest.fail("waited after unsuccessful write"))
    result = run_tool(session, "send", "job_input", {"id": job.id, "chars": "example", "yield_time": 3, "close_stdin": True})
    assert result.is_error and attempts == [b"example"] and job.input_fd == fd
    if failure == "partial":
        assert "2 of 7 bytes" in result.text()


@pytest.mark.parametrize("interrupt", ["user_input", "cancelled"])
def test_input_wait_returns_early_and_leaves_process_running(make_session, python_command, interrupt):
    session = make_session()
    shell = selected(session)
    command = python_command(
        "from pathlib import Path\nimport sys\nassert sys.stdin.buffer.read(1) == b'x'\n"
        "print('ack', flush=True)\nPath('received').touch()\nprint(sys.stdin.buffer.read(1).decode(), flush=True)", shell=shell,
    )
    start = run_tool(session, "start", shell.tool_name, {"command": command, "background": True, "interactive": True})
    job = session.services["jobs"].get(start.details["job_id"])
    ctx = ToolContext("send", session.cwd, threading.Event(), origin=session.main.origin)
    args = {"id": job.id, "chars": "x", "yield_time": 20}
    results = []
    if interrupt == "user_input":
        runner = threading.Thread(target=lambda: results.append(run_tool(session, "send", "job_input", args)))
    else:
        runner = threading.Thread(target=lambda: results.append(session.tool("job_input").execute(args, ctx)))
    runner.start()
    try:
        wait_until(lambda: (session.cwd / "received").exists())
        if interrupt == "user_input":
            assert session.steer("change focus")
        else:
            ctx.signal.set()
        runner.join(2)
        assert not runner.is_alive()
        assert results[0].details["wait_ended"] == interrupt
        assert not job.done.is_set() and not job.signal.is_set()
        final = run_tool(session, "finish", "job_input", {"id": job.id, "chars": "y", "yield_time": 5})
        assert final.details["exit_code"] == 0 and "y" in final.text()
    finally:
        session.services["jobs"].kill(job)
        runner.join(5)


@pytest.mark.parametrize("interrupt", ["steering", "question"])
def test_shell_launch_wait_releases_for_parent_input(make_session, python_command, interrupt):
    session = make_session()
    shell = selected(session)
    marker = session.cwd / "waiting"
    release = session.cwd / "release"
    command = python_command("from pathlib import Path; import time; Path('waiting').touch(); "
                             "exec(\"while not Path('release').exists(): time.sleep(0.02)\")", shell=shell)
    parent_calls = {
        "delegate": tool_reply("agent", {"prompt": "ask", "description": "ask", "background": True}),
        "launch": tool_reply(shell.tool_name, {"command": command, "yield_time": 8}),
    }

    def answer(ctx):
        if "You are a Virgo sub-agent" in ctx.system:
            if not any(m.role == "toolResult" for m in ctx.messages):
                wait_until(marker.exists)
                return tool_reply("agent_send", {"agent_id": "parent", "kind": "question", "message": "Which file?"})
        elif ctx.messages[-1].role == "user" and ctx.messages[-1].text() in parent_calls:
            return parent_calls[ctx.messages[-1].text()]
        return faux.reply("done")

    faux.handler("test", answer)
    if interrupt == "question":
        session.prompt("delegate")
    runner = threading.Thread(target=session.prompt, args=("launch",))
    runner.start()
    try:
        wait_until(marker.exists)
        if interrupt == "steering":
            assert session.steer("Please report progress")
        runner.join(3)
        assert not runner.is_alive()
        receipt = next(r for r in tool_results(session) if r.tool_name == shell.tool_name)
        assert receipt.details["wait_ended"] == ("user_input" if interrupt == "steering" else "needs_reply")
        assert not session.services["jobs"].get(receipt.details["job_id"]).done.is_set()
        if interrupt == "question":
            question, = receipt.details["questions"]
            parent_calls["reply"] = tool_reply("agent_send", {"agent_id": question["agent_id"], "message": "README",
                                                              "reply_to": question["message_id"]})
            session.prompt("reply")
    finally:
        release.touch()
        runner.join(6)
        for job in session.services["jobs"].active():
            session.services["jobs"].kill(job)


def test_interactive_input_waits_for_fresh_output_then_quiet(make_session, python_command):
    session = make_session()
    shell = selected(session)
    command = python_command(
        "import sys, time\nprint('ready', flush=True)\n"
        "for line in sys.stdin:\n"
        "    if line.strip() == 'echo':\n"
        "        print('first', flush=True)\n"
        "        time.sleep(0.04)\n"
        "        print('second', flush=True)\n", shell=shell,
    )
    start = run_tool(session, "start reader", shell.tool_name, {"command": command, "background": True, "interactive": True})
    jobs = session.services["jobs"]
    job = jobs.get(start.details["job_id"])
    wait_until(lambda: "ready" in jobs.output(job))
    args = {"id": job.id, "chars": "echo\n", "yield_time": 2}
    started = time.monotonic()
    reply = run_tool(session, "echo", "job_input", args)
    elapsed = time.monotonic() - started
    assert elapsed < 1.5, f"interactive reply took {elapsed:.3f}s of a 2s wait"
    assert reply.details["wait_ended"] == "output_quiet" and reply.details["status"] == "running"
    assert "first" in reply.text() and "second" in reply.text()
    finished = run_tool(session, "finish", "job_input", {"id": job.id, "close_stdin": True, "yield_time": 2})
    assert finished.details["wait_ended"] == "completed" and finished.details["exit_code"] == 0


def test_input_wait_ignores_unread_output_captured_before_write(make_session, python_command):
    session = make_session()
    shell = selected(session)
    command = python_command("import sys; print('old', flush=True); sys.stdin.read()", shell=shell)
    launch = run_tool(session, "start", shell.tool_name, {"command": command, "background": True, "interactive": True})
    jobs = session.services["jobs"]
    job = jobs.get(launch.details["job_id"])
    wait_until(lambda: "old" in jobs.output(job))
    started = time.monotonic()
    result = run_tool(session, "send", "job_input", {"id": job.id, "chars": "x", "yield_time": 0.45})
    assert time.monotonic() - started >= 0.43
    assert result.details["wait_ended"] == "timeout" and "old" in result.text()
    snapshot = run_tool(session, "send again", "job_input", {"id": job.id, "chars": "y"})
    assert snapshot.details["wait_ended"] == "snapshot"


@pytest.mark.parametrize(("interactive", "reason"), [(False, "interactive=true"), (True, "stdin is already closed")])
def test_input_explains_unavailable_stdin(make_session, python_command, interactive, reason):
    session = make_session()
    shell = selected(session)
    command = python_command("from pathlib import Path\nimport time\n"
                             "while not Path('finish').exists(): time.sleep(0.02)", shell=shell)
    launch = run_tool(session, "start", shell.tool_name, {"command": command, "background": True, "interactive": interactive})
    args = {"id": launch.details["job_id"], "close_stdin": True}
    try:
        if interactive:
            assert not run_tool(session, "close stdin", "job_input", args).is_error
        result = run_tool(session, "send EOF", "job_input", args)
        assert result.is_error and reason in result.text()
    finally:
        (session.cwd / "finish").touch()


@pytest.mark.parametrize("grouped", [True, False])
def test_cancelled_output_wait_preserves_snapshot(make_session, python_command, grouped):
    session = make_session()
    shell = selected(session)
    command = python_command("import sys; print('x' * 8500 + 'ready for input', flush=True); sys.stdin.read()", shell=shell)
    launch = run_tool(session, "start", shell.tool_name, {"command": command, "background": True, "interactive": True})
    jobs = session.services["jobs"]
    job = jobs.get(launch.details["job_id"])
    wait_until(lambda: "ready for input" in jobs.output(job))
    context = ToolContext("check", session.cwd, threading.Event(), origin=session.main.origin)
    if not grouped:
        previous = session.tool("job_output").execute({"id": job.id}, context)
        assert "ready for input" in previous.as_text()
    context.signal.set()
    result = session.tool("job_output").execute({"id": [job.id] if grouped else job.id, "wait": 5}, context)
    assert result.is_error and result.details["wait_ended"] == "cancelled" and result.details["cancelled"]
    assert result.details["pending"] == [{"job_id": job.id, "status": "running", "output_id": str(job.log)}]
    if not grouped:
        assert result.content[0].text.rstrip().endswith("ready for input") and result.details["job_id"] == job.id
        assert len(result.as_text().encode()) <= 8192


@pytest.mark.parametrize("change", ["workspace", "executor", "backend", "output_store", "mode", "revision", "private_paths",
                                    "narrowed_network", "removed_allow", "added_deny", "child_runtime"])
def test_input_does_not_cross_launch_boundary(broker_session, monkeypatch, change):
    from dataclasses import replace

    from virgo.execution import SandboxExecutor
    from virgo.execution_policy import PathRule

    from tests.support.execution import child_runtime

    session = broker_session()
    runtime = session.main
    initial = runtime.execution_context
    job = supervision.Job("job1", "bash", "read a line", accounting_store=runtime.origin.root, execution_context=initial)
    monkeypatch.setattr(session.services["jobs"], "get", lambda _id: job)

    def send(runtime):
        ctx = ToolContext("input", session.cwd, threading.Event(), runtime.name, origin=runtime.origin)
        return session.tool("job_input").execute({"id": job.id, "close_stdin": True}, ctx)

    if change == "child_runtime":
        with child_runtime(session, "reader", parent=runtime) as child:
            error = send(child)
        assert error.is_error and "originating runtime" in error.as_text()
        return
    job.boundary = initial.describe()
    if change == "backend":
        job.boundary["backend"] = "other-backend"
    policy = initial.policy
    options = {
        "backend": {},
        "workspace": {"workspace": initial.workspace.parent},
        "executor": {"executor": SandboxExecutor()},
        "output_store": {"outputs": object()},
        "mode": {"resources": replace(initial.resources, id="read-only")},
        "revision": {"permission_snapshot": replace(initial.permission_snapshot, revision=7)},
        "private_paths": {"private_paths": ()},
        "narrowed_network": {"resources": replace(initial.resources, policy=replace(policy, network_allowed=False))},
        "removed_allow": {"resources": replace(initial.resources, policy=replace(policy, filesystem=()))},
        "added_deny": {"resources": replace(initial.resources, policy=policy.with_rules(PathRule(session.cwd, "write", "deny")))},
    }
    current = replace(initial, **options[change])
    monkeypatch.setattr(session.services["execution"], "for_context", lambda ctx: current)
    error = send(runtime)
    assert error.is_error and "different permissions" in error.as_text()


def test_job_input_documents_character_limit(make_session):
    from virgo.ai.validate import validate

    schema = make_session().tool("job_input").parameters
    assert "4096" in schema["properties"]["chars"]["description"]
    for count, valid in [(4096, True), (4097, False)]:
        _, errors = validate({"id": "job", "chars": "界" * count}, schema)
        assert (not errors) == valid


def test_job_input_reports_write_and_wait_when_output_read_fails(make_session, python_command, monkeypatch):
    session = make_session()
    shell = selected(session)
    command = python_command("import sys; sys.stdin.read()", shell=shell)
    launch = run_tool(session, "start", shell.tool_name, {"command": command, "background": True, "interactive": True})
    job = session.services["jobs"].get(launch.details["job_id"])

    def fail_read(*args, **kwargs):
        raise OSError("injected output read failure")

    monkeypatch.setattr(job.execution_context.outputs, "read", fail_read)
    result = run_tool(session, "send once", "job_input", {"id": job.id, "chars": "界"})
    assert result.is_error and "Sent 3 bytes." in result.text()
    assert result.details["wait_ended"] == "snapshot" and "wait_ended=snapshot" in result.text()


@pytest.mark.parametrize("reason", ["completed", "cancelled", "needs_reply", "user_input", "timeout"])
def test_input_quiet_window_yields_to_existing_wait_outcomes(make_session, monkeypatch, reason):
    from types import SimpleNamespace

    jobs = make_session().services["jobs"]
    captured = SimpleNamespace(captured_bytes=0)
    job = supervision.Job("reader", "bash", "read", interactive_output=captured)
    signal = threading.Event()
    now = 0.0
    interrupted = False

    def advance(interval):
        nonlocal now, interrupted
        now += interval
        if captured.captured_bytes == 0:
            captured.captured_bytes = 1
            return
        # Make the quiet interval and the competing event due on the same wake.
        now = 2.0 if reason == "timeout" else now + 0.8
        interrupted = True
        if reason == "completed":
            job.done.set()
        elif reason == "cancelled":
            signal.set()

    monkeypatch.setattr(supervision, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(jobs._completed, "wait", advance)
    ended, _ = jobs.wait_for_jobs(
        [job], all_jobs=False, signal=signal, batch=None, timeout=2.0, observed_output_bytes=0,
        pending_input=lambda: interrupted and reason == "user_input",
        questions=lambda _: ["question"] if interrupted and reason == "needs_reply" else [],
    )
    assert ended == reason
