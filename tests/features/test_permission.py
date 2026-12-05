"""Explicit authorization checks retain workspace, search symlink, TOCTOU, and external-tool boundaries."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from virgo.agent.types import AgentTool, Block, ToolResult
from virgo.ai.providers import faux

from tests.support.harness import RecordingUI, run_tool, tool_call_event, tool_results


def test_workspace_writes_execute_without_asking_while_virgo_dir_prompts(broker_session, project):
    ui = RecordingUI(answers=["n"])
    session = broker_session(
        faux.reply(tools=[
            ("write", {"path": "a.txt", "content": "1"}),
            ("write", {"path": "b.txt", "content": "2"}),
            ("write", {"path": ".virgo/settings.json", "content": "{}"}),
        ]),
        "done", ui=ui, first_prompt="create the files",
    )
    assert (project / "a.txt").read_text() == "1"
    assert (project / "b.txt").read_text() == "2"
    assert not (project / ".virgo/settings.json").exists()
    assert [result.is_error for result in tool_results(session)] == [False, False, True]
    assert len(ui.questions) == 1 and ".virgo" in ui.questions[0]
    assert not session.store.custom("permission_decision")
    assert not session.store.custom("model_call") or all(
        row["purpose"] != "permission" for row in session.store.custom("model_call")
    )


def test_execution_rechecks_mode_arguments_and_symlink_boundary(broker_session, tmp_path):
    session = broker_session()
    manager = session.services["execution"]
    event = tool_call_event(session, "write", {"path": "new/file", "content": "x"})
    assert session._before_tool(event) is None
    assert session._before_tool_execute(event) is None
    manager.select_mode("read-only")
    assert isinstance(session._before_tool_execute(event), Block)
    manager.select_mode("workspace-edit")
    assert session._before_tool(event) is None
    (session.cwd / "new").symlink_to(tmp_path, target_is_directory=True)
    assert isinstance(session._before_tool_execute(event), Block)
    (session.cwd / "new").unlink()
    assert session._before_tool(event) is None
    outside = tmp_path / "external"
    event.args["path"] = ("//" + str(outside).lstrip("/")) if os.name == "posix" else str(outside)
    assert isinstance(session._before_tool_execute(event), Block)
    if os.name == "posix":
        assert session.main.execution_context.policy.denied(
            Path("//" + str(session.paths.private / "auth.json").lstrip("/")), "read",
        )


def test_search_tools_exclude_external_symlinks_without_prompting(broker_session, tmp_path):
    session = broker_session()
    (session.cwd / ".venv").mkdir()
    (session.cwd / "src" / "pkg").mkdir(parents=True)
    outside_file = tmp_path / "outside"
    outside_file.write_text("value OUTSIDE_SECRET")
    outside_dir = tmp_path / "outside-directory"
    outside_dir.mkdir()
    (outside_dir / "hidden.py").write_text("value OUTSIDE_SECRET")

    (session.cwd / ".venv" / "python").symlink_to(outside_file)
    (session.cwd / "secret.txt").symlink_to(outside_file)
    (session.cwd / "src" / "link.py").symlink_to(outside_file)
    (session.cwd / "linked-directory").symlink_to(outside_dir, target_is_directory=True)
    (session.cwd / "src" / "pkg" / "inside.py").write_text("value = 1")

    faux.script("test", faux.reply(tools=[
        ("glob", {"pattern": "**/*.py"}),
        ("grep", {"pattern": "OUTSIDE_SECRET"}),
        ("grep", {"pattern": "value", "glob": "src/**/*.py"}),
        ("glob", {"pattern": "src/pkg/*.py"}),
        ("grep", {"pattern": "value", "glob": "src/*/*.py"}),
    ]), faux.reply("done"))
    session.prompt("Search without following outside aliases")
    results = tool_results(session)
    assert all(not result.is_error for result in results)
    assert results[0].text().splitlines() == ["src/pkg/inside.py"]
    assert "linked-directory" not in results[0].text()
    assert results[1].text() == "(no matches)"
    assert results[2].text().splitlines() == ["src/pkg/inside.py:1:value = 1"]
    assert results[3].text().splitlines() == ["src/pkg/inside.py"]
    assert "value = 1" in results[4].text()
    assert "OUTSIDE_SECRET" not in repr(results)
    assert not session.ui.questions


@pytest.mark.parametrize(("mode", "read_only", "answer", "allowed"), [
    ("workspace-edit", True, None, True),
    ("no-limit", False, None, True),
    ("workspace-edit", False, "y", True),
    ("workspace-edit", False, "n", False),
])
def test_external_tool_admission_respects_mode_and_side_effect(
    make_session, broker_session, mode, read_only, answer, allowed,
):
    ui = RecordingUI(answers=[answer] if answer is not None else None)
    session = (
        make_session(ui=ui, settings={"execution": {"mode": "no-limit"}})
        if mode == "no-limit"
        else broker_session(ui=ui, preset=mode)
    )
    executed = []
    tool = AgentTool(
        "external_op", "External extension operation",
        {"type": "object", "properties": {}, "additionalProperties": False},
        lambda _args, _ctx: (executed.append(1) or ToolResult.text("done")),
        side_effect="read" if read_only else "write",
    )
    session.register_tool(tool, roles=("main",), owner="test")
    result = run_tool(session, "Invoke external tool", "external_op", {})
    if not allowed:
        assert result.is_error and "not approved" in result.text() and executed == []
        return
    assert not result.is_error and result.text() == "done" and len(executed) == 1
    if answer is None:
        assert not ui.questions
    else:
        # Subsequent call in the same session reuses the session grant without re-prompting.
        second = run_tool(session, "Invoke external tool again", "external_op", {})
        assert not second.is_error and second.text() == "done" and len(executed) == 2
        assert len(ui.questions) == 1 and "External tool" in ui.questions[0]
