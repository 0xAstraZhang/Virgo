"""Discover and execute the pytest suite across balanced workers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path

from .reports import write_suite_report

SKIP_DIRS = {
    "venv", "__pycache__", "build", "dist", "node_modules",
}
DEFAULT_MAX_WORKERS = 4
DEFAULT_MAX_WORKERS_WIN32 = 3
MANIFEST = Path(__file__).resolve().parents[1] / "parallel-files.json"


def _default_workers() -> int:
    raw = os.environ.get("VIRGO_CI_WORKERS", "").strip()
    if raw:
        value = int(raw)
        if value < 1:
            raise ValueError("VIRGO_CI_WORKERS must be >= 1")
        return value
    cap = DEFAULT_MAX_WORKERS_WIN32 if sys.platform == "win32" else DEFAULT_MAX_WORKERS
    return max(1, min(os.cpu_count() or 2, cap))


def discover_test_files(project: Path) -> list[str]:
    roots = [project]
    pyproject = project / "pyproject.toml"
    if pyproject.is_file():
        with suppress(OSError, tomllib.TOMLDecodeError):
            config = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            testpaths = config.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("testpaths")
            if isinstance(testpaths, list):
                roots = [project / p for p in testpaths if (project / p).exists()] or roots
    found: set[str] = set()
    for root in roots:
        if root.is_file():
            found.add(root.relative_to(project).as_posix())
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
            for name in sorted(filenames):
                if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
                    found.add((Path(dirpath) / name).relative_to(project).as_posix())
    return sorted(found)


def load_schedule(suite: str) -> tuple[set[str], dict[str, float]]:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    serial_list = manifest.get("serial", [])
    if len(serial_list) != len(set(serial_list)):
        raise ValueError("Duplicate files in serial manifest")
    weights_by_platform = manifest.get("weights", {})
    weights = {}
    layers = [weights_by_platform.get("default", {}), weights_by_platform.get(sys.platform, {})]
    if suite == "common":
        layers.append(manifest.get("common_weights", {}))
    for layer in layers:
        weights.update((path, float(weight)) for path, weight in layer.items())
    return set(serial_list), weights


def partition_lpt(files: list[str], weights: dict[str, float], worker_count: int) -> list[list[str]]:
    count = max(1, min(worker_count, len(files)))
    buckets: list[list[str]] = [[] for _ in range(count)]
    loads = [0.0] * count
    for path in sorted(files, key=lambda item: (-weights.get(item, 1.0), item)):
        index = min(range(count), key=lambda i: (loads[i], len(buckets[i]), i))
        buckets[index].append(path)
        loads[index] += weights.get(path, 1.0)
    return [bucket for bucket in buckets if bucket]


@contextmanager
def _pytest_environment(suite):
    """Isolate PowerShell's Unix startup profile cache and disable telemetry per worker."""
    base = {**os.environ, "PYTHONUNBUFFERED": "1"}
    if suite == "native":
        base["VIRGO_REQUIRE_SANDBOX_TESTS"] = "1"
    if os.name == "nt":
        yield base
        return
    # PowerShell/PowerShell#26528: keep only the two startup profiles read-only;
    # module analysis and caches used by commands retain a writable directory.
    # Also opt out of telemetry so concurrent starts do not contend on telemetry.uuid.
    with tempfile.TemporaryDirectory(prefix="virgo-powershell-") as directory:
        cache = Path(directory) / "powershell"
        cache.mkdir()
        for mode in ("Interactive", "NonInteractive"):
            profile = cache / f"StartupProfileData-{mode}"
            profile.touch()
            profile.chmod(0o444)
            if os.access(profile, os.W_OK):
                raise SystemExit("PowerShell cache protection requires an unprivileged CI user")
        yield {**base, "XDG_CACHE_HOME": directory, "POWERSHELL_TELEMETRY_OPTOUT": "true"}


def run(args):
    project, output = args.project.resolve(), args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    (output / "junit.xml").unlink(missing_ok=True)
    (output / "results.json").unlink(missing_ok=True)
    workers = _default_workers()
    started = time.monotonic()
    io_lock = threading.Lock()

    with (output / "pytest.log").open("w", encoding="utf-8") as log:
        def run_shard(label: str, selection: list[str]) -> tuple[int, Path]:
            xml = output / f"{label}.xml"
            xml.unlink(missing_ok=True)
            command = [
                sys.executable, "-m", "pytest",
                "-v", "-ra", "--tb=long", "--color=no", "--durations=30",
                "-o", "junit_family=legacy", f"--junitxml={xml}", *selection,
            ]
            if args.suite != "all":
                command.extend(["-m", "native" if args.suite == "native" else "not native"])
            with _pytest_environment(args.suite) as env, subprocess.Popen(
                command, cwd=project, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
            ) as process:
                for line in process.stdout:
                    formatted = f"[{label}] {line}"
                    with io_lock:
                        log.write(formatted)
                        log.flush()
                        print(formatted, end="", flush=True)
                return process.wait(), xml

        discovered = (args.tests or discover_test_files(project)) if args.execution == "parallel" else []
        if len(discovered) <= 1 or workers == 1:
            results = [run_shard("serial", args.tests)]
        else:
            serial_set, weights = load_schedule(args.suite)
            buckets = partition_lpt([p for p in discovered if p not in serial_set], weights, workers)
            results = []
            if len(buckets) == 1:
                results.append(run_shard("parallel-0", buckets[0]))
            elif buckets:
                labels = [f"parallel-{i}" for i in range(len(buckets))]
                with ThreadPoolExecutor(max_workers=len(buckets)) as pool:
                    results.extend(pool.map(run_shard, labels, buckets))
            serial = [p for p in discovered if p in serial_set]
            if serial:
                results.append(run_shard("serial", serial))

    return write_suite_report(output, results, args.platform, args.sha, args.suite, started)
