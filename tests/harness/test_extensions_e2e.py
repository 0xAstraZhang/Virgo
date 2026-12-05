"""Acceptance boundaries for extension assembly.

Failure cases: disabled modules execute or start workers; a late hook bypasses
permission; conflicting/partial registrations leak; schema publication changes an
active batch; cleanup stops after one error; an untrusted repository grants itself
Python execution; children elevate rights, lose cancellation or spend independent
budgets; retired data is modified or replayed. These scenarios use real sessions,
dispatch, persistence and local processes.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading

import pytest

from virgo.agent import AgentTool
from virgo.ai.providers import faux
from virgo.ai.types import AssistantMessage, TextContent, ToolResultMessage
from virgo.harness.extensions import ExtensionAPI
from virgo.harness.session import AgentSession
from virgo.harness.store import SessionStore

from tests.support.harness import RecordingUI, calls, install_responses, tool_results


def test_permission_rechecks_hook_rewritten_arguments(broker_session, project):
    target = project.parent / "secret.txt"
    session = broker_session(("write", {"path": "allowed.txt", "content": "x"}),
                             "done", ui=RecordingUI(["n"]), preset="workspace-edit")
    ExtensionAPI(session, "rewrite").on("tool_call", lambda event, _: event.args.update(path=str(target)))
    session.prompt("write only allowed.txt")
    assert not target.exists() and not (project / "allowed.txt").exists()
    assert tool_results(session)[0].is_error
    assert len(session.ui.questions) == 1 and str(target) in session.ui.questions[0]


def test_owned_publication_preserves_the_running_batch(make_session):
    session = make_session()
    api = ExtensionAPI(session, "publisher")
    replacement = AgentTool("snapshot", "new", {"type": "object"}, lambda args, ctx: "new", sequential=True)

    def old(args, ctx):
        api.replace_tools("dynamic", [(replacement, ("main",))])
        return "old"

    original = AgentTool("snapshot", "old", {"type": "object"}, old, sequential=True)
    api.replace_tools("dynamic", [(original, ("main",))])
    with pytest.raises(ValueError, match="(?i)(conflict|registered|owned|duplicate)"):
        ExtensionAPI(session, "conflict").register_tool(replacement)
    with pytest.raises(ValueError):
        api.replace_tools("dynamic", [(replacement, ("main",)), (session.tool("read"), ("main",))])
    assert session.tool("snapshot") is original
    faux.script("test", faux.reply(tools=[("snapshot", {}, "first"), ("snapshot", {}, "second")]),
                faux.reply(tools=[("snapshot", {}, "third")]), faux.reply("done"))
    session.prompt("check both generations")
    assert [result.text() for result in tool_results(session)] == ["old", "old", "new"]


@pytest.mark.parametrize("model_fallback", [False, True], ids=["request-fallback", "model-fallback"])
def test_fallback_dispatch_uses_only_its_prepared_declarations(make_session, monkeypatch, model_fallback):
    session = make_session(refresh_models=False, extensions=False, settings={"retry": {"fallbackModel": "faux/report"}})
    monkeypatch.setattr(session.main.agent.signal, "wait", lambda _: False)
    api = ExtensionAPI(session, "fixture")
    executed = []
    schema = {"type": "object", "properties": {"view": {"type": "string"}}, "required": ["view"]}
    for name in ("preview", "report"):
        api.register_tool(AgentTool(name, name, schema, lambda a, c: executed.append(c.call_id) or "ok"))
    attempt = "preview"

    def prepare(_runtime, ctx, model):
        view = "report" if model.id == "report" else attempt
        ctx.tools = [spec for spec in ctx.tools if spec.name == view]
        ctx.tools[0].parameters["properties"]["view"]["enum"] = [view]

    def fallback(*_):
        nonlocal attempt
        attempt = "report"
        return "fixture-fallback"

    def rewrite(event, _session):
        if event.call_id == "rewritten":
            event.args["view"] = "preview"

    api.add_request_preparer("select", prepare)
    api.on("tool_call", rewrite)
    response = faux.reply(tools=[
        ("preview", {"view": "preview"}, "hidden"),
        ("absent", {}, "unknown"),
        ("report", {"view": "preview"}, "invalid"),
        ("report", {"view": "report"}, "rewritten"),
        ("report", {"view": "report"}, "valid"),
    ])
    if model_fallback:
        overloaded = faux.error("overloaded", kind="retryable")
        faux.script("test", overloaded, overloaded, faux.reply("done"))
        faux.script("report", response)
    else:
        api.add_request_fallback("switch", fallback)
        faux.script("test", faux.error("Fixture requested a fallback"), response, faux.reply("done"))
    session.prompt("Show the report")
    if model_fallback:
        assert [r["tools"] for r in calls()] == [["preview"], ["preview"], ["preview"]]
        assert [r["tools"] for r in calls("report")] == [["report"]]
    else:
        assert [r["tools"] for r in calls()] == [["preview"], ["report"], ["report"]]
    hidden, unknown, invalid, rewritten, valid = tool_results(session)
    assert executed == ["valid"]
    assert hidden.text() == "Unknown tool: preview. Available: report"
    assert unknown.text() == "Unknown tool: absent. Available: report"
    assert all(r.is_error and not r.details["execution"]["started"] for r in (hidden, unknown, invalid, rewritten))
    assert all("report" in r.text() and "$.view" in r.text() for r in (invalid, rewritten))
    assert not valid.is_error


def test_unloaded_tools_stay_out_of_the_fallback_request(make_session):
    session = make_session(refresh_models=False, extensions=False)
    api = ExtensionAPI(session, "fixture")
    old = AgentTool("previous", "", {}, lambda *_: "previous")
    new = AgentTool("current", "", {}, lambda *_: "current")
    api.replace_tools("reports", [(old, ("main",))])

    def prepare(_runtime, ctx, _model):
        ctx.tools = [spec for spec in ctx.tools if spec.name in {"previous", "current"}]

    api.add_request_preparer("reports", prepare)

    def fallback(*_):
        api.replace_tools("reports", [(new, ("main",))])
        return "fixture-fallback"

    api.add_request_fallback("switch", fallback)
    faux.script("test", faux.error("Fixture requested a fallback"), faux.reply(tools=[
        ("previous", {}), ("current", {}),
    ]), faux.reply("done"))
    session.prompt("Read the current report")
    assert [r["tools"] for r in calls()] == [["previous"], ["current"], ["current"]]
    removed, current = tool_results(session)
    assert removed.text() == "Unknown tool: previous. Available: current"
    assert not removed.details["execution"]["started"] and current.text() == "current"


@pytest.mark.parametrize("next_name", ["current", "previous"], ids=["unloaded", "replaced"])
def test_unpublication_before_dispatch_does_not_call_retired_or_new_tools(make_session, next_name):
    session = make_session(refresh_models=False, extensions=False)
    api = ExtensionAPI(session, "fixture")
    executed = []

    def tool(name):
        return AgentTool(name, "", {}, lambda _, ctx: executed.append(ctx.call_id) or name)

    api.replace_tools("reports", [(tool("previous"), ("main",))])

    def reply(_ctx):
        api.replace_tools("reports", [(tool(next_name), ("main",))])
        return faux.reply(tools=[("previous", {}), ("current", {})])

    faux.script("test", reply, faux.reply(tools=[(next_name, {}, "next")]), faux.reply("done"))
    session.prompt("Show reports")
    first, second, _ = calls()
    assert "previous" in first["tools"] and "current" not in first["tools"]
    assert next_name in second["tools"]
    removed, late, ready = tool_results(session)
    assert executed == ["next"]
    assert removed.is_error and not removed.details["execution"]["started"]
    assert "no longer available" in removed.text()
    assert late.is_error and not late.details["execution"]["started"] and ready.text() == next_name
    assert late.text() == "Unknown tool: current. Available: " + ", ".join(sorted(first["tools"]))


def test_prepared_empty_tool_set_survives_dispatch(make_session):
    session = make_session(refresh_models=False, extensions=False)
    api = ExtensionAPI(session, "fixture")
    api.register_tool(AgentTool("preview", "", {}, lambda *_: "should be hidden"))
    api.add_request_preparer("empty", lambda _, ctx, __: ctx.tools.clear())
    faux.script("test", faux.reply(tools=[("preview", {}), ("absent", {})]), faux.reply("done"))
    session.prompt("Preview")
    assert all(req["tools"] == [] for req in calls())
    hidden, unknown = tool_results(session)
    for result in (hidden, unknown):
        assert result.is_error and not result.details["execution"]["started"]
        assert result.text() == f"Unknown tool: {result.tool_name}. Available: (none)"


@pytest.mark.parametrize("withdrawn", [False, True], ids=["hidden", "withdrawn"])
def test_hidden_or_withdrawn_sequential_tool_leaves_independent_call_runnable(make_session, withdrawn):
    session = make_session(refresh_models=False, extensions=False)
    api = ExtensionAPI(session, "fixture")
    executed = []
    request = AgentTool("request", "", {}, lambda *_: "ok", sequential=True)
    process = AgentTool("run_fixture", "", {}, lambda *_: executed.append(True) or "ok", execution_scope="process")
    api.register_tool(process)
    api.replace_tools("gate", [(request, ("main",))])

    def prepare(_rt, ctx, _model):
        if not withdrawn:
            ctx.tools = [s for s in ctx.tools if s.name != request.name]

    def respond(ctx):
        assert (request.name in [s.name for s in ctx.tools]) == withdrawn
        if withdrawn:
            api.replace_tools("gate", [])
        return faux.reply(tools=[(request.name, {}), (process.name, {})])

    api.add_request_preparer("gate", prepare)
    faux.script("test", respond, faux.reply("done"))
    session.prompt("Run both tools")
    gate, dependent = tool_results(session)
    assert gate.is_error and not gate.details["execution"]["started"]
    assert executed == [True] and not dependent.is_error and dependent.details["execution"]["started"]


def test_validation_retains_schema_sent_before_tool_parameters_change(make_session):
    session = make_session(refresh_models=False, extensions=False)
    schema = {"type": "object", "properties": {"view": {"enum": ["summary"]}}}
    api = ExtensionAPI(session, "fixture")
    tool = AgentTool("preview", "", schema, lambda *_: "ok")
    api.register_tool(tool)

    def respond(ctx):
        spec = next(t for t in ctx.tools if t.name == "preview")
        assert spec.parameters["properties"]["view"]["enum"] == ["summary"]
        tool.parameters["properties"]["view"]["enum"].append("detail")
        return faux.reply(tools=[("preview", {"view": "detail"})])

    faux.script("test", respond, faux.reply(tools=[("preview", {"view": "detail"})]), faux.reply("done"))
    session.prompt("Preview details")
    first, second = tool_results(session)
    assert first.is_error and not first.details["execution"]["started"] and "$.view" in first.text()
    assert second.text() == "ok" and not second.is_error


def test_request_schema_distinguishes_boolean_from_numeric_enum(make_session):
    session = make_session(refresh_models=False, extensions=False)
    api = ExtensionAPI(session, "fixture")
    schema = {"properties": {"flag": {"enum": [False, 1]}}}
    api.register_tool(AgentTool("preview", "", schema, lambda *_: "ok"))

    def prepare(_runtime, ctx, _model):
        preview = next(spec for spec in ctx.tools if spec.name == "preview")
        preview.parameters["properties"]["flag"]["enum"] = [0, 1]

    api.add_request_preparer("numeric_flags", prepare)
    faux.script("test", faux.reply(tools=[("preview", {"flag": False}), ("preview", {"flag": 1})]), faux.reply("done"))
    session.prompt("Preview both flags")
    invalid, valid = tool_results(session)
    assert invalid.is_error and not invalid.details["execution"]["started"] and "$.flag" in invalid.text()
    assert valid.text() == "ok"


def test_failed_extension_rolls_back_and_cleanup_continues(make_session, project):
    home = project.parent / "home"
    directory = home / "extensions"
    directory.mkdir()
    marker = project / "cleanup.txt"
    (directory / "partial.py").write_text(textwrap.dedent(f"""
        from pathlib import Path
        from virgo.agent import AgentTool
        def setup(api):
            def clean():
                Path({str(marker)!r}).write_text('rollback')
            api.on_cleanup(clean)
            api.register_tool(AgentTool('partial_tool', 'partial', {{'type': 'object'}}, lambda a,c: 'bad'))
            api.register_command('partial_command', lambda s,a: None)
            api.on('input', lambda text, session: 'modified input')
            raise ValueError('partial setup failed')
    """), encoding="utf-8")
    session = make_session("done")
    assert session.tool("partial_tool") is None and session.commands.get("partial_command") is None
    assert marker.read_text() == "rollback"
    session.prompt("original input")
    assert calls()[0]["messages"][0]["content"] == "original input"
    assert "partial setup failed" in session.ui.text
    order = []
    api = ExtensionAPI(session, "cleanup")
    api.on_cleanup(lambda: order.append("first"))

    def broken():
        order.append("second")
        raise RuntimeError("cleanup failed")

    api.on_cleanup(broken)
    api.on_cleanup(lambda: order.append("third"))
    session.shutdown()
    session.shutdown()
    assert order == ["third", "second", "first"]


def test_project_extensions_require_trust_outside_the_project(make_session, project):
    directory = project / ".virgo" / "extensions"
    directory.mkdir(parents=True)
    user = project.parent / "home" / "extensions"
    user.mkdir()
    register = "def setup(api):\n    api.register_command('mcp', lambda s, a: None)\n"
    (user / "mcp.py").write_text(register)
    marker = project / "executed.txt"
    (directory / "mcp.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n" + register)
    (project / ".virgo" / "settings.json").write_text(json.dumps({
        "extensions": {"trustedProjects": [str(project)]},
    }))
    session = make_session(refresh_models=False, trust_project_extensions=False)
    assert not marker.exists()
    assert "trust" in session.ui.text.lower()
    assert session.commands.get("mcp").source == "user:mcp"
    assert {"builtin:mcp", "project:mcp"}.isdisjoint(session.loaded_extensions)
    trusted = make_session(refresh_models=False, trust_project_extensions=True)
    assert marker.read_text() == "executed"
    assert trusted.commands.get("mcp").source == "project:mcp"
    assert {"builtin:mcp", "user:mcp"}.isdisjoint(trusted.loaded_extensions)
    assert trusted.main is not None


def test_children_share_budget_permission_ceiling_and_cancellation(broker_session, project):
    session = broker_session(preset="read-only", settings={"budget": {"maxModelCalls": 2}})
    api = ExtensionAPI(session, "delegate")
    child = api.create_runtime("child", "subagent", parent=session.main)
    faux.script("test", faux.reply(tools=[("write", {"path": "forbidden.txt", "content": "x"})]),
                faux.reply("child done"), faux.reply("must not be called"))
    child.agent.prompt("write")
    assert not (project / "forbidden.txt").exists()
    assert child.execution_context.resources.write_paths == (
        str(session.paths.session_cache(session.store.id).resolve()),
    )
    session.prompt("a third request would exceed the shared budget")
    assert len(calls()) == 2
    assert session.main.messages[-1].stop_reason == "error"
    assert "budget" in session.main.messages[-1].error_message.lower()
    child.agent.abort()
    assert not session.main.agent.signal.is_set()
    sibling = api.create_runtime("sibling", "subagent", parent=session.main, signal=threading.Event())
    session.abort()
    assert sibling.agent.signal.is_set()
    api.release_runtime(child)
    api.release_runtime(sibling)


@pytest.mark.parametrize("native_started", [True, False])
def test_request_fallback_cannot_replay_started_hosted_work(make_session, monkeypatch, native_started):
    session = make_session(persist=True, refresh_models=False, settings={"compaction": {"enabled": False}})
    failed = AssistantMessage(
        content=[TextContent("Partial result")], stop_reason="error",
        error_kind="retryable", error_message="disconnected", native_started=native_started,
    )
    seen = install_responses(monkeypatch, failed, AssistantMessage(content=[TextContent("Recovered")]))
    fallback_calls = []

    def fallback(_runtime, _model, _context, failure):
        fallback_calls.append(failure.native_started)
        return "fixture-fallback"

    ExtensionAPI(session, "fixture").add_request_fallback("replay", fallback, order=0)
    session.prompt("Inspect the result")

    recorded = [item for item in session.store.custom("model_call") if item["purpose"] == "fixture-fallback"]
    result = session.main.messages[-1]
    if native_started:
        assert len(seen) == 1
        assert fallback_calls == []
        assert recorded == []
        assert result.stop_reason == "error"
        assert result.native_started and result.text() == "Partial result"
        assert result.error_message == "disconnected"
        assert session.diagnostics.lookup(result.error_details["error_id"]) is not None
    else:
        assert len(seen) == 2
        assert fallback_calls == [False]
        assert len(recorded) == 1 and recorded[0]["stop_reason"] == "error"
        assert result.stop_reason == "stop" and result.text() == "Recovered"


def test_retired_data_stays_untouched_and_history_remains_readable(make_session, project):
    paths = [project / ".virgo" / "schedules.json", project / ".virgo" / "tasks" / "old.json",
             project / ".virgo" / "runs" / "old.jsonl", project / ".virgo" / "memory" / "MEMORY.md"]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("legacy bytes\n")
    session = make_session(persist=True, refresh_models=False)
    session.store.append_message(ToolResultMessage("old", "schedule", [TextContent("historical result")]))
    history = SessionStore.load(session.store.path).build_context()[0]
    assert history[-1].tool_name == "schedule"
    for name in ("schedule", "workflow", "team_spawn", "task_create", "memory", "goal"):
        assert session.tool(name) is None
    for name in ("schedule", "todos"):
        session.prompt(f"/{name}")
        assert session.ui.lines[-1] == session.t("harness.commands.retired", name=name)
    assert calls() == []
    session.shutdown()
    assert all(path.read_text() == "legacy bytes\n" for path in paths)


def test_explicit_extension_overrides_and_layering(make_session, project):
    home = project.parent / "home"
    (home / "private").mkdir(parents=True, exist_ok=True)
    (home / "private" / "settings.json").write_text(json.dumps({"extensions": {"ask_user": {"enabled": False}}}))
    (project / ".virgo").mkdir()
    (project / ".virgo" / "settings.json").write_text(json.dumps({"extensions": {"ask_user": {"enabled": True}}}))
    untrusted = make_session(trust_project_extensions=False)
    assert untrusted.tool("ask_user") is None
    session = make_session()
    assert session.tool("ask_user") is not None
    disabled = make_session(settings={"extensions": {"ask_user": {"enabled": False}, "web": {"enabled": False}}})
    assert disabled.tool("ask_user") is None and disabled.tool("web_search") is None
    with pytest.raises(ValueError, match=r"extensions\.ask_user\.enabled must be a boolean"):
        AgentSession(project, model="faux/test", session=None, settings={"extensions": {"ask_user": {"enabled": "yes"}}},
                     refresh_models=False, ui=RecordingUI())
    result = subprocess.run([sys.executable, "-m", "virgo", "--help"], env=os.environ.copy(),
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0 and "--no-extensions" in result.stdout


def test_no_extensions_skips_all_optional_imports_and_preserves_core(project):
    home = project.parent / "home"
    for directory in (home / "extensions", project / ".virgo" / "extensions"):
        directory.mkdir(parents=True)
        (directory / "sentinel.py").write_text("raise RuntimeError('optional module was imported')\n")
    script = """
import sys
from virgo.cli.main import main
status = main(["-C", sys.argv[1], "--no-session", "--no-extensions", "--trust-project-extensions",
               "--permission", "no-limit", "--model", "faux/demo", "-p", "/help"])
assert not any(name.startswith("virgo.extensions.") for name in sys.modules)
raise SystemExit(status)
"""
    result = subprocess.run([sys.executable, "-c", script, str(project)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "/permissions" in result.stdout
    assert all(command not in result.stdout for command in ("/skills", "/jobs", "/mcp"))
    assert "optional module was imported" not in result.stdout + result.stderr


def test_disabled_extension_ids_skip_import_and_preserve_core(make_session, project):
    directory = project / ".virgo" / "extensions"
    directory.mkdir(parents=True)
    marker = project / "imported"
    for name in ("mcp", "my.addon"):
        (directory / f"{name}.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    settings = {"extensions": {name: {"enabled": False} for name in ("mcp", "my.addon", "background")}}
    session = make_session(settings=settings)
    assert not marker.exists()
    assert session.commands.get("mcp") is None and session.tool("job_output") is None
    assert session.tool("read") is not None and session.tool("agent") is not None
    assert "background" not in session.tool("agent").parameters["properties"]


def test_custom_extensions_cannot_replace_fixed_builtins(make_session, project):
    marker = project / "imported"
    for directory in (project.parent / "home" / "extensions", project / ".virgo" / "extensions"):
        directory.mkdir(parents=True)
        (directory / "web.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    session = make_session()
    assert session.tool("web_search") is not None
    assert "builtin:web" in session.loaded_extensions
    assert not marker.exists()
    assert "web.py" in session.ui.text
