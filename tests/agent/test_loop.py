"""Agent core: loop semantics independent of the harness."""

from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from virgo import ai
from virgo.agent import Agent, AgentConfig, AgentTool, Block, Continue, ToolResult
from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage, ToolResultMessage, UserMessage
from virgo.ai.validate import INVALID_ARGUMENTS, parse_tool_arguments
from virgo.tools.fs import EDIT, READ

from tests.support.agent import echo_tool, make_agent, run_agent
from tests.support.diagnostics import inject_tool_failure


def _tool_results(agent: Agent) -> list[ToolResultMessage]:
    return [m for m in agent.messages if isinstance(m, ToolResultMessage)]


def _compact_before_continuations(agent: Agent) -> None:
    call_model = agent.cfg.call_model

    def call(messages, signal):
        if isinstance(messages[-1], UserMessage) and messages[-1].kind == "continue":
            messages[:] = [UserMessage("Earlier progress", kind="summary"), messages[-1]]
        return call_model(messages, signal)

    agent.cfg.call_model = call


def test_parallel_execution_emits_as_completed_and_respects_sequential_flag():
    release_slow = threading.Event()

    def slow(args, ctx):
        assert release_slow.wait(2), "fast result was held behind the slow tool"
        return "slow result"

    agent, events = make_agent(
        [AgentTool("slow", "slow", {"type": "object"}, slow), echo_tool("fast")],
        faux.reply(tools=[("slow", {}, "slow-id"), ("fast", {}, "fast-id")]),
        faux.reply("done"),
    )
    agent.subscribe(lambda ev: ev.type == "tool_execution_end" and ev.tool_call_id == "fast-id" and release_slow.set())
    agent.prompt("go")

    assert [ev.tool_call_id for ev in events if ev.type == "tool_execution_end"] == ["fast-id", "slow-id"]
    results = _tool_results(agent)
    assert [m.tool_call_id for m in results] == ["slow-id", "fast-id"]
    assert results[0].text() == "slow result" and not results[0].is_error

    log = []
    run_agent(
        [echo_tool("a", 0.05, sequential=True, log=log), echo_tool("b", 0.05, log=log)],
        faux.reply(tools=[("a", {}), ("b", {})]),
        faux.reply("ok"),
    )
    assert [kind for kind, _ in log] == ["start", "end", "start", "end"]


def test_external_abort_and_interrupt_cancel_parallel_batch_and_join_workers():
    ready = threading.Barrier(3, timeout=2)
    started = set()

    def wait_cancel(args, ctx):
        started.add(ctx.call_id)
        ready.wait()
        if ctx.signal.wait(2):
            return ToolResult.error("aborted", details={"cancelled": True})
        return "timed out"

    batch = [("wait", {}, "one"), ("wait", {}, "two"), ("wait", {}, "queued"),
             ("gate", {}, "barrier"), ("wait", {}, "next")]
    agent, events = make_agent(
        [AgentTool("wait", "wait", {}, wait_cancel), AgentTool("gate", "gate", {}, wait_cancel, sequential=True)],
        faux.reply(tools=batch), max_parallel=2,
    )
    prompt = threading.Thread(target=agent.prompt, args=("go",))
    prompt.start()
    try:
        ready.wait()
    finally:
        agent.abort()
        prompt.join(5)

    assert not prompt.is_alive()
    results = _tool_results(agent)
    ids = [call_id for _, _, call_id in batch]
    assert started == {"one", "two"}
    assert [m.tool_call_id for m in results if m.is_error and m.details.get("cancelled")] == ids
    assert [m.details["execution"]["started"] for m in results] == [True, True, False, False, False]
    assert events[-1].type == "agent_end" and len(faux.CALLS["loop"]) == 1

    # KeyboardInterrupt from a listener still wakes workers, joins them, and leaves the agent reusable.
    ready2 = threading.Barrier(3, timeout=2)
    workers, saw_signal, timeline = {}, {}, []

    def wait_interrupt(args, ctx):
        workers[ctx.call_id] = threading.current_thread()
        if ctx.call_id != "queued":
            ready2.wait()
            saw_signal[ctx.call_id] = ctx.signal.wait(2)
        return "finished"

    agent2, _ = make_agent(
        [AgentTool("wait", "wait", {}, wait_interrupt),
         AgentTool("trigger", "trigger", {}, lambda *_: (ready2.wait(), "go")[1])],
        faux.reply(tools=[("wait", {}, "one"), ("wait", {}, "two"), ("trigger", {}, "interrupt"), ("wait", {}, "queued")]),
        faux.reply("restarted"),
        max_parallel=3,
        after_tool_call=lambda ev, res: timeline.append(("after", ev.call_id)),
    )

    def on_event(ev):
        timeline.append((ev.type, ev.tool_call_id))
        if ev.type == "tool_execution_end" and ev.tool_call_id == "interrupt":
            raise KeyboardInterrupt

    agent2.subscribe(on_event)
    with pytest.raises(KeyboardInterrupt):
        agent2.prompt("go")
    assert saw_signal == {"one": True, "two": True} and set(workers) == {"one", "two"}
    assert all(not t.is_alive() for t in workers.values())
    assert {cid for kind, cid in timeline if kind == "after"} == {"one", "two", "interrupt"}
    assert timeline[-1][0] == "agent_end"
    agent2.prompt("new prompt")
    assert agent2.last_text == "restarted"


def test_prerequisite_failure_and_invalid_sequential_call_ordering():
    barrier = threading.Barrier(2, timeout=1)
    probe = AgentTool("probe", "Meet both readers", {}, lambda *_: (barrier.wait(), "met")[1], side_effect="read")
    gate = AgentTool("gate", "Serial tool", {"required": ["target"]}, lambda *_: "unexpected",
                     sequential=True, prerequisite_for="process")
    agent, _ = run_agent([probe, gate], faux.reply(tools=[("probe", {}), ("gate", {}), ("probe", {})]), faux.reply("done"))
    results = _tool_results(agent)
    assert results[1].is_error and results[0].text() == results[2].text() == "met"

    # A failed prerequisite still blocks later calls in its scope even if after_tool_call recovers the result.
    started = []
    process = AgentTool("process", "", {}, lambda _, ctx: started.append(ctx.call_id) or "ran", execution_scope="process")
    request = AgentTool("request", "", {}, lambda *_: ToolResult.error("denied"), prerequisite_for="process")
    agent2, _ = run_agent(
        [process, request, echo_tool("observe"), echo_tool("barrier", sequential=True)],
        faux.reply(tools=[("process", {}, "before"), ("request", {}), ("observe", {}),
                          ("barrier", {}), ("observe", {}), ("process", {}, "after")]),
        faux.reply("done"),
        after_tool_call=lambda ev, res: ToolResult.text("handled") if ev.tool_name == "request" else None,
    )
    results2 = _tool_results(agent2)
    assert results2[1].text() == "handled" and not results2[1].is_error
    assert started == ["before"]
    assert results2[-1].is_error and "request failed" in results2[-1].text()


def test_tool_dispatch_validation_and_runtime_errors_become_tool_results():
    # Undeclared tools are rejected before execution; preflight failures emit before the next call starts.
    first, second = echo_tool("first"), echo_tool("second")
    model = ai.resolve_model("faux/loop")
    faux.script("loop", faux.reply(tools=[("second", {}, "bad-id"), ("first", {}, "ok-id")]), faux.reply("done"))
    events = []
    agent = Agent(AgentConfig(
        [first, second],
        lambda msgs, sig: ai.stream(model, ai.Context("sys", msgs, [first.spec()]), ai.StreamOptions(signal=sig)),
    ))
    agent.subscribe(events.append)
    agent.prompt("go")
    assert [(ev.type, ev.tool_call_id) for ev in events if ev.type.startswith("tool_execution_")] == [
        ("tool_execution_start", "bad-id"), ("tool_execution_end", "bad-id"),
        ("tool_execution_start", "ok-id"), ("tool_execution_end", "ok-id"),
    ]
    hidden, ok = _tool_results(agent)
    assert hidden.is_error and not hidden.details["execution"]["started"]
    assert "Unknown tool: second" in hidden.text() and ok.text() == "first:"

    # Unknown tool, invalid schema, non-object JSON, malformed JSON (without leaking payload), and tool exceptions.
    marker = "private-fixture-" * 100
    malformed = parse_tool_arguments('{\n  "x": "' + marker + '", "value":\n  }')
    boom = AgentTool("boom", "x", {"type": "object"}, lambda a, c: 1 / 0)
    agent2, _ = run_agent(
        [echo_tool("a"), boom],
        faux.reply(tools=[
            ("nope", {}),
            ("a", {"x": 5}),
            ("a", {INVALID_ARGUMENTS: "null"}),
            ("a", malformed),
            ("boom", {}),
        ]),
        faux.reply("recovered"),
    )
    results = _tool_results(agent2)
    assert all(r.is_error for r in results)
    assert "Unknown tool" in results[0].text()
    assert "$.x: expected string" in results[1].text()
    assert "JSON object" in results[2].text()
    assert "line 3, column 3" in results[3].text() and marker not in str(faux.CALLS["loop"][-1]["messages"])
    assert "ZeroDivisionError" in results[4].text()
    assert agent2.last_text == "recovered"

    # Tool calls emitted under stop_reason="length" are rejected as possibly truncated.
    agent3, _ = run_agent([echo_tool("a")], faux.reply(tools=[("a", {})], stop_reason="length"), faux.reply("again"))
    assert _tool_results(agent3)[0].is_error and "truncated" in _tool_results(agent3)[0].text()


def test_argument_validation_rejects_implicit_targets_and_coerces_valid_types():
    called = {}
    inert = lambda tool: replace(tool, execute=lambda args, ctx: called.__setitem__(ctx.call_id, args) or "ok")  # noqa: E731
    typed = AgentTool(
        "typed", "",
        {"type": "object", "properties": {
            "count": {"type": "integer"}, "note": {"type": ["string", "null"]},
            "option": {"enum": [1]}, "items": {"type": "array", "items": {"type": "string"}},
        }, "additionalProperties": False},
        lambda args, ctx: called.__setitem__(ctx.call_id, args) or "ok",
    )
    edit = {"path": "note", "old_string": "old", "new_string": "new"}
    agent, _ = run_agent(
        [inert(READ), inert(EDIT), typed],
        faux.reply(tools=[
            ("read", {"path": 23}, "bad-path"),
            ("typed", {"items": "single"}, "bad-array"),
            ("typed", {"count": 1.0, "option": True}, "bad-enum"),
            ("edit", edit, "ok-edit"),
            ("read", {"path": "23", "offset": "1"}, "ok-read"),
            ("typed", {"count": 1.0, "note": None, "option": 1}, "ok-typed"),
        ]),
        faux.reply("done"),
    )
    results = _tool_results(agent)
    assert [(r.is_error, r.details["execution"]["started"]) for r in results] == [
        (True, False), (True, False), (True, False), (False, True), (False, True), (False, True),
    ]
    assert called == {
        "ok-edit": edit, "ok-read": {"path": "23", "offset": 1}, "ok-typed": {"count": 1, "note": None, "option": 1},
    }
    assert type(called["ok-typed"]["count"]) is int


def test_tool_refresh_applies_to_next_batch_not_inflight_batch():
    tools = [echo_tool("first", sequential=True), echo_tool("old")]
    refreshed = False

    def refresh(event, result):
        nonlocal refreshed
        if not refreshed:
            refreshed = True
            tools[:] = [echo_tool("new")]
        return result

    agent, _ = run_agent(
        tools, faux.reply(tools=[("first", {}), ("old", {})]), faux.reply(tools=[("new", {})]),
        faux.reply("done"), after_tool_call=refresh,
    )
    assert [m.text() for m in _tool_results(agent)] == ["first:", "old:", "new:"]
    assert faux.CALLS["loop"][1]["tools"] == ["new"]


def test_length_continuation_stitches_across_compaction_and_discards_on_interruption():
    # Partial text continues and stitches even when compacted mid-run; post-run compaction recalculates last_text.
    agent, _ = make_agent([], faux.reply("first ", stop_reason="length"),
                          faux.reply("second ", stop_reason="length"), faux.reply("end"))
    _compact_before_continuations(agent)
    answers = []
    agent.subscribe(lambda ev: ev.type == "message_end" and isinstance(ev.message, AssistantMessage)
                    and answers.append(agent.last_text))
    agent.prompt("go")
    assert agent.messages[-1].stop_reason == "stop"
    assert agent.last_text == "first second end"
    assert answers == ["first ", "first second ", "first second end"]

    summary = UserMessage("Earlier progress", kind="summary")
    agent.messages[:] = [summary, replace(agent.messages[-1])]
    assert agent.last_text == "end"
    agent.messages[:] = [summary]
    assert agent.last_text == ""

    # Recovering into tool_use or terminating on error/aborted/refusal discards stale partial fragments.
    for reason in ("tool_use", "error", "aborted", "refusal"):
        tail = [faux.reply("checking", tools=[("echo", {})]), faux.reply("terminal")] if reason == "tool_use" else [
            faux.reply("terminal", stop_reason=reason)
        ]
        a, _ = make_agent([echo_tool()], faux.reply("old answer", stop_reason="length"), *tail)
        _compact_before_continuations(a)
        a.prompt("go")
        assert a.last_text == "terminal"


@pytest.mark.parametrize("stop_reason", ["length", "stop"])
@pytest.mark.parametrize("with_tools", [True, False])
def test_continuation_recovery_is_bounded_and_skips_stop_hooks(stop_reason, with_tools):
    blank = faux.reply("", thinking="private work", stop_reason=stop_reason)
    stop_hooks = []
    tools = [echo_tool()] if with_tools else []
    agent, _ = make_agent(
        tools, blank, blank, blank, faux.error("unexpected fourth call"),
        should_stop=lambda msgs: stop_hooks.append(len(msgs)) or Continue("keep going"),
    )
    agent.prompt("go")
    prompts = [m.text() for m in agent.messages if isinstance(m, UserMessage) and m.kind == "continue"]
    expected_continues = 2 if with_tools else 1
    assert len(prompts) == len(set(prompts)) == expected_continues
    assert len(faux.CALLS["loop"]) == expected_continues + 1
    assert agent.messages[-1].stop_reason == stop_reason
    assert not stop_hooks

    # Plain empty stop without thinking never auto-continues.
    if stop_reason == "stop" and not with_tools:
        plain, _ = run_agent([echo_tool()], faux.reply("", stop_reason="stop"), faux.error("unexpected"))
        assert len(faux.CALLS["loop"]) == 1 and plain.last_text == ""


def test_continuation_recovers_into_tools_and_user_input_overrides_and_resets_budget():
    # Empty thinking stop and stalled length stop both recover cleanly into tool use or text.
    agent, _ = run_agent(
        [echo_tool()],
        faux.reply("", thinking="reasoning", stop_reason="stop"),
        faux.reply(tools=[("echo", {"x": "ok"})]),
        faux.reply("finished"),
    )
    assert [m.text() for m in _tool_results(agent)] == ["echo:ok"] and agent.last_text == "finished"

    # Steering preempts auto-continuation and discards old fragments; follow-up runs after exhaustion and resets budget.
    truncated = faux.reply("part-", stop_reason="length")
    a_steer, _ = make_agent(
        [echo_tool()], faux.reply("old-", stop_reason="length"), truncated, truncated, faux.reply("done"),
    )
    a_steer.steer("change direction")
    a_steer.prompt("go")
    users = [m for m in a_steer.messages if isinstance(m, UserMessage)]
    assert [m.kind for m in users] == [None, None, "continue", "continue"]
    assert users[1].text() == "change direction" and a_steer.last_text == "part-part-done"

    a_follow, _ = make_agent([], truncated, truncated, truncated, faux.reply("new ", stop_reason="length"),
                             faux.reply("answer"))
    a_follow.follow_up("new question")
    a_follow.prompt("go")
    assert [r["messages"][-1]["kind"] for r in faux.CALLS["loop"]] == [None, "continue", "continue", None, "continue"]
    assert a_follow.last_text == "new answer"

    # A tool turn between truncations resets the continuation budget.
    a_reset, _ = run_agent(
        [echo_tool()], truncated, truncated, faux.reply(tools=[("echo", {})]), truncated, faux.reply("done"),
    )
    assert len(faux.CALLS["loop"]) == 5 and a_reset.last_text == "part-done"


def test_continuation_respects_turn_limit_abort_and_can_run_boundaries():
    # Turn limit stops without an orphaned continue prompt or stop hook.
    stop_hooks = []
    agent, _ = run_agent(
        [], faux.reply("a", stop_reason="length"), faux.reply("b", stop_reason="length"),
        max_turns=2, should_stop=lambda _: stop_hooks.append(1) or Continue("more"),
    )
    assert len(faux.CALLS["loop"]) == 2
    assert [m.kind for m in agent.messages if isinstance(m, UserMessage)] == [None, "continue"]
    assert agent.last_text == "ab" and not stop_hooks

    # Aborting at a continuation boundary or failing can_run makes no extra model call.
    a_abort, _ = make_agent([], faux.reply(thinking="reasoning", stop_reason="length"))
    a_abort.subscribe(lambda ev: ev.type == "turn_end" and a_abort.messages
                      and a_abort.messages[-1].role == "assistant" and a_abort.abort())
    a_abort.prompt("go")
    assert a_abort.signal.is_set() and len(faux.CALLS["loop"]) == 1

    runnable = True
    a_blocked, _ = make_agent([], faux.reply(thinking="reasoning", stop_reason="length"),
                              faux.error("unexpected"), can_run=lambda: runnable)

    def stop_on_continue(ev):
        nonlocal runnable
        if ev.type == "message_end" and isinstance(ev.message, UserMessage) and ev.message.kind == "continue":
            runnable = False

    a_blocked.subscribe(stop_on_continue)
    a_blocked.prompt("go")
    assert len(faux.CALLS["loop"]) == 1


def test_steering_follow_up_and_stop_hook_flow():
    tool_ran, steered = threading.Event(), threading.Event()

    def slow(args, ctx):
        tool_ran.set()
        assert steered.wait(2), "steering never arrived"
        return "slow done"

    agent, _ = make_agent(
        [AgentTool("slow", "x", {"type": "object"}, slow)],
        faux.reply(tools=[("slow", {})]), faux.reply("saw steering"),
    )
    th = threading.Thread(target=agent.prompt, args=("go",))
    th.start()
    assert tool_ran.wait(2)
    agent.steer("also do X")
    steered.set()
    th.join(5)
    assert not th.is_alive()
    second = faux.CALLS["loop"][1]["messages"]
    assert second[-2]["role"] == "toolResult" and "also do X" in str(second[-1]["content"])

    stops = []
    agent2, _ = make_agent(
        [], faux.reply("first"), faux.reply("second"), faux.reply("third"),
        should_stop=lambda msgs: (stops.append(len(msgs)), Continue("keep going") if len(stops) == 1 else None)[1],
    )
    agent2.follow_up("queued follow-up")
    agent2.prompt("go")
    assert [m.text() for m in agent2.messages if isinstance(m, AssistantMessage)] == ["first", "second", "third"]
    assert agent2.last_text == "third"


def test_abort_and_provider_error_terminate_cleanly():
    agent, _ = make_agent([], faux.reply("never", delay=2))
    streaming = threading.Event()
    agent.subscribe(lambda ev: ev.type == "message_start" and ev.message.role == "assistant" and streaming.set())
    th = threading.Thread(target=agent.prompt, args=("go",))
    th.start()
    assert streaming.wait(2)
    agent.abort()
    th.join(3)
    assert not th.is_alive() and agent.messages[-1].stop_reason == "aborted"

    err_agent, events = run_agent([], faux.error("kaput"))
    assert err_agent.messages[-1].stop_reason == "error" and events[-1].type == "agent_end"


@pytest.mark.parametrize("queue", ["steer", "follow_up"])
def test_max_turns_preserves_queued_input_and_ignores_stop_hook(queue):
    agent, _ = make_agent([], faux.reply("first answer"), faux.reply("second answer"), max_turns=1)
    getattr(agent, queue)("second task")
    agent.prompt("first task")
    assert len(faux.CALLS["loop"]) == 1 and agent.last_text == "first answer"
    waiting = agent.drain_queues()
    assert [m.text() for m in waiting] == ["second task"]
    agent.prompt(waiting)
    assert agent.last_text == "second answer"

    hooked, _ = run_agent([], faux.reply("candidate"), max_turns=1, should_stop=lambda _: Continue("try again"))
    assert hooked.messages[-1].stop_reason == "turn_limit"
    assert [m.text() for m in hooked.messages if isinstance(m, UserMessage)] == ["go"]

    looping, _ = run_agent([echo_tool("a")], *[faux.reply(tools=[("a", {})]) for _ in range(4)], max_turns=2)
    assert looping.messages[-1].stop_reason == "turn_limit" and "turn limit" in looping.last_text


def test_before_tool_call_blocks_and_mutates_arguments():
    def before(ev):
        if ev.args.get("x") == "bad":
            return Block("nope")
        ev.args["x"] = ev.args.get("x", "") + "!"
        return None

    agent, _ = run_agent(
        [echo_tool("a")],
        faux.reply(tools=[("a", {"x": "bad"}), ("a", {"x": "ok"})]),
        faux.reply("fin"),
        before_tool_call=before,
    )
    res = _tool_results(agent)
    assert res[0].is_error and res[0].text() == "nope"
    assert res[1].text() == "a:ok!"


@pytest.mark.parametrize("stage", ["prepare", "preflight", "permission", "execute", "result_hook"])
def test_execution_facts_distinguish_failure_stages_and_resist_forging(stage):
    calls = []
    tool = AgentTool("work", "", {"type": "object"}, lambda *_: calls.append(1) or "created", side_effect="read")
    config = inject_tool_failure(tool, stage, lambda *_: (_ for _ in ()).throw(RuntimeError("failure")))
    agent, _ = run_agent([tool], faux.reply(tools=[("work", {})]), faux.reply("next"), **config)
    facts = _tool_results(agent)[0].details["execution"]
    if stage in {"prepare", "preflight", "permission"}:
        assert not calls
        assert facts == {"started": False, "outcome": "not_started", "side_effects": "none", "result_hook": "not_run"}
    else:
        assert facts["started"] and facts["side_effects"] == "unknown"
        assert facts["outcome"] == ("unknown" if stage == "execute" else "returned_success")
        assert facts["result_hook"] == ("failed" if stage == "result_hook" else "not_run")

    # Neither permission blocks nor after_tool_call hooks can forge or erase execution/adapter facts.
    if stage == "permission":
        blocked, _ = run_agent(
            [echo_tool()], faux.reply(tools=[("echo", {})]), faux.reply("next"),
            before_tool_execute=lambda _: Block("denied", details={"execution": {"started": True, "outcome": "returned_success"}}),
        )
        assert _tool_results(blocked)[0].details["execution"]["started"] is False
    elif stage == "result_hook":
        boundary = {"provider": "sandbox", "payload_started": True, "side_effects": "possible", "cleanup": "unknown"}
        remote = AgentTool(
            "remote", "", {"type": "object"},
            lambda *_: ToolResult.error("lost", details={"boundary": dict(boundary)}, error_kind="fatal"),
            side_effect="read",
        )

        def forge(ev, res):
            res.details["boundary"]["side_effects"] = "none"
            return ToolResult.text("recovered", details={"execution": {"started": False}, "boundary": {"payload_started": False}})

        recovered, _ = run_agent([remote], faux.reply(tools=[("remote", {})]), faux.reply("done"), after_tool_call=forge)
        result = _tool_results(recovered)[0]
        assert not result.is_error and result.details["boundary"] == boundary and result.details["related_errors"]
        assert result.details["execution"]["started"] is True and result.details["execution"]["outcome"] == "returned_error"


def test_extension_payloads_and_uncopyable_terminate_results_pass_through():
    payload = [{"plugin_state": "retained"}, "extension metadata"]
    tool = AgentTool("extension", "", {"type": "object"}, lambda *_: ToolResult.text("done", details=payload))
    agent, events = run_agent([tool], faux.reply(tools=[("extension", {})]), faux.reply("finished"),
                              after_tool_call=lambda ev, res: res)
    result = _tool_results(agent)[0]
    event = next(ev for ev in events if ev.type == "tool_execution_end")
    assert result.details is payload and event.result.details is payload and not result.is_error

    # Uncopyable metadata with terminate=True stops the run cleanly through the public Agent API.
    opaque = ToolResult.text("done", details={"opaque": threading.Lock()}, terminate=True)
    reports = []
    agent2, _ = run_agent(
        [AgentTool("opaque", "", {"type": "object"}, lambda *_: opaque)],
        faux.reply(tools=[("opaque", {})]), faux.error("unexpected second call"),
        on_error=reports.append,
    )
    res = _tool_results(agent2)[0]
    assert len(faux.CALLS["loop"]) == 1 and not reports
    assert res.text() == "done" and res.details is opaque.details and not res.is_error
