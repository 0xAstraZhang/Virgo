"""Subagent routing across retries, summaries, and durable history."""

import pytest

from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage, TextContent, UserMessage


def test_subagent_overflow_and_retries_stay_on_locked_model(make_session, monkeypatch):
    settings = {
        "compaction": {"keepRecentTokens": 0},
        "retry": {"fallbackModel": "faux/fallback"},
        "effort": "high",
        "providers": {"worker": {"api": "faux", "models": {
            "child": {"supportedReasoningLevels": ["medium"], "defaultReasoningLevel": "medium"},
        }}},
    }
    session = make_session(settings=settings)
    session.settings.save_user({"subagents": {"model": "worker/child"}})
    session.small_model = session.resolve("faux/small")

    def skip_retry_wait(runtime):
        if runtime.role == "subagent":
            monkeypatch.setattr(runtime.agent.signal, "wait", lambda _: False)

    session.bus.on("runtime_created", skip_retry_wait)
    faux.script("child", faux.reply("phase one"),
                faux.error("context overflow", "overflow"), faux.reply("previous state"),
                faux.error("overloaded", "retryable"), faux.error("overloaded", "retryable"),
                faux.reply("completed"))
    run = session.services["subagents"].run
    child = run("Inspect the first module.", "first", None)
    resumed = run("Continue.", "second", None, agent_id=child.details["agent_id"])
    assert not resumed.is_error and "completed" in resumed.as_text()
    assert not faux.CALLS["test"] and not faux.CALLS["fallback"] and not faux.CALLS["small"]
    assert any("<conversation>" in call["messages"][-1]["content"] for call in faux.CALLS["child"])
    assert "previous state" in faux.CALLS["child"][-1]["messages"][0]["content"]
    usage = session.store.custom("model_call")
    assert {call["purpose"] for call in usage} == {"agent", "retry", "compaction"}
    assert {(call["model"], call["effort"], call["agent"]) for call in usage} == {
        ("worker/child", "medium", child.details["agent_id"]),
    }


@pytest.mark.parametrize("has_response", [True, False])
def test_legacy_child_recovers_original_model_or_pins_origin_parent(make_session, has_response):
    first = make_session(persist=True, first_prompt="start a durable session")
    registry = first.subagent_store_for()
    old, _ = registry.acquire(None, cwd=first.cwd, description="old")
    registry.record_run(old, description="old")
    old.store.append_message(UserMessage("previous prompt"))
    if has_response:
        old.store.append_message(AssistantMessage([TextContent("old answer")], api="faux", provider="faux", model="old"))
    registry.release(old, status="done")
    first.shutdown()

    reopened = make_session(session=first.store.path)
    reopened.set_model("faux/parent")
    reopened.settings.save_user({"subagents": {"model": "faux/new-default"}})
    expected = "old" if has_response else "parent"
    run = reopened.services["subagents"].run
    assert not run("continue", "reuse", None, agent_id=old.id).is_error
    reopened.set_model("faux/another-parent")
    assert not run("again", "reuse", None, agent_id=old.id).is_error
    assert len(faux.CALLS[expected]) == 2
    assert faux.CALLS[expected][-1]["messages"][0]["content"] == "previous prompt"
    assert not faux.CALLS["new-default"]


def test_background_child_persists_model_and_mode_before_worker_starts(make_session, monkeypatch):
    from virgo.harness.subagents import SubagentStore

    from tests.support.harness import run_tool

    session = make_session(persist=True)
    session.settings.save_user({"subagents": {"model": "faux/before"}})
    jobs = session.services["jobs"]
    launch = jobs.start_callable
    persisted = []

    def inspect_before_start(*args, **kwargs):
        reopened = SubagentStore(session.subagent_store_for().directory)
        handle = reopened.get("subagent-1")
        persisted.append((handle.model, handle.read_only, handle.status))
        session.settings.save_user({"subagents": {"model": "faux/after"}})
        return launch(*args, **kwargs)

    monkeypatch.setattr(jobs, "start_callable", inspect_before_start)
    result = run_tool(session, "delegate", "agent", {
        "prompt": "inspect", "description": "audit", "read_only": True, "background": True,
    })
    session.wait_idle(timeout=5)
    assert persisted == [("faux/before", True, "incomplete")]
    assert not result.is_error and len(faux.CALLS["before"]) == 1 and not faux.CALLS["after"]


@pytest.mark.parametrize(
    ("child_model", "faux_models", "parent_effort", "child_effort", "expected_effort", "expected_error"),
    [
        (None, {"test": {"reasoning": True}}, "high", None, "high", None),
        (None, {"test": {"reasoning": True}}, "high", "low", "low", None),
        ("faux/test", {"test": {"reasoning": True}}, "high", None, "high", None),
        ("faux/test", {"test": {"reasoning": True}}, "high", "low", "low", None),
        ("faux/plain", {}, "high", None, None, None),
        ("faux/plain", {}, "high", "high", None, "Unsupported subagents.effort"),
        ("faux/gpt-6.2-sol", {"test": {"supportedReasoningLevels": ["max"]}}, "max", None, "medium", None),
        ("unconfigured/model", {}, "high", None, None, "unknown provider"),
    ],
)
def test_subagent_model_and_effort_resolution(
    make_session, monkeypatch, child_model, faux_models, parent_effort, child_effort, expected_effort, expected_error,
):
    settings = {"effort": parent_effort, "subagents": {"effort": child_effort}}
    if faux_models:
        settings["providers"] = {"faux": {"models": faux_models}}
    session = make_session(settings=settings)
    if child_model is not None:
        session.settings.save_user({"subagents": {"model": child_model}})

    wire_efforts = []
    stream = faux.stream
    monkeypatch.setattr(faux, "stream", lambda m, c, o: (wire_efforts.append((m.spec, o.effort)), stream(m, c, o))[1])
    if child_model is None:
        faux.push("test", faux.reply(tools=[("agent", {"description": "inspect", "prompt": "work"})]),
                  faux.reply("child done"), faux.reply("main done"))
        session.prompt("delegate")
        assert wire_efforts == [
            ("faux/test", parent_effort),
            ("faux/test", expected_effort),
            ("faux/test", parent_effort),
        ]
        [call] = session.store.custom("model_call")
        assert (call["agent"], call["model"], call["effort"]) == ("subagent-1", "faux/test", expected_effort)
        assert session.effort == parent_effort
        return

    result = session.services["subagents"].run("work", "inspect", None)
    if expected_error:
        assert result.is_error and expected_error in result.as_text()
        if child_model == "faux/plain":
            assert child_model in result.as_text() and not faux.CALLS["plain"]
        assert not wire_efforts and not faux.CALLS["test"]
    else:
        assert not result.is_error and wire_efforts == [(child_model, expected_effort)]
        [call] = session.store.custom("model_call")
        assert (call["model"], call["effort"]) == (child_model, expected_effort)
        assert session.effort == parent_effort
