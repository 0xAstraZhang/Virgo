"""Paired PowerShell tool latency for two frozen Virgo checkouts on one host."""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path


def measure_batch(checkout: Path, executable: str, samples: int) -> list[dict]:
    # Each batch is a new Python process so even transitive imports use the selected revision.
    sys.path.insert(0, str(checkout / "src"))
    from measure_builtin_tools import MARKER, MODEL, AgentSession, TimingUI, measure

    import virgo

    if Path(virgo.__file__).resolve().parent != (checkout / "src" / "virgo").resolve():
        raise RuntimeError(f"Unexpected Virgo source: {virgo.__file__}")

    python = sys.executable.replace("'", "''")
    commands = {
        "first_echo": f"echo {MARKER}",
        "echo": f"echo {MARKER}",
        "console": f"[Console]::WriteLine('{MARKER}')",
        "external_python": f"& '{python}' -I -S print_marker.py",
    }
    rows = []
    with tempfile.TemporaryDirectory(prefix="virgo-pwsh-") as tmp:
        root = Path(tmp).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "print_marker.py").write_text(f"print({MARKER!r})\n", encoding="utf-8")
        for index in range(samples + 1):
            ui = TimingUI()
            session = AgentSession(workspace, home=root / f"home-{index}", ui=ui, model=f"faux/{MODEL}",
                                   refresh_models=False, settings={"execution": {"mode": "workspace-edit"},
                                                                   "shell": {"executable": executable}})
            try:
                row = {}
                for name, command in commands.items():
                    timing = measure(session, "powershell", {"command": command}, MARKER)
                    details = ui.result.details
                    boundary = details["boundary"]
                    lines = ui.result.text().splitlines()
                    if (details["exit_code"] != 0 or lines.count(MARKER) != 1 or ui.questions
                            or not os.path.samefile(details["executable"], executable)
                            or boundary["provider"] != "sandbox" or boundary["payload_started"] is not True):
                        raise RuntimeError(f"Unexpected {name} output or boundary: {lines!r}, {details}")
                    row[name] = {**timing, "backend": boundary["backend"],
                                 "extra_output": [line for line in lines if line != MARKER]}
                if index:
                    rows.append(row)
            finally:
                session.shutdown()
    return rows


def compare(checkouts, executable, samples):
    # Identify and initialize the same installed engine before either arm starts.
    version = subprocess.check_output([executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                                       "$PSVersionTable.PSVersion.ToString()"], text=True).strip()
    order = ("baseline", "candidate", "candidate", "baseline", "candidate", "baseline", "baseline", "candidate")
    rows = {arm: [] for arm in checkouts}
    for arm in order:
        command = [sys.executable, __file__, "--batch", str(checkouts[arm]), "--powershell", executable,
                   "--samples", str(samples)]
        rows[arm].extend(json.loads(subprocess.check_output(command, encoding="utf-8")))
    table = {}
    for case in rows["baseline"][0]:
        medians = {arm: statistics.median(row[case]["tool_ms"] for row in arm_rows)
                   for arm, arm_rows in rows.items()}
        table[case] = {**medians, "speedup": medians["baseline"] / medians["candidate"]}
    revisions = {arm: subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
                 for arm, path in checkouts.items()}
    return {"revisions": revisions, "platform": platform.platform(), "python": platform.python_version(),
            "powershell": version, "executable": executable, "order": order, "median_ms": table, "samples": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--powershell", default="pwsh")
    parser.add_argument("--samples", type=int, default=4, help="Measured sessions per batch (four batches per arm)")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    executable = shutil.which(args.powershell)
    if not executable or args.samples < 1:
        parser.error("An installed PowerShell and a positive sample count are required")
    if args.batch:
        print(json.dumps(measure_batch(args.batch.resolve(), executable, args.samples)))
        return
    if not (args.baseline and args.candidate and args.output):
        parser.error("--baseline, --candidate and --output are required")
    report = compare({"baseline": args.baseline.resolve(), "candidate": args.candidate.resolve()},
                     executable, args.samples)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("| PowerShell workload | Baseline P50 (ms) | Candidate P50 (ms) | Speedup |")
    print("| --- | ---: | ---: | ---: |")
    for case, stats in report["median_ms"].items():
        print(f"| {case} | {stats['baseline']:.2f} | {stats['candidate']:.2f} | {stats['speedup']:.2f}× |")


if __name__ == "__main__":
    main()
