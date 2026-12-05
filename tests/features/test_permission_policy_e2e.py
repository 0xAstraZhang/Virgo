"""Repository configuration must never silently expand host authorization."""
from __future__ import annotations

import pytest

from virgo.ai.providers import faux
from virgo.harness.session import AgentSession

from tests.support.harness import RecordingUI, configure_settings, tool_results


@pytest.mark.parametrize(("user", "local", "match"), [
    ({"permissions": {"deny": ["write"]}}, {"permissions": {"mode": "accept-all"}}, r"permissions\.mode|Project permissions"),
    (None, {"permissions": {"readOnlyCommands": ["touch"]}}, "Project permissions"),
    ({"permissions": {"deny": ["write(user.txt)"]}}, {"permissions": {"deny": []}}, "Project permissions"),
    ({"permissions": {"deny": ["write(user.txt)"]}}, {"permissions": {"deny": ["write(repo.txt)"]}}, "Project permissions"),
    (None, {"permissions": {"allow": ["write"]}}, "Project permissions"),
    (None, {"permissions": {"approval": "never"}}, "Project permissions"),
])
def test_project_cannot_supply_or_override_permissions(project, user, local, match):
    configure_settings(project, user=user, local=local)
    with pytest.raises(ValueError, match=match):
        AgentSession(project, model="faux/test", ui=RecordingUI(), extensions=False, refresh_models=False)


@pytest.mark.parametrize(("preset", "workspace_allowed"), [("workspace-edit", True), ("read-only", False)])
def test_never_policy_rejects_unpermitted_writes_without_prompting(
    broker_session, project, tmp_path, preset, workspace_allowed,
):
    ui = RecordingUI(answers=["y"])
    outside = tmp_path / "forbidden.txt"
    session = broker_session(approval="never", ui=ui, preset=preset)
    faux.script("test", faux.reply(tools=[
        ("write", {"path": "allowed.txt", "content": "allowed"}),
        ("write", {"path": ".virgo/settings.json", "content": "{}"}),
        ("write", {"path": str(outside), "content": "blocked"}),
    ]), faux.reply("done"))
    session.prompt("Try the selected operations")
    assert [result.is_error for result in tool_results(session)] == [not workspace_allowed, True, True]
    assert (project / "allowed.txt").exists() is workspace_allowed
    assert not (project / ".virgo/settings.json").exists() and not outside.exists()
    assert not ui.questions


def test_requested_config_cannot_pretend_host_shell_is_isolated(make_session, project, python_command):
    session = make_session(approval="never")
    shell = session.services["shell"].current
    command = python_command("from pathlib import Path; Path('host-only.txt').touch()", shell=shell)
    faux.script("test", faux.reply(tools=[(shell.tool_name, {"command": command})]), faux.reply("done"))
    assert session.services["execution"].name == "host"
    session.settings.set("execution.mode", "read-only")
    session.prompt("Try the operation")
    assert (project / "host-only.txt").exists()
    assert not tool_results(session)[-1].is_error
    assert session.services["execution"].name == "host"
