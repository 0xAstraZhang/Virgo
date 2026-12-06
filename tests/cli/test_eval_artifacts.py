"""Evaluation evidence survives a fresh CLI process and an interrupted run."""
from __future__ import annotations

import gzip
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from virgo.ai.providers import faux
from virgo.cli.main import main
from virgo.execution import FileAccessDenied
from virgo.harness.store import SessionStore

from tests.support.harness import run_tool, wait_until


@pytest.mark.skipif(os.name != "posix", reason="uses Bash and POSIX process termination")
@pytest.mark.parametrize("hard_stop", [False, True])
def test_no_session_retains_spilled_output_and_request_events(project, tmp_path, monkeypatch, hard_stop):
    artifacts = tmp_path / "evaluation"
    monkeypatch.setenv("VIRGO_EVAL_ARTIFACTS", str(artifacts))
    stream = tmp_path / "stdout.jsonl"
    shell_command = "printf '%070000d' 1"
    code = (
        "from virgo.ai.providers import faux\n"
        "from virgo.cli.main import main\n"
        f"faux.script('fixture', faux.reply(tools=[('bash', {{'command': {shell_command!r}}})]),"
        f" faux.reply('finished', delay={20 if hard_stop else 0}))\n"
        "raise SystemExit(main(['-p', '--format', 'json', '--no-session', '--permission', 'no-limit',"
        " '-m', 'faux/fixture', 'fixture']))\n"
    )
    with stream.open("wb") as stdout, subprocess.Popen(
        [sys.executable, "-c", code], cwd=project, stdout=stdout, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            if hard_stop:
                def second_request():
                    return stream.read_bytes().count(b'"type": "model_call_start"') == 2 or process.poll() is not None

                wait_until(second_request, timeout=8)
                assert process.poll() is None
                process.kill()
            assert process.wait(timeout=10) == (-9 if hard_stop else 0)
        finally:
            if process.poll() is None:
                process.kill()

    events = [json.loads(line) for line in stream.read_bytes().splitlines()]
    starts = [event for event in events if event["type"] == "model_call_start"]
    assert len(starts) == 2
    assert len({event["run_id"] for event in events}) == 1
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    assert [event["elapsed_s"] for event in events] == sorted(event["elapsed_s"] for event in events)
    assert starts[-1]["attempt"] == 1 and starts[-1]["model_call_id"]
    ends = {event["id"] for event in events if event["type"] == "model_call_end"}
    assert (starts[-1]["id"] in ends) is not hard_stop
    assert (events[-1]["type"] == "run_telemetry") is not hard_stop
    [output] = artifacts.glob("runs/*/outputs/*.log")
    assert output.stat().st_size == 70_000
    assert not (Path(os.environ["VIRGO_HOME"]) / "outputs").exists()


@pytest.mark.parametrize("persist", [True, False], ids=["saved", "no-session"])
def test_sandboxed_eval_spill_is_readable(broker_session, tmp_path, persist):
    artifacts = tmp_path / "evaluation"
    session = broker_session(persist=persist, eval_artifacts=artifacts, approval="never",
                             preset="read-only", refresh_models=False)
    root = session.store.path.parent if persist else artifacts.resolve() / "runs" / session.store.id
    context = session.main.execution_context
    assert not (root / "outputs").exists()
    payload = b"header\nbody\n"
    with context.open_deferred_output(session.cwd, "test", spill_after=8) as spill:
        os.write(spill.fileno(), payload)
    path = spill.record.path
    assert context.read_bytes(path) == payload
    assert path.parent == root / "outputs"
    with pytest.raises(FileAccessDenied), context.open_mutation(path, create=False):
        pass
    for tool, args, expected in (
        ("read", {"path": str(path), "limit": 1}, "header"),
        ("grep", {"path": str(path), "pattern": "header"}, "header"),
        ("glob", {"path": str(path.parent), "pattern": "*.log"}, path.name),
    ):
        result = run_tool(session, "Inspect the spilled output", tool, args)
        assert not result.is_error and expected in result.text(), result.text()

    note = root / "scratch" / "note.txt"
    result = run_tool(session, "Write a scratch note", "write", {"path": str(note), "content": "ok"})
    assert not result.is_error and context.read_bytes(note) == b"ok"


def test_retry_has_linked_attempts_and_diagnostics_stay_global(project, tmp_path, monkeypatch, capsys):
    artifacts = tmp_path / "evaluation"
    monkeypatch.setenv("VIRGO_EVAL_ARTIFACTS", str(artifacts))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    faux.script("fixture", faux.reply(error="fixture retry", error_kind="retryable"), faux.reply("done"))
    assert main(["-p", "--format", "json", "--no-session", "--permission", "no-limit",
                 "-C", str(project), "-m", "faux/fixture", "fixture"]) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    starts = [event for event in events if event["type"] == "model_call_start"]
    assert [event["attempt"] for event in starts] == [1, 2]
    assert starts[0]["model_call_id"] == starts[1]["model_call_id"]
    assert starts[0]["id"] != starts[1]["id"]
    first_end = next(event for event in events if event["type"] == "model_call_end" and event["id"] == starts[0]["id"])
    assert first_end["error_kind"] == "retryable"
    with sqlite3.connect(Path(os.environ["VIRGO_HOME"]) / "logs" / "diagnostics.sqlite3") as db:
        payload, = db.execute("SELECT payload FROM errors").fetchone()
    assert json.loads(payload)["context"]["model_call_id"] == starts[0]["model_call_id"]
    assert not (artifacts / "logs").exists()


@pytest.fixture
def server(monkeypatch):
    from tests.support.http import bypass_proxies, fake_api

    bypass_proxies(monkeypatch)
    catalog_started = threading.Event()

    def reply(request):
        if request["json"] is None:
            # Catalog discovery must not signal that the generation stream has started.
            return {"stall": False, "body": b'{"data":[]}', "content_type": "application/json",
                    "started": catalog_started}
        return {}

    with fake_api(replies=reply) as state:
        yield state


@pytest.mark.parametrize(("provider", "hard_stop"), [("openai", False), ("openai", True),
                                                   ("responses", False), ("anthropic", False)])
def test_raw_provider_response_is_readable_before_cli_finishes(project, tmp_path, server, provider, hard_stop):
    from tests.support.sdk_streams import cli_args, text_reply

    home = tmp_path / "home"
    artifacts = tmp_path / "evaluation"
    prefix, suffix = text_reply(provider, "received")
    # SSE comments and the original finish reason disappear during SDK parsing.
    prefix = b": provider heartbeat\r\n\r\n" + prefix
    server.update(stall=True, stall_at="delta", stall_timeout=20, prefix=prefix, body=suffix)
    argv = cli_args(home, provider, server["url"]) + ["-p", "--format", "json", "fixture"]
    persistent = provider == "openai"
    if persistent:
        argv.remove("--no-session")
    env = dict(os.environ, VIRGO_HOME=str(home))
    if not persistent:
        env["VIRGO_EVAL_ARTIFACTS"] = str(artifacts)
    root = home if persistent else artifacts
    with subprocess.Popen(argv, cwd=project, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            assert server["started"].wait(10)
            wait_until(lambda: any(f.read_bytes() == prefix for f in
                                   root.glob("**/responses/*.body")), timeout=2)
            assert process.poll() is None
            if hard_stop:
                process.kill()
            server["release"].set()
            stdout, stderr = process.communicate(timeout=10)
        finally:
            process.kill()
            server["release"].set()
    if not hard_stop:
        assert process.returncode == 0, stderr
    start, = (event for line in stdout.splitlines() if (event := json.loads(line))["type"] == "model_call_start")
    body, = root.glob("**/responses/*.body")
    assert body.name == f"{start['id']}.1.body"
    assert body.read_bytes() == (prefix if hard_stop else prefix + suffix)
    request, = root.glob("**/requests/*.json.gz")
    assert request.name == f"{start['id']}.1.json.gz"
    sent, = (r["json"] for r in server["requests"] if r["json"] is not None)
    assert json.loads(gzip.decompress(request.read_bytes())) == sent
    if os.name == "posix":
        assert body.stat().st_mode & 0o077 == 0
        assert request.stat().st_mode & 0o777 == 0o600
    elif os.name == "nt":
        import win32api
        import win32con
        import win32security

        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
            for path in (body, request):
                sd = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
                dacl = sd.GetSecurityDescriptorDacl()
                assert dacl.GetAceCount() == 1
                assert dacl.GetAce(0)[2] == sid
        finally:
            token.Close()
    if persistent:
        journal = body.parent.parent / "session.jsonl"
        records = [json.loads(line) for line in journal.read_bytes().splitlines()]
        phases = {r["kind"]: r["data"] for r in records if r.get("data", {}).get("attempt_id") == start["id"]}
        assert phases["model_attempt_start"]["started_at"]
        assert ("model_attempt_end" in phases) is not hard_stop
        if not hard_stop:
            end = phases["model_attempt_end"]
            assert phases["model_attempt_start"]["started_at"] <= end["started_at"] <= end["ended_at"]
            assert 0 <= end["ttft_s"] <= end["duration_s"]
            assert end["request_count"] == end["response_count"] == 1
            assert end["response_received"] is True and end["http_status"] == 200
            assert end["endpoint"] == server["url"] + "/chat/completions"
            assert end["request_headers"]["authorization"] == "[redacted]"
            assert end["usage"]["input_tokens"] == 12
            assistant, = (r for r in records if r.get("message", {}).get("role") == "assistant")
            assert assistant["attempt_id"] == start["id"] and "attempt_id" not in assistant["message"]
            messages, ids = SessionStore.load(journal).build_context()
            assert ids[-1] == assistant["id"] and messages[-1].text() == "received"
    else:
        assert body.parent.parent.parent == artifacts / "runs"
        assert not list(artifacts.rglob("*.jsonl"))


def test_cli_existing_directory_and_no_session(project, tmp_path, server):
    from tests.support.sdk_streams import cli_args, text_reply

    home = tmp_path / "home"
    server["body"] = b"".join(text_reply("openai", "done"))
    argv = cli_args(home, "openai", server["url"]) + ["-p"]
    env = dict(os.environ, VIRGO_HOME=str(home))
    env.pop("VIRGO_EVAL_ARTIFACTS", None)

    def run(args):
        subprocess.run(args, cwd=project, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                       check=True, timeout=12)

    run([*argv, "without history"])
    assert not list(home.rglob("*.body")) and not list(home.rglob("*.jsonl"))
    assert not list(home.rglob("*.json.gz"))
    argv.remove("--no-session")
    run([*argv, "first session"])
    first, = home.glob("sessions/*/*/session.jsonl")
    run([*argv, "second session"])
    second, = set(home.glob("sessions/*/*/session.jsonl")) - {first}
    run([*argv, "-r", str(first.parent), "resume first"])
    assert len(list(first.parent.glob("responses/*.body"))) == 2
    assert len(list(second.parent.glob("responses/*.body"))) == 1

    env["VIRGO_EVAL_ARTIFACTS"] = str(tmp_path / "eval")
    run([*argv, "persistent evaluation"])
    journal, = (tmp_path / "eval").glob("sessions/*/*/session.jsonl")
    assert len(list(journal.parent.glob("responses/*.body"))) == 1


@pytest.mark.parametrize("child_agent", [False, True])
def test_overlapping_calls_keep_origin_after_switch(make_session, server, trash, child_agent):
    from concurrent.futures import ThreadPoolExecutor

    from virgo.ai.types import Model

    from tests.support.sdk_streams import text_reply

    session = make_session(persist=True, refresh_models=False)
    model = Model("fixture", "test", "openai", base_url=server["url"], options={"apiKey": "fixture"})
    first = session.store
    prefix, suffix = text_reply("openai", "first")
    server.update(stall=True, stall_at="delta", prefix=prefix, body=suffix, stall_timeout=12)
    def call():
        if not child_agent:
            return session.complete("compaction", "", "first", model=model, accounting_store=first).text()
        agents = session.subagent_store_for(first)
        handle, _ = agents.acquire(None, description="inspect", cwd=first.cwd)
        runtime = session.create_runtime(handle.id, "subagent", parent=session.main, store=handle.store,
                                         model=model, tools=[])
        try:
            runtime.agent.prompt("first")
            record, pipe = runtime.execution_context.outputs.create()
            with pipe:
                pipe.write(b"child output")
            assert record.store.directory == first.path.parent / "outputs"
            return runtime.agent.last_text
        finally:
            agents.release(handle, status="done")
            session.release_runtime(runtime)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(call)
        try:
            assert server["started"].wait(8)
            session.new_session()
            second = session.store
            with pytest.raises(ValueError, match="active model request"):
                session.trash_session(first.path)
            server.update(stall=False, body=b"".join(text_reply("openai", "second")))
            assert session.complete("summary", "", "second", model=model).text() == "second"
        finally:
            server["release"].set()
        assert future.result(timeout=8) == "first"

    for store, reply in ((first, prefix + suffix), (second, server["body"])):
        call, = store.custom("model_call")
        body, = (store.path.parent / "responses").glob("*.body")
        assert body.name == f"{call['attempt_id']}.1.body" and body.read_bytes() == reply
        request, = (store.path.parent / "requests").glob("*.json.gz")
        assert request.name == f"{call['attempt_id']}.1.json.gz"
        prompt = "first" if store is first else "second"
        assert prompt in str(json.loads(gzip.decompress(request.read_bytes()))["messages"][-1])
    if child_agent:
        child = SessionStore.load(first.path.parent / "subagents/subagent-1.jsonl")
        assistant, = (r for r in child.entries if r.get("message", {}).get("role") == "assistant")
        assert assistant["attempt_id"] == first.custom("model_attempt_end")[0]["attempt_id"]
        assert "attempt_id" not in assistant["message"] and child.build_context()[0][-1].text() == "first"
        assert not (second.path.parent / "subagents").exists()
        assert not (second.path.parent / "outputs").exists()
    session.trash_session(first.path)
    assert (trash[0][1] / "responses").is_dir() and second.path.exists()
