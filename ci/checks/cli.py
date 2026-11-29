"""Run the real comparison CLI against temporary acceptance projects."""
import json
import subprocess
import sys
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1] / "compare_tests.py"


def cli(*args, **options):
    return subprocess.run([sys.executable, RUNNER, *args], text=True, capture_output=True, **options)


def suite(project, output, sha, *args, expected, **options):
    proc = cli("run", "--project", project, "--output", output, "--platform", "local", "--sha", sha, *args, **options)
    assert proc.returncode == expected, proc.stdout + proc.stderr
    return json.loads((output / "results.json").read_text(encoding="utf-8"))
