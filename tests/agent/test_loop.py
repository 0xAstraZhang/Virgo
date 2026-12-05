"""Agent core: loop semantics independent of the harness."""

from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from virgo import ai
from virgo.agent import Agent, AgentConfig, AgentTool, Block, Continue, ToolResult
from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage, TextContent, ToolCall, ToolResultMessage, UserMessage
from virgo.ai.validate import INVALID_ARGUMENTS
from virgo.i18n import english

from tests.support.agent import echo_tool, make_agent, run_agent
from tests.support.diagnostics import inject_tool_failure


def test_parallel_by_default_and_sequential_flag():
    # Each tool waits for the other to arrive: run one at a time, the barrier breaks instead.
    barrier = threading.Barrier(2, timeout=2)

    def meet(args, ctx):
        barrier.wait()
        return "met"

    agent, _ = run_agent(
        [AgentTool("a", "a", {"type": "object"}, meet), AgentTool("b", "b", {"type": "object"}, meet)],
        faux.reply(tools=[("a", {}), ("b", {})]),
        faux.reply("ok"),
    )
    results = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    assert [(r.text(), r.is_error) for r in results] == [("met", False), ("met", False)]

    log = []
    agent2, _ = run_agent(
        [echo_tool("a", 0.05, sequential=True, log=log), echo_tool("b", 0.05, log=log)],
        faux.reply(tools=[("a", {}), ("b", {})]),
        faux.reply("ok"),
    )
    assert [kind for kind, _ in log] == ["start", "end", "start", "end"]  # never overlapped


def test_parallel_results_are_emitted_as_completed_but_history_keeps_call_order():
    release_slow = threading.Event()

    def slow(args, ctx):
        assert release_slow.wait(2), "fast result was held behind the slow tool"
        return "slow result"

    agent, events = make_agent(
        [AgentTool("slow", "slow", {"type": "object"}, slow), echo_tool("fast")],
        faux.reply(tools=[("slow", {}, "slow-id"), ("fast", {}, "fast-id")]),
        faux.reply("done"),
    )

    def release_on_fast_result(event):
        if event.type == "tool_execution_end" and event.tool_call_id == "fast-id":
            release_slow.set()

    agent.subscribe(release_on_fast_result)
    agent.prompt("go")
    assert [event.tool_call_id for event in events if event.type == "tool_execution_end"] == [
        "fast-id", "slow-id",
    ]
    results = [message for message in agent.messages if isinstance(message, ToolResultMessage)]
    assert [message.tool_call_id for message in results] == ["slow-id", "fast-id"]
    assert results[0].text() == "slow result" and not results[0].is_error


def test_parallel_interrupt_signals_workers_cancels_queue_and_joins():
    ready = threading.Barrier(3, timeout=2)
    workers = {}
    saw_signal = {}
    timeline = []

    def execute(args, ctx):
        workers[ctx.call_id] = threading.current_thread()
        if ctx.call_id != "queued":
            ready.wait()
            saw_signal[ctx.call_id] = ctx.signal.wait(2)
        return "finished"

    def trigger_interrupt(args, ctx):
        ready.wait()
        return "interrupt the dispatcher"

    def on_event(ev):
        timeline.append((ev.type, ev.tool_call_id))
        if ev.type == "tool_execution_end" and ev.tool_call_id == "interrupt":
            raise KeyboardInterrupt

    agent, _ = make_agent(
        [AgentTool("wait", "wait", {}, execute), AgentTool("trigger", "trigger", {}, trigger_interrupt)],
        faux.reply(tools=[("wait", {}, "one"), ("wait", {}, "two"), ("trigger", {}, "interrupt"), ("wait", {}, "queued")]),
        faux.reply("restarted"),
        max_parallel=3,
        after_tool_call=lambda ev, res: timeline.append(("after_tool_call", ev.call_id)),
    )
    agent.subscribe(on_event)
    with pytest.raises(KeyboardInterrupt):
        agent.prompt("go")

    assert saw_signal == {"one": True, "two": True}
    assert set(workers) == {"one", "two"}
    assert all(not thread.is_alive() for thread in workers.values())
    assert {call_id for kind, call_id in timeline if kind == "after_tool_call"} == {"one", "two", "interrupt"}
    assert timeline[-1][0] == "agent_end"
    agent.prompt("new prompt")
    assert agent.last_text == "restarted"


def test_external_abort_completes_both_active_parallel_calls():
    ready = threading.Barrier(3, timeout=2)
    started = set()

    def execute(args, ctx):
        started.add(ctx.call_id)
        ready.wait()
        if ctx.signal.wait(2):
            return ToolResult.error("aborted", details={"cancelled": True})
        return "timed out"

    batch = [("wait", {}, "one"), ("wait", {}, "two"), ("wait", {}, "queued"),
             ("gate", {}, "barrier"), ("wait", {}, "next")]
    agent, events = make_agent(
        [AgentTool("wait", "wait", {}, execute), AgentTool("gate", "gate", {}, execute, sequential=True)],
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
    results = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    ids = [call_id for _, _, call_id in batch]
    assert started == {"one", "two"}
    assert [m.tool_call_id for m in results if m.is_error and m.details.get("cancelled")] == ids
    assert [m.details["execution"]["started"] for m in results] == [True, True, False, False, False]
    assert sorted(ev.tool_call_id for ev in events if ev.type == "tool_execution_end") == sorted(ids)
    assert events[-1].type == "agent_end"
    assert len(faux.CALLS["loop"]) == 1


def test_preflight_failures_are_emitted_before_preparing_the_next_call():
    agent, events = run_agent(
        [echo_tool("valid")],
        faux.reply(tools=[("missing", {}, "bad-id"), ("valid", {}, "valid-id")]),
        faux.reply("done"),
    )
    assert [(event.type, event.tool_call_id) for event in events if event.type.startswith("tool_execution_")] == [
        ("tool_execution_start", "bad-id"),
        ("tool_execution_end", "bad-id"),
        ("tool_execution_start", "valid-id"),
        ("tool_execution_end", "valid-id"),
    ]
    results = [message for message in agent.messages if isinstance(message, ToolResultMessage)]
    assert [message.tool_call_id for message in results] == ["bad-id", "valid-id"]
    assert results[0].is_error and not results[1].is_error


def test_ai_stream_dispatch_uses_declarations_of_the_request():
    first, second = echo_tool("first"), echo_tool("second")
    offered = [first.spec()]
    model = ai.resolve_model("faux/loop")

    def call(messages, signal):
        return ai.stream(model, ai.Context("sys", messages, offered), ai.StreamOptions(signal=signal))

    def respond(ctx):
        assert [tool.name for tool in ctx.tools] == ["first"]
        return faux.reply(tools=[("first", {}), ("second", {})])

    faux.script("loop", respond, faux.reply("done"))
    agent = Agent(AgentConfig([first, second], call))
    agent.prompt("Read the preview")
    ok, hidden = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    assert ok.text() == "first:"
    assert hidden.is_error and not hidden.details["execution"]["started"]
    assert hidden.text() == "Unknown tool: second. Available: first"


def test_errors_become_tool_results():
    agent, _ = run_agent(
        [echo_tool("a"), AgentTool("boom", "x", {"type": "object"}, lambda a, c: 1 / 0)],
        faux.reply(tools=[("nope", {}), ("a", {"x": 5}), ("boom", {}), ("a", {"x": {"bad": 1}})]),
        faux.reply("recovered"),
    )
    results = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    assert results[0].is_error and "Unknown tool" in results[0].text()
    assert results[1].is_error and "$.x: expected string" in results[1].text()
    assert results[2].is_error and "ZeroDivisionError" in results[2].text()
    assert results[3].is_error and "Invalid arguments" in results[3].text()
    assert agent.last_text == "recovered"


def test_non_object_tool_arguments_become_an_error_result():
    # A provider sent `null` as the arguments: the model is told, the run goes on.
    agent, _ = run_agent(
        [echo_tool("a")], faux.reply(tools=[("a", {INVALID_ARGUMENTS: "null"})]), faux.reply("recovered")
    )
    res = next(m for m in agent.messages if isinstance(m, ToolResultMessage))
    assert res.is_error and "JSON object" in res.text()
    assert agent.last_text == "recovered"


@pytest.mark.parametrize("draft", [False, True])
def test_preflight_rejects_implicit_targets_before_tool_execution(draft):
    from virgo.tools.fs import EDIT, READ

    called = []

    def inert(tool):
        schema = dict(tool.parameters)
        if draft:
            schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
        return replace(tool, parameters=schema, execute=lambda args, ctx: called.append(args) or "accepted")

    edit = {"path": "note", "old_string": "old", "new_string": "new"}
    array_only = AgentTool(
        "array_only", "Accepts an array of items.",
        {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "string"}}},
         "required": ["items"], "additionalProperties": False},
        lambda args, ctx: "accepted",
    )
    agent, _ = run_agent(
        [inert(READ), inert(array_only), inert(EDIT)],
        faux.reply(tools=[("read", {"path": 23}), ("array_only", {"items": "single"}),
                          ("edit", edit),
                          ("read", {"path": "23", "offset": "1"})]),
        faux.reply("done"),
    )
    results = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    assert called == [edit, {"path": "23", "offset": 1}]
    assert [(r.is_error, r.details["execution"]["started"]) for r in results] == [
        (True, False), (True, False), (False, True), (False, True),
    ]


def test_malformed_tool_arguments_report_location_without_the_payload():
    from virgo.ai.validate import parse_tool_arguments

    marker = "private-fixture-" * 150
    raw = '{\n  "x": "' + marker + '", "value":\n  }'
    tool = echo_tool()
    called = []
    tool.execute = lambda *args: called.append(args) or "unexpected"
    agent, _ = run_agent([tool], faux.reply(tools=[("echo", parse_tool_arguments(raw))]), faux.reply("done"))
    result, = (m for m in agent.messages if isinstance(m, ToolResultMessage))
    assert result.is_error and "line 3, column 3" in result.text()
    assert marker not in str(faux.CALLS["loop"][-1]["messages"])
    assert not called


def test_length_stop_rejects_possibly_truncated_tool_calls():
    agent, _ = run_agent(
        [echo_tool("a")], faux.reply(tools=[("a", {})], stop_reason="length"), faux.reply("again")
    )
    res = next(m for m in agent.messages if isinstance(m, ToolResultMessage))
    assert res.is_error and "truncated" in res.text()


@pytest.mark.parametrize(("text", "key"), [
    ("", "core.agent.length_continue_empty"),
    (" \n", "core.agent.length_continue_empty"),
    ("First part.", "core.agent.length_continue"),
])
def test_length_stop_continues_with_a_prompt_for_the_visible_output(text, key):
    agent, _ = make_agent([], faux.reply(text, thinking="reasoning", stop_reason="length"), faux.reply("done"))
    agent.prompt("go")
    assert agent.messages[-1].stop_reason == "stop"
    assert agent.last_text == text + "done"
    second = faux.CALLS["loop"][1]["messages"]
    assert second[-2]["stop_reason"] == "length"
    assert second[-1]["kind"] == "continue" and second[-1]["content"] == english(key)


def compact_before_continuations(agent):
    call_model = agent.cfg.call_model

    def call(messages, signal):
        if isinstance(messages[-1], UserMessage) and messages[-1].kind == "continue":
            messages[:] = [UserMessage("Earlier progress", kind="summary"), messages[-1]]
        return call_model(messages, signal)

    agent.cfg.call_model = call


@pytest.mark.parametrize("continuations", [1, 2])
def test_length_continuation_survives_compaction(continuations):
    parts = ["first ", "second "][:continuations]
    agent, _ = make_agent([], *(faux.reply(part, stop_reason="length") for part in parts), faux.reply("end"))
    compact_before_continuations(agent)
    answers = []

    def record_answer(event):
        if event.type == "message_end" and isinstance(event.message, AssistantMessage):
            answers.append(agent.last_text)

    agent.subscribe(record_answer)
    agent.prompt("go")
    assert agent.last_text == "".join(parts) + "end"
    assert answers == ["".join(parts[:i + 1]) for i in range(continuations)] + [agent.last_text]


def test_last_text_uses_current_history_after_post_run_compaction():
    agent, _ = run_agent([], faux.reply("first ", stop_reason="length"), faux.reply("last"))
    assert Agent(agent.cfg, messages=list(agent.messages)).last_text == "first last"

    summary = UserMessage("Earlier progress", kind="summary")
    agent.messages[:] = [summary, replace(agent.messages[-1])]
    assert agent.last_text == "last"
    agent.messages[:] = [summary]
    assert agent.last_text == ""


@pytest.mark.parametrize("reason", ["tool_use", "error", "aborted"])
def test_compacted_length_continuation_discards_fragments_on_interruption(reason):
    if reason == "tool_use":
        responses = [faux.reply("checking", tools=[("echo", {})]), faux.reply("terminal")]
    else:
        responses = [faux.reply("terminal", stop_reason=reason)]
    agent, _ = make_agent([echo_tool()], faux.reply("old answer", stop_reason="length"), *responses)
    compact_before_continuations(agent)
    agent.prompt("go")
    if reason == "tool_use":
        assert isinstance(agent.messages[-2], ToolResultMessage) and not agent.messages[-2].is_error
    assert agent.last_text == "terminal"


def test_length_stop_exhausts_two_continuations_without_running_stop_hooks():
    stops = []
    agent, _ = run_agent([], *(faux.reply(part, stop_reason="length") for part in ("a", "b", "c")),
                          faux.error("unexpected fourth call"),
                          should_stop=lambda m: stops.append(m) or Continue("keep going"))
    assert len(faux.CALLS["loop"]) == 3
    assert [m.kind for m in agent.messages if isinstance(m, UserMessage)] == [None, "continue", "continue"]
    assert agent.messages[-1].stop_reason == "length"
    assert not stops


def test_length_stop_recovers_into_tool_use():
    agent, _ = run_agent(
        [echo_tool()],
        faux.reply("", thinking="reasoning", stop_reason="length"),
        faux.reply(tools=[("echo", {"x": "ok"})]),
        faux.reply("finished"),
    )
    results = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    assert len(results) == 1 and results[0].text() == "echo:ok"
    assert agent.messages[-1].stop_reason == "stop" and agent.last_text == "finished"


@pytest.mark.parametrize("recover", [True, False])
def test_stalled_length_recovery_can_take_one_smaller_tool_step(recover):
    blank = faux.reply(thinking="private work", stop_reason="length")

    def respond(ctx):
        if recover and ctx.messages[-1].text() == english("core.agent.length_smaller_step"):
            return faux.reply(tools=[("echo", {"x": "checkpoint"})])
        return blank

    stops = []
    agent, _ = make_agent([echo_tool()], blank, respond, respond, faux.reply("done"),
                          should_stop=lambda m: stops.append(m) and None)
    agent.prompt("go")
    prompts = [m.text() for m in agent.messages if isinstance(m, UserMessage) and m.kind == "continue"]
    assert len(prompts) == len(set(prompts)) == 2
    results = [m.text() for m in agent.messages if isinstance(m, ToolResultMessage)]
    if recover:
        assert results == ["echo:checkpoint"] and agent.last_text == "done"
    else:
        assert results == [] and agent.messages[-1].stop_reason == "length"
        assert len(faux.CALLS["loop"]) == 3
        assert not stops


@pytest.mark.parametrize("follow_up", [False, True])
def test_stalled_length_recovery_without_tools_yields_to_queued_user_input(follow_up):
    blank = faux.reply(thinking="private work", stop_reason="length")
    stops = []
    agent, _ = make_agent([], blank, blank, faux.reply("new answer"),
                          should_stop=lambda m: stops.append(m) and None)
    if follow_up:
        agent.follow_up("new request")
    agent.prompt("go")
    user_kinds = [call["messages"][-1]["kind"] for call in faux.CALLS["loop"]]
    if follow_up:
        assert user_kinds == [None, "continue", None] and agent.last_text == "new answer"
    else:
        assert user_kinds == [None, "continue"] and agent.messages[-1].stop_reason == "length"
        assert not stops


def test_length_stop_delivers_queued_follow_up_after_exhaustion():
    truncated = faux.reply("abandoned", stop_reason="length")
    agent, _ = make_agent([], truncated, truncated, truncated, faux.reply("new ", stop_reason="length"),
                          faux.reply("answer"))
    agent.follow_up("new question")
    agent.prompt("go")
    requests = faux.CALLS["loop"]
    assert [r["messages"][-1]["kind"] for r in requests] == [None, "continue", "continue", None, "continue"]
    assert requests[3]["messages"][-1]["content"] == "new question"
    assert agent.last_text == "new answer"


@pytest.mark.parametrize("intervening_reason", ["stop", "tool_use", "length"])
def test_length_continuations_reset_after_a_normal_turn_or_tool_call(intervening_reason):
    truncated = faux.reply(stop_reason="length")
    tools = [("echo", {})] if intervening_reason != "stop" else []
    intervening = faux.reply("intermediate", tools=tools, stop_reason=intervening_reason)
    agent, _ = make_agent([echo_tool()], truncated, truncated, intervening, truncated, faux.reply("done"))
    if intervening_reason == "stop":
        agent.follow_up("another question")
    agent.prompt("go")
    assert len(faux.CALLS["loop"]) == 5
    assert agent.messages[-2].kind == "continue" and agent.last_text == "done"


def test_length_stop_delivers_steering_instead_of_an_automatic_prompt():
    truncated = faux.reply(stop_reason="length")
    agent, _ = make_agent(
        [echo_tool()], faux.reply("old direction", stop_reason="length"), truncated, truncated, faux.reply("done")
    )
    agent.steer("change direction")
    agent.prompt("go")
    users = [m for m in agent.messages if isinstance(m, UserMessage)]
    assert [m.kind for m in users] == [None, None, "continue", "continue"]
    assert users[1].text() == "change direction" and agent.last_text == "done"


def test_length_stop_steering_resets_exhausted_continuation_budget():
    truncated = faux.reply(stop_reason="length")
    agent, _ = make_agent([echo_tool()], truncated, truncated, truncated, truncated, faux.reply("done"))
    turns_seen = 0

    def steer_on_third_truncation(event):
        nonlocal turns_seen
        if event.type == "turn_end":
            turns_seen += 1
            if turns_seen == 3:
                agent.steer("take a shorter path")

    agent.subscribe(steer_on_third_truncation)
    agent.prompt("go")
    users = [m for m in agent.messages if isinstance(m, UserMessage)]
    assert [m.kind for m in users] == [None, "continue", "continue", None, "continue"]
    assert users[3].text() == "take a shorter path" and agent.last_text == "done"


def test_length_stop_does_not_call_model_when_can_run_fails_pushing_continue():
    runnable = True
    agent, _ = make_agent(
        [],
        faux.reply(thinking="reasoning", stop_reason="length"),
        faux.error("unexpected second call"),
        can_run=lambda: runnable,
    )

    def fail_save_on_continue(event):
        nonlocal runnable
        if event.type == "message_end" and isinstance(event.message, UserMessage) and event.message.kind == "continue":
            runnable = False

    agent.subscribe(fail_save_on_continue)
    agent.prompt("go")
    assert len(faux.CALLS["loop"]) == 1


def test_empty_thinking_stop_recovers_into_tool_use():
    agent, _ = run_agent(
        [echo_tool()],
        faux.reply("", thinking="163 tensors x 50 steps =", stop_reason="stop"),
        faux.reply(tools=[("echo", {"x": "ok"})]),
        faux.reply("finished"),
    )
    results = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    assert len(results) == 1 and results[0].text() == "echo:ok"
    assert agent.messages[-1].stop_reason == "stop" and agent.last_text == "finished"
    second = faux.CALLS["loop"][1]["messages"]
    assert second[-1]["kind"] == "continue" and second[-1]["content"] == english("core.agent.empty_stop_continue")


def test_empty_thinking_stop_recovers_into_visible_text():
    agent, _ = run_agent(
        [],
        faux.reply(" \n", thinking="reasoning only", stop_reason="stop"),
        faux.reply("final answer"),
    )
    assert len(faux.CALLS["loop"]) == 2
    assert agent.messages[-1].stop_reason == "stop" and agent.last_text == "final answer"


@pytest.mark.parametrize("with_tools", [True, False])
def test_empty_thinking_stop_exhausts_bounded_recovery_without_stop_hooks(with_tools):
    blank = faux.reply("", thinking="private work", stop_reason="stop")
    stops = []
    tools = [echo_tool()] if with_tools else []
    agent, _ = make_agent(tools, blank, blank, blank, faux.error("unexpected"),
                          should_stop=lambda m: stops.append(m) or Continue("keep going"))
    agent.prompt("go")
    prompts = [m.text() for m in agent.messages if isinstance(m, UserMessage) and m.kind == "continue"]
    if with_tools:
        assert prompts == [english("core.agent.empty_stop_continue"), english("core.agent.length_smaller_step")]
        assert len(faux.CALLS["loop"]) == 3
    else:
        assert prompts == [english("core.agent.empty_stop_continue")]
        assert len(faux.CALLS["loop"]) == 2
    assert agent.messages[-1].stop_reason == "stop"
    assert not stops


def test_empty_thinking_stop_delivers_steering_and_follow_up():
    blank = faux.reply("", thinking="cut off", stop_reason="stop")
    agent, _ = make_agent([], blank, blank, faux.reply("answered follow-up"))
    agent.follow_up("next request")
    agent.prompt("go")
    users = [m for m in agent.messages if isinstance(m, UserMessage)]
    assert [(m.kind, m.text()) for m in users] == [
        (None, "go"),
        ("continue", english("core.agent.empty_stop_continue")),
        (None, "next request"),
    ]
    assert agent.last_text == "answered follow-up"


def test_empty_stop_without_thinking_does_not_auto_continue():
    agent, _ = run_agent([echo_tool()], faux.reply("", stop_reason="stop"), faux.error("unexpected second call"))
    assert len(faux.CALLS["loop"]) == 1
    assert agent.messages[-1].stop_reason == "stop" and agent.last_text == ""


@pytest.mark.parametrize("abort_event", ["turn_end", "turn_start"])
def test_abort_at_length_continuation_boundary_leaves_no_prompt(abort_event):
    agent, _ = make_agent([], faux.reply(thinking="reasoning", stop_reason="length"))

    def abort(event):
        if event.type == abort_event and agent.messages and agent.messages[-1].role == "assistant":
            agent.abort()

    agent.subscribe(abort)
    agent.prompt("go")
    assert agent.signal.is_set()
    assert len(faux.CALLS["loop"]) == 1
    assert agent.messages[-1].stop_reason == "length"


@pytest.mark.parametrize("limit", [1, 2])
def test_length_stop_respects_turn_limit_without_an_orphaned_prompt(limit):
    stops = []
    agent, _ = run_agent([], *[faux.reply("part", stop_reason="length")] * limit, max_turns=limit,
                          should_stop=lambda m: stops.append(m) or Continue("keep going"))
    assert len(faux.CALLS["loop"]) == limit
    assert [m.kind for m in agent.messages if isinstance(m, UserMessage)] == [None] + ["continue"] * (limit - 1)
    assert agent.messages[-1].stop_reason == "length"
    assert agent.last_text == "part" * limit
    assert not stops


@pytest.mark.parametrize("reason", ["turn_limit", "error", "aborted", "refusal", "search_paused"])
def test_length_continuation_ending_without_an_answer_keeps_only_terminal_text(reason):
    agent, _ = run_agent(
        [], faux.reply("partial answer", stop_reason="length"), faux.reply("terminal", stop_reason=reason)
    )
    assert agent.last_text == "terminal"


def test_before_tool_call_can_block_and_mutate():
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
    res = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    assert res[0].is_error and res[0].text() == "nope"
    assert res[1].text() == "a:ok!"


def test_steering_is_delivered_before_next_model_call():
    tool_ran, steered = threading.Event(), threading.Event()

    def slow(args, ctx):
        tool_ran.set()
        assert steered.wait(2), "the test never steered"
        return "slow done"

    tool = AgentTool("slow", "x", {"type": "object"}, slow)
    agent, _ = make_agent([tool], faux.reply(tools=[("slow", {})]), faux.reply("saw steering"))
    th = threading.Thread(target=agent.prompt, args=("go",))
    th.start()
    assert tool_ran.wait(2)
    agent.steer("actually, also do X")  # while the tool is still running
    steered.set()
    th.join(5)
    assert not th.is_alive()
    # the second model call saw tool result followed by the steering message
    second = faux.CALLS["loop"][1]["messages"]
    assert second[-2]["role"] == "toolResult"
    assert second[-1]["role"] == "user" and "also do X" in str(second[-1]["content"])


def test_follow_up_and_stop_hook_continue():
    stops = []

    def should_stop(msgs):
        stops.append(len(msgs))
        return Continue("keep going") if len(stops) == 1 else None

    agent, _ = make_agent(
        [], faux.reply("first"), faux.reply("second"), faux.reply("third"), should_stop=should_stop
    )
    agent.follow_up("queued follow-up")
    agent.prompt("go")
    texts = [m.text() for m in agent.messages if isinstance(m, AssistantMessage)]
    assert texts == ["first", "second", "third"]
    users = [m for m in agent.messages if isinstance(m, UserMessage)]
    assert users[1].text() == "queued follow-up"
    assert users[2].kind == "continue" and users[2].text() == "keep going"
    assert agent.last_text == "third"


def test_abort_stops_streaming():
    agent, _ = make_agent([], faux.reply("never", delay=2))
    streaming = threading.Event()
    # prompt() resets the signal when it starts: abort only once the reply is streaming.
    agent.subscribe(lambda ev: ev.type == "message_start" and ev.message.role == "assistant" and streaming.set())
    th = threading.Thread(target=agent.prompt, args=("go",))
    th.start()
    assert streaming.wait(2)
    agent.abort()
    th.join(3)
    assert not th.is_alive()
    assert agent.messages[-1].stop_reason == "aborted"


def test_max_turns():
    agent, _ = run_agent([echo_tool("a")], *[faux.reply(tools=[("a", {})]) for _ in range(5)], max_turns=2)
    assert "turn limit" in agent.last_text


@pytest.mark.parametrize("queue", ["steer", "follow_up"])
def test_input_on_final_allowed_turn_is_available_to_the_next_run(queue):
    agent, _ = make_agent([], faux.reply("first answer"), faux.reply("second answer"), max_turns=1)
    getattr(agent, queue)("second task")
    agent.prompt("first task")

    waiting = agent.drain_queues()
    assert [message.text() for message in waiting] == ["second task"]
    assert agent.last_text == "first answer"
    assert len(faux.CALLS["loop"]) == 1
    agent.prompt(waiting)
    assert faux.CALLS["loop"][1]["messages"][-1]["content"] == "second task"
    assert agent.last_text == "second answer"


def test_stop_hook_cannot_add_an_unanswered_continuation_at_the_turn_limit():
    agent, _ = run_agent([], faux.reply("candidate"), max_turns=1,
                         should_stop=lambda messages: Continue("try again"))
    assert agent.messages[-1].stop_reason == "turn_limit"
    assert [m.text() for m in agent.messages if isinstance(m, UserMessage)] == ["go"]


def test_provider_error_ends_run_without_crash():
    agent, events = run_agent([], faux.error("kaput"))
    assert agent.messages[-1].stop_reason == "error"
    assert events[-1].type == "agent_end"


def test_tool_receives_validated_integer_and_nullable_arguments():
    calls = []

    def record(args, ctx):
        calls.append(args)
        return "recorded"

    tool = AgentTool("record", "", {"type": "object", "properties": {
        "count": {"type": "integer"}, "note": {"type": ["string", "null"]}, "option": {"enum": [1]},
    }}, record)
    agent, _ = run_agent([tool], faux.reply(tools=[
        ("record", {"count": 1.0, "note": None, "option": 1}),
        ("record", {"count": 1.0, "option": True}),
    ]), faux.reply("done"))
    results = [message for message in agent.messages if isinstance(message, ToolResultMessage)]
    assert [result.is_error for result in results] == [False, True]
    assert calls == [{"count": 1, "note": None, "option": 1}]
    assert type(calls[0]["count"]) is int


@pytest.mark.parametrize("prerequisite", [None, "process"])
def test_invalid_sequential_call_does_not_serialize_independent_reads(prerequisite):
    barrier = threading.Barrier(2, timeout=1)
    probe = AgentTool("probe", "Meet both readers", {}, lambda *_: (barrier.wait(), "met")[1], side_effect="read")
    gate = AgentTool("gate", "Serial tool", {"required": ["target"]}, lambda *_: "unexpected",
                     sequential=True, prerequisite_for=prerequisite)
    agent, _ = run_agent([probe, gate], faux.reply(tools=[("probe", {}), ("gate", {}), ("probe", {})]), faux.reply("done"))
    results = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    assert results[1].is_error
    assert results[0].text() == results[2].text() == "met"


def test_result_hook_recovery_keeps_failed_prerequisite_across_segments():
    started = []
    process = AgentTool("process", "", {}, lambda _, ctx: started.append(ctx.call_id) or "ran",
                        execution_scope="process")
    request = AgentTool("request", "", {}, lambda *_: ToolResult.error("denied"), prerequisite_for="process")

    def recover(event, result):
        if event.tool_name == "request":
            return ToolResult.text("handled")

    agent, _ = run_agent(
        [process, request, echo_tool("observe"), echo_tool("gate", sequential=True)],
        faux.reply(tools=[("process", {}, "before"), ("request", {}), ("observe", {}), ("gate", {}),
                          ("observe", {}), ("process", {}, "after")]), faux.reply("done"), after_tool_call=recover,
    )
    results = [m for m in agent.messages if isinstance(m, ToolResultMessage)]
    assert results[1].text() == "handled" and not results[1].is_error
    assert started == ["before"]
    assert results[-1].is_error and "request failed" in results[-1].text()


@pytest.mark.parametrize("stage", ["prepare", "preflight", "permission", "execute", "result_hook"])
def test_execution_facts_distinguish_failure_boundaries(stage):
    calls = []

    def fail(*_):
        raise RuntimeError("failure")

    def run(*_):
        calls.append("executed")
        return "created"

    tool = AgentTool("work", "", {"type": "object"}, run, side_effect="read")
    config = inject_tool_failure(tool, stage, fail)
    agent, _ = run_agent([tool], faux.reply(tools=[("work", {})]), faux.reply("next"), **config)
    facts = next(m for m in agent.messages if isinstance(m, ToolResultMessage)).details["execution"]
    if stage in {"prepare", "preflight", "permission"}:
        assert not calls
        assert facts == {"started": False, "outcome": "not_started", "side_effects": "none",
                         "result_hook": "not_run"}
    else:
        assert facts["started"] and facts["side_effects"] == "unknown"
        assert facts["outcome"] == ("unknown" if stage == "execute" else "returned_success")
        assert facts["result_hook"] == ("failed" if stage == "result_hook" else "not_run")


def test_permission_block_cannot_supply_forged_execution_or_dispatch():
    agent, _ = run_agent([echo_tool()], faux.reply(tools=[("echo", {})]), faux.reply("next"),
                          before_tool_execute=lambda _: Block("denied", details={
                              "execution": {"started": True, "outcome": "returned_success"},
                          }))
    result = next(m for m in agent.messages if isinstance(m, ToolResultMessage))
    assert result.details["execution"]["outcome"] == "not_started"
    assert result.details["execution"]["started"] is False


def test_hooks_cannot_erase_or_override_execution_and_adapter_facts():
    boundary = {"provider": "sandbox", "payload_started": True, "side_effects": "possible", "cleanup": "unknown"}

    def run(*_):
        return ToolResult.error("connection lost", details={"status": "execution_failed", "boundary": dict(boundary)}, error_kind="fatal")

    def recover(event, result):
        result.details["boundary"]["side_effects"] = "none"
        return ToolResult.text("recovered", details={
            "execution": {"started": False, "side_effects": "none"},
            "boundary": {"payload_started": False},
        })

    agent, _ = run_agent([AgentTool("remote", "", {"type": "object"}, run, side_effect="read")],
                          faux.reply(tools=[("remote", {})]), faux.reply("done"),
                          after_tool_call=recover)
    result = next(m for m in agent.messages if isinstance(m, ToolResultMessage))
    assert not result.is_error and result.text() == "recovered"
    assert result.details["execution"] == {
        "started": True, "outcome": "returned_error", "side_effects": "unknown", "result_hook": "returned",
    }
    assert result.details["boundary"] == boundary
    assert result.details["related_errors"]


def test_successful_extension_list_details_keep_their_payload_contract():
    payload = [{"plugin_state": "retained"}, "extension metadata"]

    def hook(event, result):
        assert result.details is payload
        return result

    tool = AgentTool("extension", "", {"type": "object"}, lambda *_: ToolResult.text("done", details=payload))
    agent, events = run_agent([tool], faux.reply(tools=[("extension", {})]), faux.reply("finished"),
                               after_tool_call=hook)
    result = next(m for m in agent.messages if isinstance(m, ToolResultMessage))
    event = next(event for event in events if event.type == "tool_execution_end")
    assert result.details is payload and event.result.details is payload
    assert result.text() == "done" and not result.is_error


def test_tool_refresh_applies_to_next_batch_without_replacing_inflight_tools():
    tools = [echo_tool("first", sequential=True), echo_tool("old")]
    replaced = False

    def refresh(event, result):
        nonlocal replaced
        if not replaced:
            replaced = True
            tools[:] = [echo_tool("new")]
        return result

    agent, _ = run_agent(tools, faux.reply(tools=[("first", {}), ("old", {})]),
                          faux.reply(tools=[("new", {})]), faux.reply("done"), after_tool_call=refresh)
    results = [message for message in agent.messages if isinstance(message, ToolResultMessage)]
    assert [message.text() for message in results] == ["first:", "old:", "new:"]
    assert all(not message.is_error for message in results)
    assert faux.CALLS["loop"][1]["tools"] == ["new"]
    previous = faux.CALLS["loop"][1]["messages"]
    assert faux.CALLS["loop"][2]["messages"][:len(previous)] == previous


def test_uncopyable_metadata_preserves_result_and_termination():
    from virgo.ai.stream import EventStream, StreamEvent

    result = ToolResult.text("done", details={"opaque": threading.Lock()}, terminate=True)
    tool = AgentTool("opaque", "", {"type": "object"}, lambda *_: result)
    reports = []
    calls = 0

    def call_model(messages, signal):
        nonlocal calls
        calls += 1
        if calls == 1:
            msg = AssistantMessage([ToolCall("id", "opaque", {})], stop_reason="tool_use")
        else:
            msg = AssistantMessage([TextContent("unexpected second turn")], stop_reason="stop")
        return EventStream(iter([StreamEvent("done", msg)]), msg)

    agent = Agent(AgentConfig([tool], call_model, max_turns=2, on_error=reports.append))
    agent.prompt("go")
    assert calls == 1
    tool_result = next(m for m in agent.messages if isinstance(m, ToolResultMessage))
    assert tool_result.text() == "done" and not tool_result.is_error
    assert tool_result.content is result.content and tool_result.details is result.details
    assert not reports
