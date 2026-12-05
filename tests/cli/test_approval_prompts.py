"""Approval question bodies and the plain console's input hints."""
from __future__ import annotations

import json
import threading

import pytest

from virgo.agent.types import AgentTool, ToolCallEvent, ToolContext
from virgo.cli.console import ConsoleBroker, TerminalUI
from virgo.i18n import Translator

from tests.support.harness import run_turn, tool_reply
from tests.support.shell import invoke


@pytest.mark.parametrize("language,read,write", [
    ("en", "Read access: ", "Write access: "),
    ("zh-CN", "读取权限：", "写入权限："),
])
def test_grants_precede_details_with_distinct_project(broker_session, project, language, read, write):
    session = broker_session(preset="read-only", settings={"language": language})
    cwd = project / "subdir"
    cwd.mkdir()
    outside = (project.parent / "outside").resolve()
    target = (cwd / "résultat.txt").resolve()
    for tool, args, grant, reason in (
        ("read", {"path": str(outside)}, f"{read}{outside}", f"Sandbox read is outside the permitted filesystem scope: {outside}"),
        ("write", {"path": "résultat.txt", "content": "结果"}, f"{write}{target}", f"No write grant for {target}"),
    ):
        event = ToolCallEvent("call", tool, args, session.tool(tool), "main", cwd, threading.Event(), session.main.origin)
        assert session._before_tool(event) is None
        assert session._before_tool_execute(event).details["boundary"]["reason"] == "user_declined"
        operation = f"{tool} {json.dumps(args, ensure_ascii=False)}"
        assert session.ui.questions[-1].splitlines() == [
            grant, session.t("ui.approval.operation", operation=operation),
            session.t("ui.approval.reason", reason=reason), session.t("ui.approval.cwd", cwd=cwd.resolve()),
            session.t("ui.approval.project", project=project.resolve()),
        ]


def test_unknown_grant_displays_its_kind_and_target(broker_session):
    session = broker_session()
    ctx = ToolContext("request", session.cwd, threading.Event(), origin=session.main.origin)
    session.services["execution"].sandbox._confirm(
        ctx, session.main.execution_context, (("other_kind", "other target"),), "Requested access",
    )
    first = session.ui.questions[0].splitlines()[0]
    assert "other_kind" in first and "other target" in first


@pytest.mark.parametrize("language,scope", [("en", "may modify host state."), ("zh-CN", "可能修改主机状态。")])
def test_external_tool_question_ends_with_host_scope(broker_session, language, scope):
    session = broker_session(settings={"language": language})
    session.register_tool(AgentTool("publish", "External write", {"type": "object"}, lambda *_: "done"),
                          roles=("main",), owner="test")
    run_turn(session, "Request external tool", tool_reply("publish", {}), "done", reset=True)
    question, = session.ui.questions
    assert question.endswith(scope)


@pytest.mark.parametrize("language,hint", [
    ("en", "Allow for this session [y] / Deny [n] / Always allow for project [a]"),
    ("zh-CN", "本次会话允许 [y] / 拒绝 [n] / 此项目始终允许 [a]"),
])
def test_plain_resource_approval_adds_one_localized_hint(monkeypatch, language, hint):
    broker = ConsoleBroker()
    ui = TerminalUI(broker)
    ui.set_translator(Translator(language))
    prompts = []
    monkeypatch.setattr(broker, "read_value", lambda question, write: prompts.append(question) or "a")
    for question in ("Grant access?", f"Grant access?\n{hint}"):
        assert ui.confirm(question) == "a"
        assert prompts[-1].rstrip().endswith(hint)
        assert prompts[-1].count(hint) == 1


@pytest.mark.parametrize("language", ["en", "zh-CN"])
@pytest.mark.parametrize("command,ending", [
    ("git reset --hard", "Approve executing this command once?"),
    ("echo ready", "switch permanently with /permissions no-limit.)"),
])
def test_plain_single_operation_has_one_stdin_hint(broker_session, monkeypatch, language, command, ending):
    broker = ConsoleBroker()
    session = broker_session(ui=TerminalUI(broker), settings={"language": language})
    prompts = []
    monkeypatch.setattr(broker, "read_value", lambda question, write: prompts.append(question) or "n")
    assert invoke(session, command).is_error
    prompt, = prompts
    if language == "zh-CN":
        ending = "允许执行这一次命令吗？" if command.startswith("git") else "可用 /permissions no-limit 永久切换。）"
    assert prompt.endswith(ending + " [y/N] ")
    assert prompt.lower().count("[y/n]") == 1


@pytest.mark.parametrize("language", ["en", "zh-CN"])
@pytest.mark.parametrize("high_risk", [False, True])
def test_plain_unsandboxed_command_asks_once(broker_session, monkeypatch, language, high_risk):
    broker = ConsoleBroker()
    session = broker_session(ui=TerminalUI(broker), preset="read-only", settings={"language": language})
    prompts = []
    monkeypatch.setattr(broker, "read_value", lambda question, write: prompts.append(question) or "n")
    command = "git reset --hard" if high_risk else "echo ready"
    result = invoke(session, command, unsandboxed=True)
    assert result.is_error and result.details["boundary"]["reason"] == "user_declined"
    prompt, = prompts
    assert prompt.endswith(" [y/N] ") and prompt.lower().count("[y/n]") == 1
    assert all(text in prompt for text in (command, str(session.cwd.resolve()), "No-Limit", "Read-Only", "/permissions no-limit"))
    assert (("High-risk" if language == "en" else "高风险") in prompt) == high_risk
