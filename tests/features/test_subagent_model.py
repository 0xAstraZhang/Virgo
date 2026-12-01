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


@pytest.mark.parametrize("override,expected", [("high", "Unsupported subagents.effort"), (None, None)])
def test_non_reasoning_child_validates_inherited_and_explicit_effort(make_session, override, expected):
    session = make_session(settings={"effort": "high", "subagents": {"effort": override}})
    session.settings.save_user({"subagents": {"model": "faux/plain"}})
    run = session.services["subagents"].run("work", "plain", None)
    if expected:
        assert run.is_error and expected in run.as_text() and "faux/plain" in run.as_text()
        assert not faux.CALLS["plain"]
    else:
        assert not run.is_error
        [call] = session.store.custom("model_call")
        assert (call["model"], call["effort"]) == ("faux/plain", None)


def test_unknown_child_provider_cannot_fall_back_to_parent(make_session):
    session = make_session()
    session.settings.save_user({"subagents": {"model": "unconfigured/model"}})
    result = session.services["subagents"].run("work", "invalid", None)
    assert result.is_error and "unknown provider" in result.as_text()
    assert not faux.CALLS["test"]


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


def test_incompatible_parent_effort_uses_declared_child_default(make_session):
    session = make_session(settings={
        "effort": "max",
        "providers": {"faux": {"models": {"test": {"supportedReasoningLevels": ["max"]}}}},
    })
    # Known metadata gives this child a declared default of medium. Its normal
    # automatic choice in the absence of an explicit directory override is high.
    session.settings.save_user({"subagents": {"model": "faux/gpt-6.2-sol"}})
    result = session.services["subagents"].run("work", "inspect", None)
    assert not result.is_error
    [call] = session.store.custom("model_call")
    assert call["effort"] == "medium"
