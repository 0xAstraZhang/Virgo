"""Recovery through real prompts, background accounting and session commands.

Failures: a late background save loses its owning runtime after switching;
partial or missing JSONL hides in-memory history from /sessions; reopening
restarts models/writes or loses pending input; cached main and child models
disagree; trash leaves a cached path that can resurrect the conversation.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from virgo.agent import ToolContext
from virgo.ai.providers import faux
from virgo.harness.store import SessionSaveError, SessionStore

from tests.support.harness import calls
from tests.support.persistence import fail_session_write


def test_late_background_save_failure_cannot_be_bypassed(make_session, monkeypatch):
    s = make_session("original answer", "healthy answer", persist=True, first_prompt="original question")
    original = s.main
    path = s.store.path
    entered, release = threading.Event(), threading.Event()

    def delayed(*_args):
        entered.set()
        assert release.wait(5)
        return faux.reply("background result")

    faux.script("helper", delayed)
    job = s.services["jobs"].start_callable(
        "background accounting",
        lambda signal: s.complete("background", "", "work", model=s.resolve("faux/helper"),
                                  signal=signal, accounting_store=original.store).text(),
    )
    try:
        assert entered.wait(5)
        assert not s.wakeups and original.store.save_error is None
        s.prompt("/new")
        healthy = s.main
        with fail_session_write(monkeypatch, path):
            release.set()
            assert job.done.wait(5)
        saved = path.read_bytes()
        assert original.store.save_error is not None
        s.prompt("healthy question")
        assert healthy.agent.last_text == "healthy answer"
        s.open_session(path)
        assert s.main is original
        assert s.store.custom("model_call")[-1]["purpose"] == "background"
        count = len(calls())
        s.prompt("unprocessed input")
        s.open_session(healthy.store.path)
        s.open_session(path)
        assert s.wakeups[-1].text() == "unprocessed input"
        notices = [message for message in s.wakeups if message.kind == "notification"]
        assert len(notices) == 1 and "Background job" in notices[0].text()
        assert not healthy.wakeups  # The late result belongs to the failed original task.
        assert not s.run_pending() and len(calls()) == count
        assert path.read_bytes() == saved
    finally:
        release.set()


@pytest.mark.parametrize("partial", [False, True])
def test_sessions_command_reopens_unsaved_history(make_session, monkeypatch, partial):
    s = make_session("unsaved answer", persist=True)
    original, path = s.main, s.store.path
    with fail_session_write(monkeypatch, path, failure="partial" if partial else "write",
                            containing="unsaved answer" if partial else ""):
        s.prompt("unsaved question")
    saved = path.read_bytes()
    s.prompt("pending input")
    pending = list(s.wakeups)
    s.prompt("/new")
    rows = SessionStore.list(s.paths.sessions)
    assert [row["path"] for row in rows] == ([path] if partial else [])
    if partial:
        assert rows[0]["messages"] < len(original.messages)
    s.ui.lines.clear()
    s.prompt("/sessions")
    assert path.parent.name in s.ui.text
    s.prompt("/sessions 1")
    assert s.main is original and list(s.wakeups) == pending
    if partial:
        assert any(message.text() == "unsaved answer" for message in s.main.messages)
    count = len(calls())
    s.prompt("must stay paused")
    assert len(calls()) == count and path.read_bytes() == saved


def test_restored_runtime_uses_selected_model_for_wakeups_and_children(make_session):
    s = make_session("M1 answer", persist=True, first_prompt="original question")
    original, path = s.main, s.store.path
    s.notify("queued for M2")
    s.prompt("/new")
    s.prompt("/model faux/changed")
    faux.script("changed", faux.reply(tools=[("agent", {"prompt": "child", "description": "child"})]),
                faux.reply("M2 child"), faux.reply("M2 final"))
    s.open_session(path)
    s.prompt("/model")
    assert "faux/changed" in s.ui.text
    assert s.main is original and s.run_pending()
    assert s.main.agent.last_text == "M2 final"
    assert len(calls()) == 1 and len(calls("changed")) == 3


def test_trash_removes_retained_session_from_recovery(make_session, monkeypatch, trash):
    s = make_session("saved answer", persist=True, first_prompt="saved question")
    path = s.store.path
    with fail_session_write(monkeypatch, path, failure="partial"):
        s.prompt("unsaved question")
    s.prompt("/new")
    s.trash_session(path)
    s.ui.lines.clear()
    s.prompt("/sessions")
    assert path.name not in s.ui.text
    with pytest.raises(FileNotFoundError):
        s.open_session(path)


@pytest.mark.parametrize("anchored", [False, True])
def test_direct_store_append_reports_original_failure(project, tmp_path, anchored):
    # A directory in place of a journal makes the real file open fail on every platform.
    store = SessionStore(tmp_path, project)
    failures = []
    store.register_failure_handler(listener=failures.append)
    with pytest.raises(SessionSaveError) as raised:
        if anchored:
            store.append_on_branch(None, "custom", kind="test")
        else:
            store.append("custom", kind="test")
    assert failures == [raised.value]


def test_approval_and_background_open_failure_finish_and_report_once(broker_session, monkeypatch):
    import builtins

    session = broker_session("background answer", persist=True)
    origin = session.main.origin
    writing = threading.Event()
    auditing = threading.Event()
    root_lock = origin.root.lock
    cause = OSError("accounting disk unavailable")

    class BoundedBranchLock:
        def __enter__(self):
            if not root_lock.acquire(timeout=3):
                raise TimeoutError("approval holds session state while waiting for the accounting branch")

        def __exit__(self, *_):
            root_lock.release()

    original_open = builtins.open

    class FailOnModelCall:
        def __init__(self, target, mode, *args, **kwargs):
            self.file = original_open(target, mode, *args, **kwargs)

        def __enter__(self):
            return self

        def __getattr__(self, name):
            return getattr(self.file, name)

        def write(self, data):
            if b'"model_call"' in data:
                writing.set()
                assert auditing.wait(5)
                raise cause
            return self.file.write(data)

        def __exit__(self, *args):
            self.file.close()

    def open_file(target, mode="r", *args, **kwargs):
        if target == session.store.path and mode == "a+b":
            return FailOnModelCall(target, mode, *args, **kwargs)
        return original_open(target, mode, *args, **kwargs)

    append = origin.root.append

    def observe_audit(*args, **kwargs):
        if kwargs.get("kind") == "permission_request":
            auditing.set()
        return append(*args, **kwargs)

    notices = []
    monkeypatch.setattr(origin.root, "lock", BoundedBranchLock())
    monkeypatch.setattr(origin.root, "append", observe_audit)
    monkeypatch.setattr(builtins, "open", open_file)
    monkeypatch.setattr(session.ui, "save_failed", lambda *args: notices.append(args))
    session.ui.answers.append("y")
    context = ToolContext("permission", session.cwd, threading.Event(), origin=origin)
    target = session.cwd.parent / "outside"
    execution = session.services["execution"]
    with ThreadPoolExecutor(max_workers=2) as workers:
        accounting = workers.submit(session.complete, "background", "", "work",
                                    model=session.main.model, accounting_store=origin.root)
        assert writing.wait(5), accounting.exception(timeout=1)
        approval = workers.submit(execution.resource_tool.execute,
                                  {"tool": "write", "permissions": {"write_paths": [str(target)]}, "reason": "save"}, context)
        assert auditing.wait(5)
        for operation in [approval, accounting]:
            with pytest.raises(SessionSaveError) as failed:
                operation.result(timeout=8)
            assert failed.value.cause is cause
    assert len(notices) == 1
    assert str(cause) in notices[0][2]
    assert session.store.save_error.cause is cause
    assert not execution.for_context(context).policy.allows(target, "write")
    assert origin.root.anchor == approval.exception().entry["id"]
    assert approval.exception().entry["parent_id"] == accounting.exception().entry["id"]
