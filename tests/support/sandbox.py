"""Native process acceptance helpers. Availability never counts as successful isolation."""

from __future__ import annotations

import json
import os
import shlex
import sys
import time

import pytest

from tests.support.harness import run_tool, wait_until
from tests.support.shell import selected
from tests.support.workers import in_worker


def python_command(session, source):
    argv = [sys.executable, "-I", "-S", "-c", source]
    if selected(session).tool_name == "powershell":
        return "& " + " ".join("'" + v.replace("'", "''") + "'" for v in argv)
    return shlex.join(argv)


def run(session, command, **arguments):
    return run_tool(session, "Execute this isolation acceptance operation", selected(session).tool_name,
                    {"command": command, **arguments})


def cancel_after_ready(session, command, ready, *, timeout, wait):
    """Abort a real foreground command after its payload acknowledges startup."""
    with in_worker(lambda: run(session, command, timeout=timeout), name="foreground", timeout=wait) as pending:
        try:
            wait_until(lambda: ready.exists() or pending.done(), timeout=wait)
        finally:
            if not pending.done():
                session.abort()
        result = pending.result(timeout=wait)
        assert ready.exists(), result.text()
        return result


def assert_stays_absent(path, seconds):
    """Observe the entire delayed-write window after the foreground process exits."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        assert not path.exists(), f"Descendant retained write access to {path}"
        time.sleep(0.05)
    assert not path.exists()


def native_session(make_session, platforms, *, persist: bool = False):
    required = os.environ.get("VIRGO_REQUIRE_SANDBOX_TESTS") == "1"
    if sys.platform not in platforms:
        if required:
            pytest.fail("Native acceptance requested on the wrong platform")
        pytest.skip("Other-platform native acceptance")
    settings = {"execution": {"mode": "workspace-edit"}}
    if sys.platform == "win32":
        import shutil

        from virgo.execution import is_windows_sandbox_supported

        if not required and not is_windows_sandbox_supported():
            pytest.skip(
                "Native Windows sandbox requires Windows 11 with updated null.sys "
                "(Feature 60692039); set VIRGO_REQUIRE_SANDBOX_TESTS=1 to fail instead"
            )
        executable = shutil.which("pwsh")
        assert executable, "PowerShell 7 is required by native Windows acceptance"
        settings["shell"] = {"executable": executable}
    session = make_session(
        persist=persist,
        settings=settings,
        refresh_models=False,
    )
    result = run(session, python_command(session, "print('sandbox-ready')"))
    assert not result.is_error, result.text()
    boundary = result.details["boundary"]
    assert boundary["provider"] == "sandbox" and boundary["state"] == "established", json.dumps(boundary)
    assert boundary["payload_started"] is True and "sandbox-ready" in result.text()
    return session
