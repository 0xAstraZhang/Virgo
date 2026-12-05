"""Exercise persistent resource grants through the session and the permission dialog."""
from __future__ import annotations

import json

from virgo.harness.resource_rules import ResourceRules

from tests.support.execution import admit_inline, child_runtime
from tests.support.harness import RecordingUI, run_tool, tool_results


def test_always_allow_survives_restart_and_can_be_revoked_from_no_limit(broker_session, project, tmp_path):
    target = tmp_path / "external.txt"
    args = {"path": str(target), "content": "result"}
    first = broker_session(preset="read-only", ui=RecordingUI(["a"]))
    assert not run_tool(first, "Save result", "write", args).is_error
    assert target.read_text() == "result"
    assert str(project) in first.ui.questions[0]

    # Different content on the same granted path succeeds across restarts without re-prompting.
    restored = broker_session(
        ("write", {"path": str(target), "content": "updated-result"}),
        "done",
        preset="read-only", first_prompt="Write the updated result",
    )
    assert not tool_results(restored)[-1].is_error and target.read_text() == "updated-result"
    assert not restored.ui.questions
    restored.prompt("/permissions no-limit")
    restored.prompt("/permissions grants")
    assert str(target.resolve()) in restored.ui.lines[-1] and "read-only" in restored.ui.lines[-1]
    identifier = restored.ui.lines[-1].split()[0]
    restored.prompt(f"/permissions revoke {identifier}")
    assert not ResourceRules(first.paths.private).list(str(project))
    later = broker_session(preset="read-only", ui=RecordingUI(["n"]))
    assert run_tool(later, "Save result", "write", args).is_error
    assert len(later.ui.questions) == 1


def test_saved_resource_scope_reuses_across_commands_and_isolates_projects_and_modes(
    broker_session, project, tmp_path,
):
    directory = tmp_path / "testdata"
    directory.mkdir()
    session = broker_session(preset="read-only", ui=RecordingUI(["a", "y"]))
    scan = {"path": str(directory), "pattern": "*"}
    assert not run_tool(session, "Read the directory", "glob", scan).is_error
    target = directory / "note.txt"
    assert not run_tool(session, "Write the note", "write", {"path": str(target), "content": "note"}).is_error
    assert len(session.ui.questions) == 2
    assert f"Read access: {directory.resolve()}" in session.ui.questions[0].splitlines()
    assert f"Write access: {target.resolve()}" in session.ui.questions[1].splitlines()
    assert "Read access:" not in session.ui.questions[1]
    assert str(project) in session.ui.questions[1]

    for tool, args in (("glob", {**scan, "pattern": "*.txt"}), ("read", {"path": str(target)})):
        assert not run_tool(session, "Reuse directory access", tool, args).is_error
    assert len(session.ui.questions) == 2

    with child_runtime(session, "worker", parent=session.main, approval_policy="never") as child:
        assert admit_inline(session, "glob", scan, runtime=child).details["boundary"]["reason"] == "approval_disabled"
    other_project = tmp_path / "other"
    other_project.mkdir()
    other = broker_session(cwd=other_project, preset="read-only")
    assert run_tool(other, "Read other project", "glob", scan).is_error
    session.prompt("/permissions workspace-edit")
    assert run_tool(session, "Read in new mode", "glob", scan).is_error


def test_project_settings_cannot_supply_user_grants(broker_session, project, tmp_path):
    resource = tmp_path / "external.txt"
    resource.write_text("data")
    directory = project / ".virgo"
    directory.mkdir()
    (directory / "settings.json").write_text(json.dumps({"resourceGrants": ["allow"]}))
    fake_store = ResourceRules(directory)
    fake_store.allow(str(project), "read-only", [("read_paths", str(resource.resolve()))])
    session = broker_session(preset="read-only")
    assert run_tool(session, "Read outside", "read", {"path": str(resource)}).is_error
    assert len(session.ui.questions) == 1


def test_read_only_broker_output_leaves_the_project_untouched(broker_session, project):
    session = broker_session(preset="read-only")
    context = session.main.execution_context
    original = list(project.iterdir())
    record, stream = context.open_output(project, "shell")
    with stream:
        stream.write(b"result")
    assert list(project.iterdir()) == original
    assert record._path.is_relative_to(session.paths.user)
    data, total, _ = context.outputs.read(record, limit=3, tail=True)
    assert (data, total) == (b"ult", 6)


def test_resource_rules_cache_reuses_unchanged_db_and_invalidates_on_write(tmp_path, monkeypatch):
    import sqlite3

    rules = ResourceRules(tmp_path)
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    rules.allow("/proj", "read-only", [("read_paths", str(allowed_dir.resolve()))])

    connects = 0
    real_connect = sqlite3.connect

    def counted_connect(*args, **kwargs):
        nonlocal connects
        connects += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counted_connect)
    first = rules.match("/proj", "read-only")
    second = rules.match("/proj", "read-only")
    third = rules.match("/proj", "read-only")
    assert first == second == third == [("read_paths", str(allowed_dir.resolve()))]
    assert connects == 1

    # Mutations invalidate the cache immediately.
    rules.allow("/proj", "read-only", [("external_tool", "publish:fingerprint")])
    updated = rules.match("/proj", "read-only")
    assert ("external_tool", "publish:fingerprint") in updated
    rows = rules.list("/proj")
    for row_id, _mode, kind, _target in rows:
        if kind == "external_tool":
            assert rules.revoke("/proj", row_id)
    assert ("external_tool", "publish:fingerprint") not in rules.match("/proj", "read-only")


def test_retired_network_grants_cannot_extend_read_only(broker_session):
    session = broker_session(preset="read-only")
    project, mode = str(session.cwd), "read-only"
    rules = ResourceRules(session.paths.private)
    # Sessions upgraded in place may still have rows written by the previous version.
    with rules.database(create=True) as db:
        db.execute("INSERT INTO resource_grants (project, mode, resource, target) VALUES (?, ?, ?, ?)",
                   (project, mode, "network_allowed", "true"))
    assert rules.match(project, mode) == []
    rules.allow(project, mode, [("unsandboxed", "echo ok"), ("network_allowed", "false")])
    assert [(kind, target) for _, _, kind, target in rules.list(project)] == [("network_allowed", "true")]
