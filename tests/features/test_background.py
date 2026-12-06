"""Background jobs notify the session and never stay pending after they end."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from virgo.agent.types import ToolContext
from virgo.ai.providers import faux
from virgo.ai.types import UserMessage
from virgo.extensions import background
from virgo.harness import jobs as supervision
from virgo.harness import session as session_mod
from virgo.tools.output_text import MAX_BYTES, MAX_LINES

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


def pending_work(session) -> bool:
    return any(session.bus.emit("pending_work", session))


def test_background_shell_lifecycle_eof_list_and_notification(make_session, python_command, monkeypatch):
    ui = RecordingUI()
    s = make_session(ui=ui)
    shell = selected(s)
    command = python_command("import sys, time; time.sleep(0.2); "
                             "sys.stdout.buffer.write(('界' * 1100 + ' EOF: ' + repr(sys.stdin.read())).encode())", shell=shell)
    run_turn(s, "build in background", tool_reply(shell.tool_name, {"command": command, "background": True}), "started")
    launch = tool_results(s)[0]
    job_id = launch.details["job_id"]
    assert f"Started background job {job_id}" in launch.text()
    assert ui.woken.wait(5)
    faux.push("test", faux.reply("saw the result"))
    assert s.run_pending()
    note = next(m.text() for m in s.main.messages if getattr(m, "kind", None) == "notification")
    assert job_id in note and "completed" in note and "EOF: ''" in note

    assert "界" * 1100 in note and "Output file:" not in note and "job_output" not in note

    out = run_tool(s, "inspect", "job_output", {"id": job_id})
    assert not out.is_error and "EOF: ''" in out.text()
    listed, = json.loads(run_tool(s, "list jobs", "job_list", {}).text())
    assert listed == {
        "job_id": job_id, "kind": shell.tool_name, "agent_id": None, "status": "completed",
        "elapsed": listed["elapsed"], "label": command[:200], "exit_code": 0,
        "output_path": launch.details["output_path"],
    }
    stopped = run_tool(s, "stop", "job_kill", {"id": job_id})
    assert "completed" in stopped.text() and not s.services["jobs"].get(job_id).signal.is_set()

    s.new_session()
    assert json.loads(run_tool(s, "list other", "job_list", {}).text()) == []

    # A command that fails to spawn must not leave a pending job or orphaned output log.
    outputs_dir = s.main.execution_context.outputs.directory
    before_logs = list(outputs_dir.glob("*.log"))
    monkeypatch.setattr(supervision, "spawn", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no shell")))
    with pytest.raises(OSError):
        s.services["jobs"].start_command("echo hi", s.cwd)
    assert set(s.services["jobs"].jobs) == {job_id} and not pending_work(s)
    assert list(outputs_dir.glob("*.log")) == before_logs


@pytest.mark.parametrize(("job_timeout", "idle_timeout", "should_finish"), [
    (1e12, None, True),
    (None, None, False),
    (10, 0.05, False),
], ids=["timed-job-waits", "untimed-stops", "explicit-timeout-stops"])
def test_wait_idle_respects_pending_deadlines_and_stops_on_expiry(
    make_session, python_command, monkeypatch, job_timeout, idle_timeout, should_finish,
):
    monkeypatch.setattr(session_mod, "DEFAULT_IDLE_TIMEOUT", 0.05 if should_finish else 0.1)
    monkeypatch.setattr(supervision, "_PENDING_DEADLINE_GRACE", 0.1)
    session = make_session("received") if should_finish else make_session()
    if not should_finish:
        for invalid in (float("inf"), float("nan"), "later"):
            session.bus.on("pending_deadline", lambda _session, value=invalid: value)
    body = "import time; time.sleep(0.3); print('built')" if should_finish else "import time; time.sleep(2)"
    command = python_command(body, shell=selected(session))
    job = session.services["jobs"].start_command(command, session.cwd, timeout=job_timeout)
    started = time.monotonic()
    assert session.wait_idle(timeout=idle_timeout) is should_finish
    if should_finish:
        assert job.status == "completed" and job.id in last_message_text(calls()[-1])
    else:
        assert (idle_timeout or session_mod.DEFAULT_IDLE_TIMEOUT) <= time.monotonic() - started < 1
        assert not job.done.is_set()


@pytest.mark.parametrize("timeout", [None, 0.5], ids=["default-refreshes", "explicit-fixed"])
def test_wait_idle_deadline_window_refresh_vs_explicit_expiry(make_session, monkeypatch, timeout):
    session = make_session("first received", "second received")
    now = 0.0
    arrivals = [(0.35, "first job done"), (0.7, "second job done")]

    def wait(seconds):
        nonlocal now
        now += seconds
        if arrivals and now >= arrivals[0][0]:
            session.notify(arrivals.pop(0)[1], source="jobs")

    with monkeypatch.context() as mp:
        mp.setattr(session_mod, "time", SimpleNamespace(monotonic=lambda: now))
        mp.setattr(session_mod, "DEFAULT_IDLE_TIMEOUT", 0.5)
        mp.setattr(session._wakeup, "wait", wait)
        session.bus.on("pending_work", lambda _session: bool(arrivals))
        if timeout is None:
            assert session.wait_idle()
            first, second = calls()
            assert "first job done" in last_message_text(first)
            assert "second job done" in last_message_text(second)
        else:
            assert not session.wait_idle(timeout)
            assert now == timeout and len(calls()) == 1

    if timeout is None:
        race = make_session("race received")
        unsub = race.bus.on("pending_work", lambda _s: (unsub(), race.notify("ready", source="jobs"))[1])
        race.wait_idle(timeout=0.08)
        assert race.main.agent.last_text == "race received"
        return

    # Draining the last queued notification succeeds even if its turn exceeds timeout; remaining work stops it.
    for remaining in (False, True):
        faux.CALLS["test"].clear()
        clock = [0.0]

        def slow_reply(_ctx, *, _c=clock):
            _c[0] += 1
            return faux.reply("received")

        s = make_session(slow_reply, "should not run")
        monkeypatch.setattr(session_mod, "time", SimpleNamespace(monotonic=lambda _c=clock: _c[0]))
        if remaining:
            s.bus.on("pending_work", lambda _session: True)
        s.notify("job done", source="jobs")
        assert s.wait_idle(timeout=0.5) is (not remaining)
        assert len(calls()) == 1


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
        assert f'{tool_results(session)[0].details["job_id"]} [running]' in first
        assert "Tool results returned: 0" in first and "Final answer pending" in first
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


def test_long_child_notification_allows_query_followup_and_rejects_stale_handles(make_session):
    release = threading.Event()
    answer = "FIRST\n" + ("界" * 70 + "\n") * 300 + "END"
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
    assert all("FIRST" in text and "END" not in text for text in (note, result.text()))
    assert "showing the first" in result.text() and "Use read, grep, or shell tools" in result.text()
    assert 49 * 1024 < len(result.text().encode()) <= MAX_BYTES and len(result.text().splitlines()) <= MAX_LINES
    [record] = session.main.execution_context.outputs.directory.glob("*.log")
    assert str(record) == result.details["output_path"] and record.read_text() == answer
    out_path = result.details["output_path"]
    assert out_path in note and "Output file:" in note
    path = session.store.path
    session.shutdown()

    resumed = make_session(session=path)
    assert resumed.services["jobs"].get(job_id) is None
    hold = threading.Event()
    live = resumed.services["jobs"].start_callable("live", lambda _: hold.wait(10) and "second result")
    try:
        for tool_name in ("job_output", "job_kill"):
            stale = run_tool(resumed, "inspect stale job", tool_name, {"id": job_id})
            assert stale.is_error and job_id in stale.text()
        assert not live.signal.is_set()
        assert not run_tool(resumed, "inspect live job", "job_output", {"id": live.id}).is_error
        run_turn(resumed, "read the start", tool_reply("read", {"path": out_path, "limit": 1}), "done")
        assert "FIRST" in tool_results(resumed)[-1].text()
    finally:
        hold.set()
        live.done.wait(5)


@pytest.mark.parametrize("spill_fails", [False, True], ids=["pending-during-save", "fallback-on-error"])
def test_result_spill_delays_completion_and_falls_back_on_error(make_session, monkeypatch, spill_fails):
    session = make_session()
    answer = "first" + "x" * 2000 + "last"
    if spill_fails:
        def unavailable(*_args, **_kwargs):
            raise OSError("fixture output storage unavailable")

        monkeypatch.setattr(supervision, "save_output", unavailable)
        job = session.services["jobs"].start_callable("fixture", lambda _: answer)
        assert job.done.wait(5) and job.status == "completed"
        session.wait_idle(timeout=5)
        note = next(m.text() for m in session.main.messages if getattr(m, "kind", None) == "notification")
        assert answer in note and "Output file:" not in note
        assert job.error_details["phase"] == "background.output"
        return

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


@pytest.mark.parametrize("notify_fails", [False, True], ids=["holds-until-queued", "error-does-not-strand"])
def test_notification_delivery_holds_pending_until_queued_and_survives_notify_error(
    make_session, project, monkeypatch, python_command, notify_fails,
):
    session = make_session()
    jobs = session.services["jobs"]
    if notify_fails:
        def broken_notify(*_args, **_kwargs):
            raise RuntimeError("queue gone")

        monkeypatch.setattr(session, "notify", broken_notify)
        job = jobs.start_command("true", project)
        assert job.done.wait(5) and not pending_work(session)
        assert f"could not deliver the notification for {job.id}" in session.ui.text
        assert "queue gone" in session.ui.text
        return

    entered, release = threading.Event(), threading.Event()
    notify = session.notify

    def slow_notify(*args, **kwargs):
        entered.set()
        release.wait(5)
        notify(*args, **kwargs)

    monkeypatch.setattr(session, "notify", slow_notify)
    monkeypatch.setattr(supervision, "_PENDING_DEADLINE_GRACE", 0.25)
    started = time.monotonic()
    job = jobs.start_command(python_command("pass", shell=selected(session)), project, timeout=5)
    assert entered.wait(5)
    assert job.status == "completed" and pending_work(session)
    deadline, = session.bus.emit("pending_deadline", session)
    assert started + 5.25 <= deadline <= time.monotonic() + 5.25
    release.set()
    wait_until(lambda: not pending_work(session))
    assert not session.bus.emit("pending_deadline", session) and session.wakeups


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_stop_background_child_release_cleanup_and_guards(make_session, monkeypatch, cleanup_fails):
    session = make_session(persist=True)
    jobs = session.services["jobs"]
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
    faux.handler("test", lambda _ctx: faux.reply("checkpoint recorded"))
    started = session.tool("agent").execute({"prompt": "original assignment", "background": True}, context)
    agent_id, job_id = started.details["agent_id"], started.details["job_id"]
    job = jobs.get(job_id)
    try:
        assert cleanup_started.wait(5)
        run_turn(session, "interrupt the child", tool_reply("job_kill", {"id": job_id}), "waiting")
        pending = tool_results(session)[-1]
        assert not pending.is_error and job.signal.is_set() and not pending.details["resumable"]
        assert agent_id in pending.text() and "after" in pending.text()
        assert pending.details["agent_id"] == agent_id and pending.details["job_id"] == job_id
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
    assert not stopped.is_error and stopped.details["resumable"] and stopped.details["status"] == job.status == "killed"
    assert "history" in stopped.text() and "agent" in stopped.text()

    # Reusing the stopped child in background blocks stale-job kills and preserves IDs if stop fails.
    monkeypatch.setattr(session, "release_runtime", release_runtime)
    second_started, finish_second = threading.Event(), threading.Event()

    def resume(ctx):
        assert any(message.text() == "original assignment" for message in ctx.messages)
        second_started.set()
        assert finish_second.wait(5)
        return faux.reply("continued from checkpoint")

    faux.handler("test", resume)
    second = session.tool("agent").execute({"agent_id": agent_id, "prompt": "continue", "background": True}, context)
    second_job = jobs.get(second.details["job_id"])
    try:
        assert second_started.wait(5)
        stale_kill = session.tool("job_kill").execute({"id": job_id}, context)
        assert not stale_kill.is_error and not second_job.signal.is_set() and not stale_kill.details["resumable"]
        assert stale_kill.details["status"] == "killed" and agent_id in stale_kill.as_text()
        assert "another run" in stale_kill.as_text().lower()

        monkeypatch.setattr(jobs, "kill", lambda _job: (_ for _ in ()).throw(RuntimeError("stop request unavailable")))
        run_turn(session, "interrupt the run", tool_reply("job_kill", {"id": second_job.id}), "failed")
        failed = tool_results(session)[-1]
        assert failed.is_error and not second_job.signal.is_set() and not failed.details["resumable"]
        assert second_job.id in failed.text() and agent_id in failed.text() and "stop request unavailable" in failed.text()
    finally:
        finish_second.set()
        assert second_job.done.wait(5)
    assert "continued from checkpoint" in second_job.result


@pytest.mark.parametrize("cause", ["disabled", "setup_failed"])
def test_disabled_or_failed_background_capability_keeps_tools_foreground_only(make_session, monkeypatch, cause):
    if cause == "setup_failed":
        monkeypatch.setattr(background, "setup", lambda _api: (_ for _ in ()).throw(ValueError("background setup failed")))
        session = make_session("foreground result")
        assert "builtin:background" not in session.loaded_extensions
    else:
        session = make_session("foreground result", settings={"extensions": {"background": {"enabled": False}}})

    jobs = session.services["jobs"]
    assert not jobs.background_enabled
    assert session.tool("job_output") is None and session.tool("job_kill") is None and session.tool("job_list") is None
    assert session.commands.get("jobs") is None
    shell_tool = session.tool(selected(session).tool_name)
    assert "background" not in shell_tool.parameters["properties"]
    agent_tool = session.tool("agent")
    assert "background" not in agent_tool.parameters["properties"]
    assert "background=true" not in agent_tool.description

    ctx = ToolContext("agent-origin", session.cwd, threading.Event(), origin=session.main.origin)
    rejected = agent_tool.execute({"description": "private label", "prompt": "private prompt", "background": True}, ctx)
    assert rejected.is_error and "disabled" in rejected.as_text().lower()
    assert not jobs.jobs
    result = agent_tool.execute({"description": "private label", "prompt": "private prompt"}, ctx)
    assert not result.is_error and result.as_text() == "foreground result\n[agent_id: subagent-1]"
    assert not jobs.snapshot()


def test_job_tools_enforce_conversation_and_resource_boundaries(broker_session, project):
    session = broker_session(preset="read-only", approval="never")
    kill_tool = session.tool("job_kill")
    assert kill_tool is not None and not kill_tool.read_only and kill_tool.execution_scope == "broker"

    owner = session.main
    jobs = session.services["jobs"]
    release = threading.Event()
    job = jobs.start_callable("private work", lambda _signal: release.wait(5) and "private-job-result",
                              store=owner.origin.root, cwd=project)
    try:
        session.new_session()
        foreign = ToolContext("foreign-job", project, threading.Event(), origin=session.main.origin)
        for call in (
            session.tool("job_output").execute({"id": job.id}, foreign),
            session.tool("job_output").execute({"id": [job.id]}, foreign),
        ):
            assert call.is_error and "private work" not in call.as_text()
        stopped = session.tool("job_kill").execute({"id": job.id}, foreign)
        assert stopped.is_error and not job.signal.is_set()
        release.set()
        assert job.done.wait(5)
        owned_ctx = ToolContext("owned-job", project, threading.Event(), origin=owner.origin)
        output = session.tool("job_output").execute({"id": job.id}, owned_ctx)
        assert not output.is_error and "private-job-result" in output.as_text()
    finally:
        release.set()
        job.done.wait(5)

    held = threading.Event()
    # Start a live job owned by the active session so both read-only broker kill and symlink denial hit it.
    live = jobs.start_callable("owned output", lambda _s: held.wait(5) and "done", store=session.main.origin.root, cwd=project)
    try:
        killed = run_tool(session, "stop under read-only broker", "job_kill", {"id": live.id})
        assert not killed.is_error and live.signal.is_set()
    finally:
        held.set()
        assert live.done.wait(5)
    protected = project.parent / "output-secret.txt"
    protected.write_text("output-resource-canary")
    live.log, stream = session.main.execution_context.open_output(project, "owned-output")
    stream.close()
    live.log._path.unlink()
    live.log._path.symlink_to(protected)
    result = run_tool(session, "Read the owned background output", "job_output", {"id": live.id})
    assert result.is_error and "output-resource-canary" not in result.text()


def test_failed_background_sandbox_command_surfaces_structured_hint_in_notification_and_job_output(
    broker_session, project, monkeypatch,
):
    release = threading.Event()
    ui = RecordingUI()
    session = broker_session(ui=ui, preset="workspace-edit")
    flags = session.main.execution_context.resources.flags()
    boundary = {
        **session.main.execution_context.describe(),
        "backend": "seatbelt",
        "effective": {"file_tools": flags, "native_process": {**flags, "write_paths": [str(project.resolve())], "unrestricted": False}},
        "state": "established", "payload_started": True, "side_effects": "possible", "cleanup": "pending",
    }

    def fake_spawn(_command, _cwd, stdout=None, **_kwargs):
        if stdout is not None:
            stdout.write(b"bash: /tmp/blocked.txt: Operation not permitted\n")
        return SimpleNamespace(
            returncode=1, _virgo_boundary=boundary,
            poll=lambda: 1 if release.is_set() else None,
            wait=lambda timeout=None: (release.wait(timeout), 1)[1],
        )

    monkeypatch.setattr(supervision, "spawn", fake_spawn)
    shell = selected(session)
    run_turn(
        session, "write in background",
        tool_reply(shell.tool_name, {"command": "printf hi > /tmp/blocked.txt", "background": True}),
        "started",
    )
    assert not tool_results(session)[0].is_error
    release.set()
    assert ui.woken.wait(5)
    job = next(iter(session.services["jobs"].jobs.values()))
    assert job.done.wait(5)

    hint = job.boundary.get("hint")
    assert isinstance(hint, dict) and hint["code"] == "tmp_read_only" and hint["dimension"] == "write_paths"
    assert hint["message_key"] == "tools.output.sandbox_tmp_hint" and "$TMPDIR" in hint["message"]
    assert job.error_details["context"]["boundary"]["hint"] == hint

    faux.push("test", faux.reply(tools=[("job_output", {"id": job.id})]), faux.reply("inspected"))
    assert session.run_pending()
    job_notes = [
        str(m.get("content", "")) for m in calls()[-2]["messages"]
        if '<notification source="jobs">' in str(m.get("content", ""))
    ]
    assert job_notes and "Sandbox hint" in job_notes[-1] and "$TMPDIR" in job_notes[-1]

    output = tool_results(session)[-1]
    assert not output.is_error and len(output.text().encode("utf-8")) <= MAX_BYTES
    assert output.details["boundary"]["hint"] == hint
    assert output.details["error"]["error_id"] == job.error_details["error_id"]
    assert job.error_details["error_id"] in output.text()
    assert output.text().rstrip().endswith("Operation not permitted")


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
        assert "0 new bytes" in quiet.text() and "notification" in quiet.text() and str(job.log) in quiet.text()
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


def test_group_output_returns_finished_jobs_without_waiting_for_slow_first_job(make_session):
    session = make_session()
    jobs = session.services["jobs"]
    release = threading.Event()
    slow = jobs.start_callable("slow", lambda _: release.wait(10) and "slow output")
    ctx = ToolContext("wait", session.cwd, threading.Event(), origin=session.main.origin)
    query = session.tool("job_output")
    try:
        for bad_wait in (-1, True, float("nan"), float("inf")):
            assert run_tool(session, "bad wait", "job_output", {"id": slow.id, "wait": bad_wait}).is_error
        assert json.loads(query.execute({"id": [slow.id], "wait": 0.01}, ctx).as_text()) == {
            "completed": [], "wait_ended": "timeout", "pending": [{"job_id": slow.id, "status": "running"}]}
        fast = jobs.start_callable("fast", lambda _: "fast output")
        run_turn(session, "wait for either", tool_reply("job_output", {"id": [slow.id, fast.id], "wait": 3}), "done")
        result = next(r for r in reversed(tool_results(session)) if r.tool_name == "job_output")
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
    release, waiting = threading.Event(), threading.Event()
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
        assert not runner.is_alive() and not job.done.is_set()
        receipt = tool_results(session)[-1]
        assert "user_input" in receipt.text() and receipt.details["wait_ended"] == "user_input"
        if group:
            assert receipt.details["pending"] == [{"job_id": job.id, "status": "running"}]
        else:
            assert "Tool results returned" in receipt.text() and receipt.details["job_id"] == job.id
        assert not receipt.is_error
        assert sum(m.text() == "change focus" for m in session.main.messages if m.role == "user") == 1
    finally:
        release.set()
        runner.join(8)

    if not group and not before_wait:
        other = make_session()
        owner = other.main
        held_release = threading.Event()
        held_job = other.services["jobs"].start_callable("held", lambda _: held_release.wait(5) and "done")
        other.new_session()
        other.main.agent.steer(UserMessage("for the new conversation"))
        owner.agent.steer(UserMessage("job progress", kind="notification"))
        ctx = ToolContext("query", other.cwd, threading.Event(), origin=owner.origin)
        query = other.tool("job_output")
        try:
            resp = query.execute({"id": [held_job.id], "wait": 0.01}, ctx)
            assert json.loads(resp.as_text()) == {
                "completed": [], "wait_ended": "timeout", "pending": [{"job_id": held_job.id, "status": "running"}],
            }
            held_release.set()
            assert held_job.done.wait(3)
            owner.agent.steer(UserMessage("also arrived"))
            resp = query.execute({"id": [held_job.id], "wait": 1}, ctx)
            assert json.loads(resp.as_text())["completed"][0]["job_id"] == held_job.id
        finally:
            held_release.set()


@pytest.mark.parametrize(("launch", "expected_timeout"), [
    ({"background": True}, None),
    ({"background": True, "timeout": 1}, 1),
])
def test_shell_job_runtime_deadline(make_session, python_command, monkeypatch, launch, expected_timeout):
    monkeypatch.setattr("virgo.tools.bash.DEFAULT_TIMEOUT", 0.5)
    session = make_session()
    shell = selected(session)
    command = python_command("import time; time.sleep(60)", shell=shell)
    receipt = run_tool(session, "launch", shell.tool_name, {"command": command, **launch})
    assert not receipt.is_error and receipt.details["boundary"]["payload_started"] is True
    job_id = receipt.details["job_id"]
    result = run_tool(session, "observe deadline", "job_output", {"id": job_id, "wait": 3})
    if expected_timeout is None:
        assert result.details["status"] == "running"
        assert not run_tool(session, "stop", "job_kill", {"id": job_id}).is_error
    else:
        assert result.details["status"] == "failed"
        error = result.details["error"]
        assert error["code"] == "BACKGROUND_TIMEOUT" and error["context"]["timeout_seconds"] == expected_timeout


@pytest.mark.parametrize("grouped", [True, False])
def test_cancelled_output_wait_preserves_snapshot(make_session, python_command, grouped):
    session = make_session()
    shell = selected(session)
    command = python_command("import time; print('x' * 8500 + 'ready', flush=True); time.sleep(60)", shell=shell)
    launch = run_tool(session, "start", shell.tool_name, {"command": command, "background": True})
    jobs = session.services["jobs"]
    job = jobs.get(launch.details["job_id"])
    wait_until(lambda: "ready" in jobs.output(job))
    context = ToolContext("check", session.cwd, threading.Event(), origin=session.main.origin)
    if not grouped:
        assert "ready" in session.tool("job_output").execute({"id": job.id}, context).as_text()
    context.signal.set()
    result = session.tool("job_output").execute({"id": [job.id] if grouped else job.id, "wait": 5}, context)
    assert result.is_error and result.details["wait_ended"] == "cancelled" and result.details["cancelled"]
    if grouped:
        assert result.details["pending"] == [{"job_id": job.id, "status": "running", "output_path": str(job.log)}]
    else:
        assert result.content[0].text.rstrip().endswith("ready") and result.details["job_id"] == job.id
        assert len(result.as_text().encode()) <= MAX_BYTES
