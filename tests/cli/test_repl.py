"""Plain REPL scheduling, driven in-process through a scripted line source."""

from __future__ import annotations

import threading

from virgo.agent.types import AgentTool
from virgo.cli import repl

from tests.support.harness import ReplUI, ScriptedBroker, calls, tool_reply, wait_until


def test_text_typed_while_a_command_runs_becomes_the_next_prompt(make_session, monkeypatch):
    monkeypatch.setattr(repl, "_setup_readline", lambda *args: None)
    ui, broker = ReplUI(), ScriptedBroker()
    session = make_session("answer", ui=ui)
    started, release = threading.Event(), threading.Event()
    session.commands.register("slow", lambda s, args: (started.set(), release.wait(5)))
    runner = threading.Thread(target=repl.run_repl, args=(session, ui, broker), daemon=True)
    runner.start()

    broker.push("line", "/slow")  # e.g. a long /compact: the worker is busy, but no agent run is active
    assert started.wait(5)
    broker.push("line", "what is up")
    release.set()
    # It used to be placed in the agent's steering queue, which only a run drains: never answered.
    # /exit aborts active work, so wait for the deferred prompt's reply before exiting.
    wait_until(lambda: session.main.agent.last_text == "answer")
    broker.push("line", "/exit")
    runner.join(5)

    assert not runner.is_alive()
    assert calls()[0]["messages"][-1]["content"] == "what is up"
    assert session.main.agent.last_text == "answer" and session.main.agent.drain_queues() == []
    assert "[steering message queued]" not in ui.text


def test_welcome_shows_effective_effort(make_session, monkeypatch):
    monkeypatch.setattr(repl, "_setup_readline", lambda *_: None)
    ui, broker = ReplUI(), ScriptedBroker()
    session = make_session(ui=ui, settings={"effort": "medium"})
    session.set_model("deepseek/deepseek-flash")
    broker.push("line", "/exit")
    repl.run_repl(session, ui, broker)
    assert "effort medium→high" in ui.text


def test_repl_steers_double_slash_prompt_and_defers_command_while_busy(make_session, monkeypatch):
    monkeypatch.setattr(repl, "_setup_readline", lambda *args: None)
    ui, broker = ReplUI(), ScriptedBroker()
    entered, release = threading.Event(), threading.Event()
    session = make_session(tool_reply("gate", {}), "steered reply", ui=ui)

    def gate(_args, _ctx):
        entered.set()
        assert release.wait(5)
        return "gate-open"

    session.register_tool(AgentTool("gate", "Gate", {"type": "object"}, gate), roles=("main",), owner="test")
    runner = threading.Thread(target=repl.run_repl, args=(session, ui, broker), daemon=True)
    runner.start()
    try:
        broker.push("line", "start")
        assert entered.wait(5)
        broker.push("line", "//not-a-command")
        wait_until(lambda: session.t("ui.repl.steered") in ui.text)
        broker.push("line", "/effort high")
        wait_until(lambda: session.t("ui.repl.queued_command") in ui.text)
        release.set()
        wait_until(lambda: session.main.agent.last_text == "steered reply" and session.effort == "high")
    finally:
        release.set()
        broker.push("line", "/exit")
        runner.join(5)
    assert not runner.is_alive()
    assert any(m["content"] == "//not-a-command" for m in calls()[1]["messages"])
    assert session.effort == "high"
