"""Evaluation evidence survives a fresh CLI process and an interrupted run."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from virgo.ai.providers import faux
from virgo.cli.main import main

from tests.support.harness import wait_until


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
    [output] = (artifacts / "outputs").glob("session-*/*.log")
    assert output.stat().st_size == 70_000
    assert not (Path(os.environ["VIRGO_HOME"]) / "outputs").exists()


def test_retry_has_linked_attempts_and_diagnostics_stay_with_evaluation(project, tmp_path, monkeypatch, capsys):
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
    with sqlite3.connect(artifacts / "logs" / "diagnostics.sqlite3") as db:
        payload, = db.execute("SELECT payload FROM errors").fetchone()
    assert json.loads(payload)["context"]["model_call_id"] == starts[0]["model_call_id"]
    assert not (Path(os.environ["VIRGO_HOME"]) / "logs").exists()
