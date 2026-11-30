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
    marker = project / "executed.txt"
    (directory / "local.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n")
    (project / ".virgo" / "settings.json").write_text(json.dumps({
        "extensions": {"trustedProjects": [str(project)]},
    }))
    session = make_session(refresh_models=False, trust_project_extensions=False)
    assert not marker.exists()
    assert "trust" in session.ui.text.lower()
    trusted = make_session(refresh_models=False, trust_project_extensions=True)
    assert marker.read_text() == "executed"
    assert trusted.main is not None


def test_children_share_budget_permission_ceiling_and_cancellation(broker_session, project):
    session = broker_session(preset="read-only", settings={"budget": {"maxModelCalls": 2}})
    api = ExtensionAPI(session, "delegate")
    child = api.create_runtime("child", "subagent", parent=session.main)
    faux.script("test", faux.reply(tools=[("write", {"path": "forbidden.txt", "content": "x"})]),
                faux.reply("child done"), faux.reply("must not be called"))
    child.agent.prompt("write")
    assert not (project / "forbidden.txt").exists()
    assert not child.execution_context.resources.write_paths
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
        assert session.main.diagnostic_access.get(result.error_details["error_id"]) is not None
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
    session.prompt("/schedule")
    assert "removed" in session.ui.text.lower() or "no longer" in session.ui.text.lower()
    session.shutdown()
    assert all(path.read_text() == "legacy bytes\n" for path in paths)


def test_explicit_extension_overrides_and_layering(make_session, project):
    home = project.parent / "home"
    (home / "settings.json").write_text(json.dumps({"extensions": {"ask_user": {"enabled": False}}}))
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
    for name in ("todo", "my.addon"):
        (directory / f"{name}.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    settings = {"extensions": {name: {"enabled": False} for name in ("todo", "my.addon", "background")}}
    session = make_session(settings=settings)
    assert not marker.exists()
    assert session.tool("todo_write") is None and session.tool("job_output") is None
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
