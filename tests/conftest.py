from __future__ import annotations

import base64
import errno
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from virgo.ai.providers import faux
from virgo.harness import shell_commands as _shell_commands
from virgo.harness.session import AgentSession
from virgo.tools import shell as _shell_tools

from tests.support.harness import RecordingUI, faux_replies
from tests.support.terminal import HAS_PTY

_ORIG_DISCOVER_SHELLS = _shell_tools.discover_shells
_ORIG_PROBE_SHELL = _shell_tools.probe_shell
_SHELL_CATALOG_CACHE: dict[tuple[str, bool], tuple[_shell_tools.Shell, ...]] = {}


def pytest_collection_modifyitems(config, items):
    if HAS_PTY:
        return
    skip = pytest.mark.skip(reason="needs a POSIX pseudo terminal")
    for item in items:
        if item.get_closest_marker("pty"):
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("VIRGO_HOME", str(home))
    monkeypatch.delenv("VIRGO_MODEL", raising=False)
    faux.reset()
    yield
    faux.reset()


@pytest.fixture
def project(tmp_path) -> Path:
    p = tmp_path / "proj"
    p.mkdir()
    return p


@pytest.fixture
def force_cross_device_move(monkeypatch):
    def force(source):
        operation = "rename" if sys.platform == "win32" else "link"
        original = getattr(os, operation)

        def across_devices(src, dst, *args, **kwargs):
            if src == source:
                raise OSError(errno.EXDEV, "cross-device move")
            return original(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, operation, across_devices)

    return force


@pytest.fixture
def pixel_png(project) -> str:
    """Write a one-pixel PNG and return its expected base64 payload."""
    data = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg=="
    (project / "pixel.png").write_bytes(base64.b64decode(data))
    return data


@pytest.fixture
def python_command(tmp_path):
    """Quote for an explicit selected shell, or the host native shell."""
    directory = tmp_path / "python commands"
    directory.mkdir()
    count = 0

    def command(source, *, shell=None):
        nonlocal count
        count += 1
        script = directory / f"command-{count}.py"
        script.write_text(source, encoding="utf-8", newline="\n")
        argv = [sys.executable, str(script)]
        if shell is not None:
            if shell.tool_name == "powershell":
                return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
            return shlex.join(argv)
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)

    return command


@pytest.fixture
def make_session(project):
    made = []

    def factory(*responses, first_prompt=None, ui=None, approval="ask", persist=False, settings=None, **kw) -> AgentSession:
        faux.script("test", *faux_replies(responses))
        configured = dict(settings or {})
        # Most tests exercise Host command/process behavior directly. Keep the
        # fixture explicit so changing the product default cannot silently turn
        # them into native-sandbox tests; default-mode coverage uses AgentSession.
        # Migration tests opt out by supplying sandbox/execution configuration.
        cwd = kw.pop("cwd", project)
        home_override = kw.get("home")
        user_dir = Path(home_override) if home_override else Path(os.environ["VIRGO_HOME"])
        if not {"execution", "sandbox"}.intersection(configured):
            configured["execution"] = {"mode": "no-limit"}
            marker = user_dir / "migrations" / "windows-sandbox-unsupported-notice"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch(exist_ok=True)
        shell_cfg = configured.get("shell")
        exec_cfg = configured.get("execution")
        exec_mode = exec_cfg.get("mode") if isinstance(exec_cfg, dict) else None
        if shell_cfg is None:
            configured_shell = "auto"
        elif isinstance(shell_cfg, dict):
            configured_shell = shell_cfg.get("executable", "auto")
        else:
            configured_shell = None
        choice = os.environ.get("VIRGO_SHELL") or configured_shell
        can_reuse_shells = (
            "shell_catalog" not in kw
            and choice == "auto"
            and exec_mode in {"no-limit", "read-only", "workspace-edit"}
            and "sandbox" not in configured
            and not (user_dir / "settings.json").exists()
            and not (Path(cwd) / ".virgo" / "settings.json").exists()
            and _shell_commands.discover_shells is _ORIG_DISCOVER_SHELLS
            and _shell_commands.probe_shell is _ORIG_PROBE_SHELL
            and _shell_tools.discover_shells is _ORIG_DISCOVER_SHELLS
            and _shell_tools.probe_shell is _ORIG_PROBE_SHELL
        )
        orig_probe = _shell_commands.probe_shell
        if can_reuse_shells:
            execute = exec_mode == "no-limit"
            cache_key = (os.environ.get("PATH", ""), execute)
            catalog = _SHELL_CATALOG_CACHE.get(cache_key)
            if catalog is None:
                catalog = tuple(_ORIG_DISCOVER_SHELLS(execute=execute))
                _SHELL_CATALOG_CACHE[cache_key] = catalog
            kw["shell_catalog"] = catalog
            by_exec = {sh.executable: sh for sh in catalog}

            def _fast_probe(value: str, *, t=None, execute: bool = True):
                if execute == cache_key[1] and value in by_exec:
                    return by_exec[value]
                return orig_probe(value, t=t, execute=execute)

            _shell_commands.probe_shell = _fast_probe
        try:
            s = AgentSession(
                cwd,
                ui=ui or RecordingUI(),
                model="faux/test",
                session=kw.pop("session", "new" if persist else None),
                approval_policy=approval,
                settings=configured,
                # These local fixtures create their own extension files deliberately.
                trust_project_extensions=kw.pop("trust_project_extensions", True),
                **kw,
            )
        finally:
            if can_reuse_shells:
                _shell_commands.probe_shell = orig_probe
        made.append(s)
        if first_prompt is not None:
            s.prompt(first_prompt)
        return s

    yield factory
    for s in made:
        s.shutdown()


@pytest.fixture
def trash(tmp_path, monkeypatch):
    """Send deleted sessions to a local folder instead of the system trash; record (source, destination)."""
    directory = tmp_path / "trash"
    directory.mkdir()
    moved = []

    def move(path):
        source = Path(path)
        destination = directory / source.name
        source.rename(destination)
        moved.append((source, destination))

    monkeypatch.setattr("send2trash.send2trash", move)
    return moved


@pytest.fixture
def broker_session(make_session, monkeypatch, tmp_path):
    """Exercise broker decisions without launching an OS sandbox."""
    from virgo.execution import ExecutionUnavailable
    from virgo.sandbox.native import NativeExecutor

    from tests.support.execution import sandbox_config

    monkeypatch.setattr("virgo.sandbox.native.platform_backend", lambda: ("not-launched", tmp_path))
    if sys.platform == "win32":
        monkeypatch.setattr("virgo.sandbox.windows_sandbox.precheck_windows_sandbox", lambda: None)

    def unavailable(*args, **kwargs):
        raise ExecutionUnavailable("Native backend deliberately unavailable in broker test", reason="backend_unavailable")

    monkeypatch.setattr(NativeExecutor, "run_process", unavailable)

    def factory(*responses, preset="workspace-edit", settings=None, **kw):
        from virgo.harness.settings import deep_merge

        return make_session(*responses, settings=deep_merge(sandbox_config(preset), settings or {}), **kw)
    return factory
