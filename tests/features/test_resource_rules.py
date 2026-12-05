"""Exercise persistent resource grants through the session and the permission dialog."""
from __future__ import annotations

import json
import sqlite3

from virgo.harness.resource_rules import ResourceRules

from tests.support.execution import admit_inline, child_runtime
from tests.support.harness import RecordingUI, run_tool, tool_results


def test_always_allow_survives_restart_and_can_be_revoked_from_no_limit(broker_session, project, tmp_path):
    target = tmp_path / "external.txt"
    args = {"path": str(target), "content": "result"}
    first = broker_session(preset="read-only", ui=RecordingUI(["a"]))
    assert not run_tool(first, "Save result", "write", args).is_error
    assert target.read_text() == "result" and str(project) in first.ui.questions[0]

    # Different content on the same granted path succeeds across restarts without re-prompting.
    restored = broker_session(("write", {"path": str(target), "content": "updated-result"}), "done",
                              preset="read-only", first_prompt="Write the updated result")
    assert not tool_results(restored)[-1].is_error and target.read_text() == "updated-result" and not restored.ui.questions
    restored.prompt("/permissions no-limit")
    restored.prompt("/permissions grants")
    assert str(target.resolve()) in restored.ui.lines[-1] and "read-only" in restored.ui.lines[-1]
    restored.prompt(f"/permissions revoke {restored.ui.lines[-1].split()[0]}")
    assert not ResourceRules(first.paths.private).list(str(project))
    later = broker_session(preset="read-only", ui=RecordingUI(["n"]))
    assert run_tool(later, "Save result", "write", args).is_error and len(later.ui.questions) == 1


def test_saved_resource_scope_reuses_across_commands_and_isolates_projects_and_modes(
    broker_session, project, tmp_path,
):
    directory = tmp_path / "testdata"
    directory.mkdir()
    session = broker_session(preset="read-only", ui=RecordingUI(["a", "y"]))
    scan = {"path": str(directory), "pattern": "*"}
    target = directory / "note.txt"
    assert not run_tool(session, "Read dir", "glob", scan).is_error
    assert not run_tool(session, "Write note", "write", {"path": str(target), "content": "note"}).is_error
    for tool, args in (("glob", {**scan, "pattern": "*.txt"}), ("read", {"path": str(target)})):
        assert not run_tool(session, "Reuse dir", tool, args).is_error
    assert len(session.ui.questions) == 2

    with child_runtime(session, "worker", parent=session.main, approval_policy="never") as child:
        assert admit_inline(session, "glob", scan, runtime=child).details["boundary"]["reason"] == "approval_disabled"
    other = tmp_path / "other"
    other.mkdir()
    assert run_tool(broker_session(cwd=other, preset="read-only"), "Other proj", "glob", scan).is_error
    session.prompt("/permissions workspace-edit")
    assert run_tool(session, "New mode", "glob", scan).is_error


def test_project_settings_cannot_supply_user_grants(broker_session, project, tmp_path):
    resource = tmp_path / "external.txt"
    resource.write_text("data")
    directory = project / ".virgo"
    directory.mkdir()
    (directory / "settings.json").write_text(json.dumps({"resourceGrants": ["allow"]}))
    ResourceRules(directory).allow(str(project), "read-only", [("read_paths", str(resource.resolve()))])
    session = broker_session(preset="read-only")
    assert run_tool(session, "Read outside", "read", {"path": str(resource)}).is_error and len(session.ui.questions) == 1


def test_read_only_broker_output_leaves_the_project_untouched(broker_session, project):
    session = broker_session(preset="read-only")
    context = session.main.execution_context
    original = list(project.iterdir())
    record, stream = context.open_output(project, "shell")
    with stream:
        stream.write(b"result")
    assert list(project.iterdir()) == original and record._path.is_relative_to(session.paths.user)
    assert context.outputs.read(record, limit=3, tail=True)[:2] == (b"ult", 6)


def test_resource_rules_cache_validation_and_db_guards(broker_session, tmp_path, monkeypatch):
    rules = ResourceRules(tmp_path)
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    rules.allow("/proj", "read-only", [("read_paths", str(allowed_dir.resolve()))])

    connects, real_connect = [0], sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: (connects.__setitem__(0, connects[0] + 1) or real_connect(*a, **kw)))
    expected = [("read_paths", str(allowed_dir.resolve()))]
    assert rules.match("/proj", "read-only") == rules.match("/proj", "read-only") == expected and connects[0] == 1

    rules.allow("/proj", "read-only", [("external_tool", "publish:fingerprint")])
    assert ("external_tool", "publish:fingerprint") in rules.match("/proj", "read-only")
    for row_id, _mode, kind, _target in rules.list("/proj"):
        if kind == "external_tool":
            assert rules.revoke("/proj", row_id)
    assert ("external_tool", "publish:fingerprint") not in rules.match("/proj", "read-only")

    # Legacy/retired rows, relative paths, and targets that turned into symlinks are ignored on match and allow.
    session = broker_session(preset="read-only")
    project, proj_rules = str(session.cwd), ResourceRules(session.paths.private)
    rows = [
        (project, "read-only", "network_allowed", "true"),
        (project, "read-only", "read_paths", "relative/path"),
    ]
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    symlink = tmp_path / "alias.txt"
    try:
        symlink.symlink_to(outside)
    except OSError:
        pass
    else:
        rows.insert(1, (project, "read-only", "read_paths", str(symlink)))
    with proj_rules.database(create=True) as db:
        db.executemany(
            "INSERT INTO resource_grants (project, mode, resource, target) VALUES (?, ?, ?, ?)",
            rows,
        )
    assert proj_rules.match(project, "read-only") == []
    proj_rules.allow(project, "read-only", [("unsandboxed", "echo ok"), ("network_allowed", "false")])
    assert [(k, t) for _, _, k, t in proj_rules.list(project)] == [(k, t) for _, _, k, t in rows]
