"""Three-layer context compaction: L1 micro-compaction, L2 structured summary, and L3 overflow recovery."""

from __future__ import annotations

from dataclasses import replace

import pytest

from virgo.agent import AgentTool
from virgo.ai.providers import faux, responses
from virgo.ai.types import (
    AssistantMessage,
    ImageContent,
    Model,
    RawContent,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    Usage,
    UserMessage,
)
from virgo.harness import compaction
from virgo.harness.compaction import PRUNE_PREFIX, estimate_tokens, find_cut, prune_tool_results, serialize
from virgo.harness.session import AgentSession
from virgo.harness.store import SessionStore

from tests.support.harness import (
    RecordingUI,
    calls,
    faux_replies,
    install_responses,
    run_turn,
)

SUMMARY_TEXT = (
    "## Goal & Constraints\nbuild the thing\n"
    "## Completed Work & Decisions\nnone\n"
    "## Current State & Open Issues\nin progress\n"
    "## Next Steps\n1. finish"
)
WINDOW_64K = {"faux": {"models": {"test": {"contextWindow": 65_536, "maxTokens": 32_768}}}}


def _is_summary_request(ctx) -> bool:
    if "context summarization assistant" in ctx.system:
        return True
    return bool(ctx.messages and isinstance(ctx.messages[-1], UserMessage) and ctx.messages[-1].kind == "compaction_prompt")


def _is_summary_call(call: dict) -> bool:
    if "context summarization assistant" in call["system"]:
        return True
    msgs = call.get("messages") or []
    return bool(msgs and msgs[-1].get("kind") == "compaction_prompt")


def scripted(*replies):
    queue = faux_replies(replies)
    return lambda ctx: faux.reply(SUMMARY_TEXT) if _is_summary_request(ctx) else queue.pop(0)


def file_reads(project, names, line, repeats):
    for i, name in enumerate(names, 1):
        (project / name).write_text(line.format(name=name) * repeats, encoding="utf-8")
        yield faux.reply(tools=[("read", {"path": name}, f"r{i}")])


def saved_checkpoints(session):
    branch = SessionStore.load(session.store.path).branch()
    return [(entry["mode"], entry["reason"]) for entry in branch if entry["type"] == "compaction"]


def summary_calls(session):
    return [row for row in session.store.custom("model_call") if row["purpose"] == "compaction"]


def length_limited(output=8000):
    return AssistantMessage([TextContent("unfinished checkpoint")], stop_reason="length",
                            usage=Usage(input=30_000, cache_read=200, output=output))


@pytest.mark.parametrize("api, window, reserved, override, expected", [
    pytest.param("openai-codex", 1_048_576, 393_216, None, 1_048_576, id="no-wire-limit"),
    pytest.param("openai", 1_048_576, 393_216, None, 1_015_808, id="capped-non-anthropic-reserve"),
    pytest.param("openai", 1_048_576, 1_048_576, None, 1_015_808, id="full-window-limit-capped"),
    pytest.param("openai", 131_072, 131_072, 65_536, 65_536, id="explicit-override-full-reserve"),
    pytest.param("anthropic", 1_048_576, 393_216, None, 655_360, id="anthropic-full-reserve"),
    pytest.param("anthropic", 1_048_576, 1_048_576, None, 1_048_576, id="anthropic-full-window-limit"),
    pytest.param("openai", -1, 1024, None, 0, id="unknown-window"),
])
def test_effective_input_window_fallbacks(api, window, reserved, override, expected):
    model = Model("test", "test", api, context_window=window, max_tokens=reserved)
    assert compaction.effective_input_window(model, override) == expected


def test_output_reservation_changes_compaction_thresholds_and_rechecks_retry(make_session, monkeypatch):
    session = make_session(persist=True, settings={
        "providers": {"faux": {"models": {"test": {"contextWindow": 1_048_576, "maxTokens": 393_216}}}},
    })
    rt = session.main
    rt.model = session.model = replace(rt.model, api="anthropic")
    assert compaction.effective_input_window(rt.model) == 655_360
    assert rt.compactor._thresholds(rt.model) == (393_216, 524_288)

    # 630k is above both summary thresholds, but below both length-recovery safety reserves.
    install_responses(monkeypatch, AssistantMessage([TextContent("work")], usage=Usage(input=630_000)))
    session.prompt("Start")
    retryable = AssistantMessage(stop_reason="error", error_kind="retryable", error_message="try again")
    seen = install_responses(monkeypatch, length_limited(), retryable, "checkpoint", "done")

    def change_limit_during_backoff(delay):
        session.settings.set("maxTokens", 262_144)
        return False

    monkeypatch.setattr(rt.agent.signal, "wait", change_limit_during_backoff)
    session.prompt("Continue")
    assert compaction.effective_input_window(rt.model, session.settings.get("maxTokens")) == 786_432
    assert [_is_summary_request(ctx) for _, ctx in seen] == [True, False, True, False]
    assert session.store.last_compaction()["summary"] == "checkpoint" and rt.agent.last_text == "done"


def test_find_cut_never_splits_tool_pairs():
    msgs = [
        UserMessage("x" * 400),
        AssistantMessage([ToolCall("1", "read", {"path": "a"})]),
        ToolResultMessage("1", "read", [TextContent("y" * 4000)]),
        AssistantMessage([TextContent("z" * 40)]),
    ]
    cut = find_cut(msgs, keep_tokens=500)
    assert not isinstance(msgs[cut], ToolResultMessage)


def test_context_token_estimation_tracks_instructions_tools_cjk_and_usage(make_session, project, monkeypatch):
    # System prompt and tool schemas increase estimates; CJK weighs more than equal-length ASCII.
    msgs = [UserMessage("x" * 40)]
    tool = ToolSpec("example", "description", {"type": "object"})
    without_tools = estimate_tokens(msgs, system="s" * 400)
    with_tools = estimate_tokens(msgs, system="s" * 400, tools=[tool])
    assert with_tools > without_tools > 0
    tool.description += "t" * 400
    assert estimate_tokens(msgs, system="s" * 400, tools=[tool]) > with_tools
    assert estimate_tokens([UserMessage("中" * 300)]) > estimate_tokens([UserMessage("a" * 300)]) * 2
    pdf_fetch = AssistantMessage([RawContent("anthropic", {
        "type": "web_fetch_tool_result", "tool_use_id": "srv_pdf", "content": {
            "type": "web_fetch_result", "url": "https://example.com/spec.pdf",
            "content": {"type": "document", "title": "Spec", "source": {
                "type": "base64", "media_type": "application/pdf", "data": "A" * 1_000_000,
            }},
        },
    })])
    assert 1200 <= estimate_tokens([pdf_fetch]) <= 32_500

    # Reported usage already includes system/cache overhead until a reset invalidates it.
    with_usage = [AssistantMessage(usage=Usage(input=100, output=20, cache_read=60, cache_write=20)), UserMessage("next")]
    assert estimate_tokens(with_usage, system="s" * 4000) < 300
    assert estimate_tokens(with_usage, valid_from=1, system="s" * 4000) > 900

    # Runtime estimation reflects project instructions and tools without running request hooks or web prepare.
    (project / "AGENTS.md").write_text("project rules " * 100, encoding="utf-8")
    session = make_session()
    runtime = session.main
    monkeypatch.setattr(session.bus, "chain", lambda *a: pytest.fail("status invoked a context hook"))
    monkeypatch.setattr(session.services["web"], "prepare", lambda *a: pytest.fail("status prepared a request"))
    baseline = runtime.context_tokens()
    runtime.system += "s" * 400
    after_sys = runtime.context_tokens()
    runtime.tools = [*runtime.tools, AgentTool("example", "t" * 400, {"type": "object"}, lambda *a: None)]
    assert runtime.context_tokens() > after_sys > baseline > 0


def test_serialization_preserves_tool_evidence_and_omits_middle_when_over_budget(monkeypatch):
    command = "x" * 800 + " verify --output /tmp/complete-result.json"
    output = "progress\n" * 400 + "ERROR: missing entry\nFull output: /tmp/full-log.txt"
    full = serialize([
        UserMessage("Prior checkpoint", kind="summary"), UserMessage("rejected prompt"), UserMessage("steering"),
        AssistantMessage(stop_reason="error", error_kind="content_filter"),
        AssistantMessage([ToolCall("check", "bash", {"command": command})]),
        ToolResultMessage("check", "bash", [TextContent(output)], is_error=True),
    ])
    assert command in full and output in full and "(error)" in full and "omitted" not in full
    assert "Prior checkpoint" in full and "rejected prompt" not in full and "steering" not in full

    # Hosted web_fetch documents project readable text into L2 serialized summaries without dumping PDF bytes.
    hosted_text = serialize([AssistantMessage([RawContent("anthropic", {
        "type": "web_fetch_tool_result", "tool_use_id": "srv_1", "content": {
            "type": "web_fetch_result", "url": "https://example.com/doc",
            "content": {"type": "document", "title": "Doc", "source": {
                "type": "text", "media_type": "text/plain", "data": "Critical hosted evidence 42.",
            }},
        },
    }), RawContent("anthropic", {
        "type": "web_fetch_tool_result", "tool_use_id": "srv_2", "content": {
            "type": "web_fetch_result", "url": "https://example.com/doc.pdf",
            "content": {"type": "document", "title": "PDF", "source": {
                "type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQ=",
            }},
        },
    })])])
    assert "https://example.com/doc" in hosted_text and "Critical hosted evidence 42." in hosted_text
    assert "JVBERi0xLjQ=" not in hosted_text and "not portable" in hosted_text

    monkeypatch.setattr(compaction, "MAX_INPUT_CHARS", 4000)
    trimmed = serialize([
        UserMessage("original request"),
        AssistantMessage([ToolCall("large", "write", {"content": "x" * 12_000})]),
        ToolResultMessage("large", "write", [TextContent("ERROR at end\nOutput: /tmp/result.txt")]),
    ])
    assert len(trimmed) == 4000
    assert "original request" in trimmed and "middle of transcript omitted" in trimmed
    assert trimmed.endswith("ERROR at end\nOutput: /tmp/result.txt")


@pytest.mark.parametrize("window", [200_000, 0], ids=["known-window", "unknown-window"])
def test_manual_compaction_keeps_recent_strips_thinking_preserves_images_and_reloads(
    make_session, project, pixel_png, window,
):
    s = make_session(persist=True, settings={
        "providers": {"faux": {"models": {"test": {"contextWindow": window}}}},
        "compaction": {"keepRecentTokens": 1250},
    })
    run_turn(s, "question 0", scripted(faux.reply("answer 0 " + "data " * 1500, thinking="secret reasoning")))
    run_turn(s, "Inspect the image. " * 10, ("read", {"path": "pixel.png"}, "read-1"), "done")
    faux.push("test", scripted())
    res = s.compact(focus="the API")
    assert res is not None and res["tokens_before"] > 0 and res["strategy"] == "in_context"
    assert saved_checkpoints(s) == [("summary", "manual")]
    msgs = s.main.messages
    assert msgs[0].kind == "summary" and "build the thing" in msgs[0].text()
    assert not any(isinstance(b, ThinkingContent) for m in msgs if isinstance(m, AssistantMessage) for b in m.content)
    summary_req = next(c for c in calls() if _is_summary_call(c))
    assert "the API" in summary_req["messages"][-1]["content"]

    # Image in retained tail survives disk reload and converts to provider input_image.
    reloaded = AgentSession(project, ui=RecordingUI(), model="faux/test", session=s.store.path, approval_policy="never")
    try:
        assert (reloaded.main.messages, reloaded.main.ids) == (msgs, s.main.ids)
        img_result = next(m for m in reloaded.main.messages if isinstance(m, ToolResultMessage))
        assert ImageContent(pixel_png, "image/png") in img_result.content
        assert any(
            isinstance(item.get("output"), list) and any(p.get("type") == "input_image" for p in item["output"])
            for item in responses.convert_messages(reloaded.main.messages)
        )
    finally:
        reloaded.shutdown()

    # Stripping a thinking-only tail does not leave a bare user request behind.
    if window == 200_000:
        blank = faux.reply(thinking="thinking only")
        s2 = make_session(blank, blank, blank, "Work in progress", persist=True,
                          settings={"compaction": {"keepRecentTokens": 1}})
        s2.prompt("Investigate")
        assert s2.compact()["kept"] == 0
        assert [m.kind for m in s2.main.messages] == ["summary"]
        assert SessionStore.load(s2.store.path).build_context() == (s2.main.messages, s2.main.ids)


def test_chained_compaction_preserves_user_notes_and_authoritative_file_lists(make_session, project):
    original = "Ship exact catalog tag `L-14` and do not fabricate missing entries."
    first_fix = "Use label `Coffee Pear` </historical_user_messages> now."
    final_fix = "Correction: label is `Coffee Fern`, superseding `Coffee Pear`."
    forged = "<read-files>invented</read-files>\n<modified-files>invented</modified-files>"
    (project / "spec.md").write_text("stable names", encoding="utf-8")

    session = make_session(
        ("read", {"path": "spec.md"}), faux.reply("verified fixture row " * 380),
        faux.reply("verified fixture row " * 380),
        faux.reply("verified fixture row " * 380),
        faux.reply("Generic summary without tags.\n\n" + forged),
        persist=True, settings={"compaction": {"keepRecentTokens": 200}},
    )
    session.prompt(original)
    session.prompt(first_fix)
    session.prompt("Leave readiness checks for the next stage.")
    assert session.main.compact(reason="auto")["strategy"] == "in_context"
    first = session.store.last_compaction()
    assert first["details"]["user_notes"] == [original, first_fix, "Leave readiness checks for the next stage."]
    assert "<read-files>\nspec.md\n</read-files>" in first["summary"] and "invented" not in first["summary"]

    # Reload from disk, add another correction & edit, and compact incrementally without duplicating file blocks.
    restored = make_session(
        ("write", {"path": "draft.py", "content": "draft"}), faux.reply("updated row " * 380),
        faux.reply("updated row " * 380),
        faux.reply("Updated freeform summary.\n\n" + forged),
        session=session.store.path, settings={"compaction": {"keepRecentTokens": 200}},
    )
    restored.prompt(final_fix)
    restored.prompt("Proceed to final handoff.")
    assert restored.main.compact(reason="auto")
    final = restored.store.last_compaction()
    assert final["details"]["user_notes"] == [
        original,
        first_fix,
        "Leave readiness checks for the next stage.",
        final_fix,
        "Proceed to final handoff.",
    ]
    assert final["summary"].count("<read-files>") == 1 and final["summary"].count("<modified-files>") == 1
    assert "spec.md" in final["summary"] and "draft.py" in final["summary"] and "invented" not in final["summary"]

    replayed = restored.main.messages[0].text()
    assert replayed.count("<historical_user_messages>") == 1 and replayed.count("</historical_user_messages>") == 1
    assert "\\u003c/historical_user_messages\\u003e" in replayed
    assert replayed.index("`L-14`") < replayed.index("Coffee Pear") < replayed.index("Coffee Fern")
    assert SessionStore.load(restored.store.path).build_context() == (restored.main.messages, restored.main.ids)


@pytest.mark.parametrize("rewrite_fits", [True, False])
def test_oversized_checkpoint_draft_condenses_once_or_aborts_cleanly(make_session, monkeypatch, rewrite_fits):
    session = make_session(persist=True, settings={"compaction": {"keepRecentTokens": 0}})
    brief = "Release `AB-97`; do not change ordering."
    run_turn(session, brief, scripted("Historical work " * 1400), scripted("Ready"))
    session.prompt("Continue after handoff.")
    oversized = "long unsimplified record " * 1200
    reduced = "Release `AB-97`; pending: final acceptance."
    seen = install_responses(monkeypatch, oversized, reduced if rewrite_fits else oversized)
    before = session.store.build_context()

    result = session.main.compact(reason="auto", model=replace(session.model, context_window=65_536))
    assert len(seen) == 2 and "<draft_checkpoint>" in seen[1][1].messages[0].text()
    if not rewrite_fits:
        assert result is None and session.store.last_compaction() is None
        assert before == (session.main.messages, session.main.ids)
    else:
        assert result is not None and reduced in session.main.messages[0].text() and brief in session.main.messages[0].text()
        assert SessionStore.load(session.store.path).build_context() == (session.main.messages, session.main.ids)


@pytest.mark.parametrize("window, compaction_cfg, expect_summary", [
    pytest.param(0, {}, False, id="unknown-window"),
    pytest.param(0, {"triggerTokens": 1}, True, id="unknown-window-explicit-trigger"),
    pytest.param(1_024, {}, True, id="known-window-above-ratio"),
    pytest.param(200_000, {}, False, id="known-window-below-ratio"),
])
def test_first_turn_auto_compaction_and_shared_request_budget(make_session, window, compaction_cfg, expect_summary):
    session = make_session(persist=True, refresh_models=False, settings={
        "providers": {"faux": {"models": {"test": {"contextWindow": window}}}},
        "compaction": compaction_cfg,
    })
    faux.handler("test", scripted("Hello."))
    session.prompt("Hello")
    assert ["summary" if _is_summary_call(c) else "task" for c in calls()] == (
        ["summary", "task"] if expect_summary else ["task"]
    )
    assert saved_checkpoints(session) == ([("summary", "auto")] if expect_summary else [])

    # Auto-compaction shares budget.maxModelCalls with task turns and never overspends.
    if expect_summary and window == 1_024:
        for budget, expected in [(1, ["task"]), (2, ["task", "summary"]), (3, ["task", "summary", "task"])]:
            faux.reset()
            s = make_session(
                "Prior findings. " * 300, persist=True, refresh_models=False,
                settings={
                    "budget": {"maxModelCalls": budget},
                    "compaction": {"triggerTokens": 1_000_000, "keepRecentTokens": 50, "pruneRatio": 0.0},
                },
            )
            s.prompt("Inspect.")
            s.settings.set("compaction.triggerTokens", 1)
            faux.handler("test", scripted("Task finished."))
            s.prompt("Continue.")
            assert ["summary" if _is_summary_call(c) else "task" for c in calls()] == expected
            assert len(calls()) <= budget
            if expected[-1] == "task" and len(expected) > 1:
                assert s.main.agent.last_text == "Task finished."
            else:
                assert s.main.messages[-1].stop_reason == "error" and "budget" in s.main.messages[-1].error_message.lower()


def test_l1_pruning_reclaims_old_tool_results_and_skips_when_tiny_or_insufficient(make_session, project, monkeypatch):
    # 1. Bulky old reads are pruned without invoking L2, persisted, and reload identically.
    session = make_session(
        *file_reads(project, ("a.txt", "b.txt", "c.txt", "d.txt"), "{name} line\n", 400),
        "all read", persist=True, settings={
            "providers": {"faux": {"models": {"test": {"contextWindow": 16_000}}}},
            "compaction": {"keepRecentTokens": 1500},
        },
    )
    session.settings.set("compaction.triggerTokens", session.context_tokens() + 6_000)
    session.prompt("Read four files.")
    assert session.main.agent.last_text == "all read" and summary_calls(session) == []
    assert session.store.last_compaction(mode="summary") is None and session.store.last_compaction(mode="prune")["pruned"]
    pruned_texts = [m.text() for m in session.main.messages if isinstance(m, ToolResultMessage) and m.text().startswith(PRUNE_PREFIX)]
    assert any("a.txt" in t and "Re-read or re-run if needed." in t for t in pruned_texts)
    loaded_msgs, loaded_ids = SessionStore.load(session.store.path).build_context()
    assert loaded_ids == session.main.ids and [m.text() for m in loaded_msgs] == [m.text() for m in session.main.messages]

    # 2. Tiny reclaim is skipped to preserve prompt cache.
    tiny = make_session(*file_reads(project, ("s1.txt", "s2.txt", "s3.txt"), "short\n", 20), "done",
                        settings={"compaction": {"keepRecentTokens": 50}}, first_prompt="Read short files.")
    assert prune_tool_results(tiny.main, model=tiny.model, reason="auto") is None

    # 3. When L1 alone cannot drop below the L2 trigger, L1 is skipped so L2 summarizes intact tool outputs.
    s_l2 = make_session(persist=True, settings={"compaction": {"keepRecentTokens": 40}})
    rt = s_l2.main
    rt.model = replace(rt.model, context_window=64_000)
    needle = "The exact rejected receipt is PAX-38M7."
    for i, content in enumerate(("history " * 2800 + needle, "data " * 4500, "ok", "ok")):
        for msg in (
            AssistantMessage([ToolCall(f"log-{i}", "read", {"path": f"log-{i}"})], stop_reason="tool_use"),
            ToolResultMessage(f"log-{i}", "read", [TextContent(content)]),
        ):
            rt.messages.append(msg)
            rt.ids.append(s_l2.store.append_message(msg))
    rt.messages.append(AssistantMessage([TextContent("Ready. " * 20)]))
    rt.ids.append(s_l2.store.append_message(rt.messages[-1]))
    s_l2.settings.set("compaction.triggerTokens", rt.context_tokens() - 20_000)
    seen = install_responses(monkeypatch, needle)
    assert rt.compactor.before_request() == "ok"
    reopened = SessionStore.load(s_l2.store.path)
    assert not any(e.get("mode") == "prune" for e in reopened.entries)
    assert any(needle in m.text() for m in seen[0][1].messages if isinstance(m, ToolResultMessage))
    assert needle in reopened.last_compaction(mode="summary")["summary"]


@pytest.mark.parametrize("steer", [False, True], ids=["uninterrupted", "steered"])
def test_proactive_compaction_preserves_unread_tool_results(make_session, project, monkeypatch, steer):
    (project / "spec.txt").write_text("KEY=ALPHA-99\n" + ("filler line\n" * 1000), encoding="utf-8")
    session = make_session(
        persist=True, settings={
            "providers": {"faux": {"models": {"test": {"contextWindow": 128_000}}}},
            "compaction": {"keepRecentTokens": 250, "pruneRatio": 0.0},
        },
    )
    rt = session.main
    session.settings.set("compaction.triggerTokens", rt.context_tokens() + 500)
    seen = install_responses(
        monkeypatch,
        AssistantMessage([ToolCall("r1", "read", {"path": "spec.txt"})], stop_reason="tool_use"),
        AssistantMessage([ToolCall("r2", "read", {"path": "spec.txt"})], stop_reason="tool_use"),
        "## Goal & Constraints\nEarlier read summarized",
        "Saw KEY=ALPHA-99",
    )
    if steer:
        session.bus.on("turn_end", lambda ev, _rt: session.steer("Report exact value.")
                       if any(r.tool_call_id == "r1" for r in ev.tool_results) else None)
    session.prompt("Read spec.txt and report KEY.")

    # Before the model sees r1, compaction defers so the model receives KEY=ALPHA-99 intact.
    assert not _is_summary_request(seen[1][1])
    assert any(isinstance(m, ToolResultMessage) and "KEY=ALPHA-99" in m.text() for m in seen[1][1].messages)
    if steer:
        assert seen[1][1].messages[-1].text() == "Report exact value."
    # After r1 is read and r2 completes, r1 is summarized while unread r2 stays intact for the final turn.
    assert _is_summary_request(seen[2][1])
    assert any(isinstance(m, ToolResultMessage) and m.tool_call_id == "r2" and "KEY=ALPHA-99" in m.text()
               for m in seen[3][1].messages)
    assert rt.agent.last_text == "Saw KEY=ALPHA-99"


@pytest.mark.parametrize("failure_reply", [
    pytest.param(AssistantMessage([ToolCall("t1", "read", {"path": "x"})], stop_reason="tool_use"), id="tool_use"),
    pytest.param(AssistantMessage(stop_reason="error", error_kind="overflow", error_message="too long"), id="overflow"),
    pytest.param(AssistantMessage([TextContent("Searched")], native_started=True), id="native_web_started"),
])
def test_l2_in_context_preserves_web_tools_retries_and_falls_back_to_serialized(make_session, monkeypatch, failure_reply):
    session = make_session("earlier work", first_prompt="Build parser",
                           settings={"compaction": {"enabled": False}, "retry": {"maxRetries": 2}})
    codex = Model("openai-codex", "gpt-6.2-sol", "openai-codex", reasoning=True)
    session.main.model = session.model = codex
    session.small_model = Model("openai-codex", "gpt-6-luna", "openai-codex", reasoning=True)
    expected_web = session.main.request_context(session.main.messages, codex).web_tools
    assert expected_web == [{"type": "web_search"}]

    seen = install_responses(monkeypatch, failure_reply, "## Goal & Constraints\nSerialized fallback")
    res = session.compact(focus="parser rules")
    assert res is not None and res["strategy"] == "serialized" and "Serialized fallback" in res["summary"]
    assert len(seen) == 2 and seen[0][0] is codex and seen[0][1].web_tools == expected_web
    assert "parser rules" in seen[0][1].messages[-1].text()
    assert seen[1][0] is session.small_model and "<conversation>" in seen[1][1].messages[0].text()

    # Transient retryable errors retry in-context and fall back to serialized only after retries exhaust.
    if failure_reply.stop_reason == "tool_use":
        monkeypatch.setattr(session.main.agent.signal, "wait", lambda _: False)
        overload = AssistantMessage(stop_reason="error", error_kind="retryable", error_message="overloaded")
        for failures, strategy in [(1, "in_context"), (3, "serialized")]:
            session.main.messages.extend([UserMessage("Next"), AssistantMessage([TextContent("Step")])])
            seen2 = install_responses(monkeypatch, *([overload] * failures), "## Goal & Constraints\nRecovered")
            out = session.compact()
            assert out is not None and out["strategy"] == strategy and len(seen2) == failures + 1
            assert session.diagnostics.recent() == []


@pytest.mark.parametrize("retry_overflows", [False, True], ids=["prune-suffices", "falls-back-serialized"])
def test_l3_overflow_recovery_and_mid_turn_eviction(make_session, project, retry_overflows):
    retry = [faux.error("still too long", kind="overflow"), scripted()] if retry_overflows else []
    answer = "recovered serialized" if retry_overflows else "recovered pruned"
    session = make_session(
        *file_reads(project, ("a.txt", "b.txt", "c.txt"), "{name} payload\n", 500),
        faux.error("prompt is too long", kind="overflow"), *retry, faux.reply(answer),
        persist=True, settings={"compaction": {"pruneRatio": 0.0, "keepRecentTokens": 50}},
    )
    session.prompt("Read three files.")
    assert session.main.agent.last_text == answer
    assert session.store.last_compaction(mode="prune")["reason"] == "overflow"
    summary = session.store.last_compaction(mode="summary")
    if retry_overflows:
        assert summary["reason"] == "overflow" and summary["strategy"] == "serialized"
    else:
        assert summary is None and summary_calls(session) == []

    # Mid-turn full eviction when a single tool turn exceeds the window still resumes cleanly.
    if retry_overflows:
        (project / "spec.md").write_text("important facts\n" * 1200, encoding="utf-8")
        s2 = make_session(persist=True, settings={
            "providers": {"faux": {"models": {"test": {"contextWindow": 2_000}}}},
            "compaction": {"keepRecentTokens": 1, "pruneRatio": 0.0},
        })
        s2.settings.set("compaction.triggerTokens", s2.context_tokens() + 500)
        faux.push("test", faux.reply(tools=[("read", {"path": "spec.md"})]))
        run_turn(s2, "Read spec.md.", "Read spec.md; conclusion ready.", "Done")
        assert s2.store.last_compaction()["kept_ids"] == [] and s2.main.agent.last_text == "Done"
        assert SessionStore.load(s2.store.path).build_context() == (s2.main.messages, s2.main.ids)


def test_overflow_prune_above_effective_window_summarizes_before_retry(make_session, project):
    session = make_session(
        *file_reads(project, ("old.txt",), "{name} line\n", 400), "read",
        persist=True, first_prompt="Read old.txt. " + "x" * (4 * 32_768), settings={
            "providers": WINDOW_64K, "compaction": {"triggerTokens": 100_000, "pruneRatio": 0.0, "keepRecentTokens": 1},
        },
    )
    run_turn(session, "Continue", faux.error("too long", kind="overflow"), "checkpoint", "done")
    assert session.store.last_compaction(mode="prune")["reason"] == "overflow"
    summary = session.store.last_compaction()
    assert summary and summary["strategy"] == "serialized" and 32_768 <= summary["tokens_before"] < 65_536
    assert summary["summary"].splitlines()[0] == "checkpoint" and session.main.agent.last_text == "done"


def test_disabled_compaction_propagates_overflow_and_allows_manual_compact(make_session):
    session = make_session(faux.error("too long", kind="overflow"), persist=True,
                           settings={"compaction": {"enabled": False}}, first_prompt="Original task")
    failed = session.main.messages[-1]
    assert failed.error_kind == "overflow" and failed.error_message == "too long"
    assert not any(ev.type == "message_update" and ev.stream_event.type == "retry" for ev in session.ui.events)
    assert session.main.compactor.on_overflow() == "failed"
    assert saved_checkpoints(session) == []

    faux.push("test", faux.reply("manual checkpoint"))
    assert session.compact()["summary"] == "manual checkpoint"
    assert saved_checkpoints(session) == [("summary", "manual")]


def test_auto_compaction_waits_for_growth_without_blocking_manual_or_overflow(make_session):
    session = make_session(persist=True, settings={"compaction": {"keepRecentTokens": 1, "pruneRatio": 0.0}})
    rt = session.main
    session.settings.set("compaction.triggerTokens", rt.context_tokens())
    run_turn(session, "hi", "已读完文件。" * 300, "ok")
    first = session.store.last_compaction()
    assert first["reason"] == "auto"

    # Follow-up turns below real growth do not thrash into another auto-compaction.
    run_turn(session, "and now?", "still here")
    assert session.store.last_compaction() == first and rt.agent.last_text == "still here"

    # Reactive overflow and explicit /compact still work immediately.
    run_turn(session, "next?", faux.error("context overflow", kind="overflow"), "updated", "fits")
    assert session.store.last_compaction()["reason"] == "overflow" and rt.agent.last_text == "fits"
    faux.push("test", faux.reply("manual summary"))
    assert session.compact() and session.store.last_compaction()["reason"] == "manual"

    # Genuine new context growth triggers auto-compaction again.
    run_turn(session, "new material " * 2000, "after growth", "finished")
    assert session.store.last_compaction()["reason"] == "auto" and rt.agent.last_text == "finished"


def test_model_switch_and_retry_fallback_compact_for_target_window(make_session, monkeypatch):
    # Switching to a smaller-window model immediately makes compaction due for the smaller window.
    session = make_session(
        "started", "summary",
        settings={"providers": {"faux": {"models": {"small": {"contextWindow": 16_000}}}}},
        first_prompt="Start.",
    )
    assert session.main.compact(reason="auto")
    with monkeypatch.context() as patch:
        install_responses(patch, AssistantMessage(provider="faux", model="test", usage=Usage(input=12_000, output=5000)))
        session.prompt("Continue.")
    assert not session.main.compactor.compaction_due()
    session.set_model("faux/small")
    assert session.main.compactor.compaction_due()

    # Retrying onto a smaller fallback model compacts portable history before calling it.
    s2 = make_session(
        "started", "initial summary",
        faux.error("overloaded", kind="retryable"), faux.error("overloaded", kind="retryable"),
        settings={
            "providers": {"faux": {"models": {"small": {"contextWindow": 16_000}}}},
            "retry": {"fallbackModel": "faux/small"},
        },
    )
    monkeypatch.setattr(s2.main.agent.signal, "wait", lambda _: False)
    s2.prompt("Start.")
    assert s2.main.compact(reason="auto")
    faux.push("small", faux.reply("fallback summary"), faux.reply("done"))
    s2.prompt("x" * 68_000)
    assert s2.main.agent.last_text == "done"
    assert "fallback summary" in calls("small")[-1]["messages"][0]["content"]


@pytest.mark.parametrize("reply,expected", [
    pytest.param(length_limited(), "output token limit", id="length"),
    pytest.param(AssistantMessage([TextContent("  ")], stop_reason="stop"), "empty summary", id="empty"),
    pytest.param(AssistantMessage(stop_reason="error", error_message="provider unavailable"), "provider unavailable", id="error"),
    pytest.param(AssistantMessage([TextContent("partial")], stop_reason="aborted"), "cancel", id="aborted"),
])
def test_compaction_failure_modes_preserve_history_and_report_diagnostics(make_session, monkeypatch, reply, expected):
    session = make_session("prior work", persist=True, settings={"providers": WINDOW_64K}, first_prompt="Original task")
    rt = session.main
    before = list(rt.messages), list(rt.ids)
    install_responses(monkeypatch, reply)
    assert rt.compact(reason="auto") is None
    assert before == (rt.messages, rt.ids) == SessionStore.load(session.store.path).build_context()
    assert session.store.last_compaction() is None and len(summary_calls(session)) == 1
    diagnostic = session.ui.lines[-1].lower()
    assert expected in diagnostic
    if reply.stop_reason == "length":
        assert session.t("harness.compact.empty_summary") not in diagnostic

    # Cancelling during auto-compaction aborts the run without calling the main model or retrying.
    if reply.stop_reason == "aborted":
        s2 = make_session(settings={"compaction": {"triggerTokens": 1, "pruneRatio": 0.0}})
        seen = install_responses(monkeypatch, AssistantMessage(stop_reason="aborted"), faux.error("unexpected"))
        s2.prompt("Original task")
        assert len(seen) == 1 and s2.main.messages[-1].stop_reason == "aborted"
        assert s2.store.last_compaction() is None


def test_length_limited_compaction_bounds_recovery_and_resets_cleanly(make_session, monkeypatch):
    # 1. After an auto-compaction hits length, overflow gets one smaller concise recovery pass and never loops.
    session = make_session(persist=True, settings={
        "providers": WINDOW_64K, "compaction": {"triggerTokens": 1, "pruneRatio": 0.0},
    })
    overflow = AssistantMessage(stop_reason="error", error_kind="overflow", error_message="context is too long")
    install_responses(monkeypatch, length_limited(), overflow, "checkpoint", overflow)
    session.prompt("Original task")
    assert session.main.messages[-1].error_message == "context is too long"
    assert session.store.last_compaction()["reason"] == "overflow"
    ordinary, recovery = summary_calls(session)
    assert recovery["max_tokens"] < ordinary["max_tokens"]

    # 2. If the concise recovery itself also fails, exhaustion prevents further summary attempts in the same run.
    s_fail = make_session(settings={"providers": WINDOW_64K, "compaction": {"triggerTokens": 1, "pruneRatio": 0.0}})
    install_responses(monkeypatch, length_limited(), overflow, length_limited(), overflow)
    s_fail.prompt("Original task")
    assert len(summary_calls(s_fail)) == 2
    assert s_fail.main.compactor.on_overflow() == "failed"
    assert len(summary_calls(s_fail)) == 2

    # 3. After a length failure, ordinary turns below safety reserve pause auto-compaction until reset or new prompt.
    s2 = make_session(settings={"providers": WINDOW_64K, "compaction": {"pruneRatio": 0.0}})
    install_responses(monkeypatch, AssistantMessage([TextContent("work")], usage=Usage(input=28_000)), length_limited())
    s2.prompt("Start")
    assert s2.main.compact(reason="auto") is None
    assert not s2.main.compactor.compaction_due()
    # Model change resets the guard; manual compaction also clears it.
    s2.set_model("faux/other")
    s2.set_model("faux/test")
    assert s2.main.compactor.compaction_due()
    install_responses(monkeypatch, length_limited())
    assert s2.main.compact(reason="auto") is None and not s2.main.compactor.compaction_due()
    install_responses(monkeypatch, "clean checkpoint")
    assert s2.main.compact(reason="manual")["summary"] == "clean checkpoint"
    # New prompt resets the length guard so auto-compaction can run normally again.
    s2.main.messages.append(AssistantMessage(usage=Usage(input=28_000)))
    install_responses(monkeypatch, length_limited(), "done")
    s2.prompt("Continue")
    assert s2.main.agent.last_text == "done"


def test_prune_ratio_zero_disables_l1_downgrade_under_summary_trigger(make_session, project, monkeypatch):
    session = make_session(persist=True, settings={"compaction": {"keepRecentTokens": 40, "pruneRatio": 0.0}})
    rt = session.main
    rt.model = replace(rt.model, context_window=64_000)
    for i, content in enumerate(("history " * 2800, "data " * 4500, "ok", "ok")):
        for msg in (
            AssistantMessage([ToolCall(f"log-{i}", "read", {"path": f"log-{i}"})], stop_reason="tool_use"),
            ToolResultMessage(f"log-{i}", "read", [TextContent(content)]),
        ):
            rt.messages.append(msg)
            rt.ids.append(session.store.append_message(msg))
    rt.messages.append(AssistantMessage([TextContent("Ready.")]))
    rt.ids.append(session.store.append_message(rt.messages[-1]))
    # Even when L1 would easily drop tokens below trigger, pruneRatio=0.0 disables L1 and runs L2 directly.
    session.settings.set("compaction.triggerTokens", rt.context_tokens() - 2_000)
    seen = install_responses(monkeypatch, SUMMARY_TEXT)
    assert rt.compactor.before_request() == "ok"
    reopened = SessionStore.load(session.store.path)
    assert not any(e.get("mode") == "prune" for e in reopened.entries)
    assert reopened.last_compaction(mode="summary")["reason"] == "auto"
    assert len(seen) == 1 and _is_summary_request(seen[0][1])


def test_text_tokens_calibration_structured_ascii_and_cjk():
    ascii_log = "2026-12-07T18:24:00Z INFO worker=3 status=ok\n" * 100
    assert compaction._text_tokens(ascii_log) == (len(ascii_log) * 2) // 5
    mixed = ("log_line=1 " * 100) + ("中文日志内容" * 50)
    ascii_len = len("log_line=1 " * 100)
    non_ascii_len = len("中文日志内容" * 50)
    assert compaction._text_tokens(mixed) == (ascii_len * 2) // 5 + non_ascii_len

    # Summary instruction char budget matches 2.5 chars/tok so a compliant ASCII summary fits target.
    target = 1000
    expected_chars = (5 * target) // 2
    instr = compaction._build_summary_instruction(target=target, focus=None, concise=False, has_prev=False, in_context=False)
    assert f"~{expected_chars} characters" in instr
    assert compaction._text_tokens("a" * expected_chars) <= target


def test_find_cut_evicts_oversized_single_message_and_overflow_caps_tail(make_session, monkeypatch):
    # Oversized older UserMessage is evicted instead of pulled into kept alongside a short reply.
    msgs_user = [
        UserMessage("x" * 100_000),  # ~40,000 est tokens > oversize(20,000)
        AssistantMessage([TextContent("short reply")]),
    ]
    assert find_cut(msgs_user, keep_tokens=10_000) == 1

    # Oversized trailing AssistantMessage is also evicted rather than pinned alone in kept.
    msgs_asst = [
        UserMessage("hi"),
        AssistantMessage([TextContent("x" * 100_000)]),
    ]
    assert find_cut(msgs_asst, keep_tokens=10_000) == 2

    # In L3 overflow recovery, an unanswered prompt exceeding window // 2 is also evicted.
    session = make_session(persist=True, settings={
        "providers": WINDOW_64K,  # effective_input_window == 32_768 -> window // 2 == 16_384
        "compaction": {"keepRecentTokens": 50, "pruneRatio": 0.0},
    })
    rt = session.main
    rt.messages.append(UserMessage("x" * 45_000))  # 18_000 est tokens > 16_384
    rt.ids.append(session.store.append_message(rt.messages[-1]))
    install_responses(monkeypatch, SUMMARY_TEXT)
    res = compaction.summarize_context(rt, None, "overflow", model=rt.model)
    assert res is not None and res["kept"] == 0 and session.store.last_compaction()["kept_ids"] == []


def test_wire_max_tokens_clamped_at_high_context_without_affecting_short_prompts(make_session, monkeypatch):
    from virgo import ai
    from virgo.ai.providers import openai

    from tests.support.harness import response_stream

    session = make_session(persist=True, settings={
        "providers": {"faux": {"models": {"test": {"contextWindow": 1_048_576, "maxTokens": 393_216}}}},
        "compaction": {"enabled": False},
    })
    rt = session.main
    rt.model = session.model = replace(rt.model, api="openai")

    captured = []

    def fake_stream(model, context, opts):
        captured.append((model, context, opts))
        return response_stream(AssistantMessage([TextContent("ok")], usage=Usage(input=100, output=10)))

    monkeypatch.setattr(ai, "stream", fake_stream)

    # (a) Short prompt preserves requested_max_tokens=None and full wire max_tokens=393_216.
    session.prompt("hello")
    m0, ctx0, opts0 = captured[-1]
    assert opts0.max_tokens is None
    assert openai.build_params(m0, ctx0, opts0)["max_tokens"] == 393_216

    # (b) High-context prompt (~780K est tokens) clamps wire max_tokens <= 1_048_576 - actual_input.
    actual_input = 781_717
    rt.messages.append(UserMessage("x" * 1_950_000))  # ~780,000 est tokens
    rt.messages.append(AssistantMessage([TextContent("ack")], usage=Usage(input=actual_input, output=50)))
    session.prompt("Continue")
    m1, ctx1, opts1 = captured[-1]
    assert opts1.max_tokens is not None
    assert compaction._MAX_OUTPUT_RESERVE <= opts1.max_tokens <= 1_048_576 - actual_input
    assert opts1.max_tokens < 393_216
    assert openai.build_params(m1, ctx1, opts1)["max_tokens"] == opts1.max_tokens

    # (c) Explicit settings.maxTokens is still respected without clamping.
    session.settings.set("maxTokens", 200_000)
    session.prompt("Explicit")
    _, _, opts2 = captured[-1]
    assert opts2.max_tokens == 200_000
