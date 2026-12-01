"""Measure ranked @ results, editor-to-options latency and the following Textual refresh."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import statistics
import tempfile
from collections import defaultdict
from pathlib import Path
from time import perf_counter_ns

from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.bridge import FullscreenUI
from virgo.cli.tui.path_completion import matching_paths
from virgo.harness.session import AgentSession

QUERIES = ("s", "se", "ses", "sess", "session", "session_",
           "session_042", "session_042_010.py", "ssn042", "zzzzzz")


def populate(workspace: Path) -> None:
    stems = ("session", "controller", "message", "config", "parser", "client", "router", "service",
             "schema", "model")
    for package in range(200):
        folder = workspace / "packages" / f"pkg_{package:03}" / "src"
        folder.mkdir(parents=True)
        for index in range(250):
            (folder / f"{stems[index % len(stems)]}_{package:03}_{index:03}.py").touch()
    (workspace / ".gitignore").write_text("build/\n*.log\n", encoding="utf-8")


async def measure(workspace: Path, home: Path, rounds: int) -> dict:
    samples = defaultdict(list)
    digest = hashlib.sha256()
    for _ in range(rounds):
        ui = FullscreenUI()
        session = AgentSession(workspace, home=home, ui=ui, model="faux/test", session=None,
                               settings={"execution": {"mode": "no-limit"}})
        app = VirgoApp(session, ui)
        try:
            async with app.run_test(size=(100, 30)) as pilot:
                for query in (*QUERIES, "parser"):
                    reopening = query == "parser"
                    if reopening:
                        app.editor.load_text("")
                        app.sync_completions()
                    await pilot.pause()
                    start = perf_counter_ns()
                    app.editor.load_text("@" + query)
                    app.editor.move_cursor(app.editor.document.end)
                    app.sync_completions()
                    completion = app.state.path_completion
                    if completion.pending:
                        await asyncio.wait_for(app.workers.wait_for_complete(), 60)
                    ready = perf_counter_ns()
                    refresh = asyncio.Event()
                    app.call_after_refresh(refresh.set)
                    await asyncio.wait_for(refresh.wait(), 5)
                    frame = perf_counter_ns()
                    stage = "reopen" if reopening else "first" if query == QUERIES[0] else "edit"
                    samples[f"{stage}_ready_ms"].append((ready - start) / 1e6)
                    samples[f"{stage}_refreshed_ms"].append((frame - start) / 1e6)

                    scope = completion.scope
                    result = completion.cache[scope]
                    assert result.available and not completion.pending
                    start = perf_counter_ns()
                    choices = matching_paths(result, scope, query)
                    elapsed = (perf_counter_ns() - start) / 1e6
                    if not reopening:
                        samples["rank_ms"].append(elapsed)
                    assert [c.relative + ("/" if c.is_dir else "") for c in choices] == app.completion_names
                    digest.update(json.dumps([(c.relative, c.is_dir) for c in choices]).encode())
        finally:
            session.shutdown()
    return {"rounds": rounds, "ranked_results_sha256": digest.hexdigest(),
            "median": {key: round(statistics.median(times), 4) for key, times in samples.items()}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, help="Measure this existing tree instead of the 50,000-file fixture")
    parser.add_argument("--rounds", type=int, default=5)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    with tempfile.TemporaryDirectory(prefix="virgo-path-search-") as directory:
        root = Path(directory).resolve()
        workspace = args.workspace.resolve(strict=True) if args.workspace else root / "workspace"
        if args.workspace is None:
            populate(workspace)
        print(json.dumps(asyncio.run(measure(workspace, root / "home", args.rounds)), indent=2))


if __name__ == "__main__":
    main()
