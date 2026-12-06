"""Native sandbox behavior specific to macOS."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from tests.support.harness import run_turn, tool_reply, tool_results
from tests.support.sandbox import native_session, python_command
from tests.support.shell import selected

pytestmark = pytest.mark.native


def test_macos_tmp_symlink_grant_and_real_path_dialog(make_session):
    """Approving /tmp/<dir> resolves to /private/tmp/<dir> and works for Read and Shell."""
    native = native_session(make_session, {"darwin"})
    with tempfile.TemporaryDirectory(prefix="virgo-tmp-", dir="/tmp") as raw_dir:
        raw_path = Path("/tmp") / Path(raw_dir).name
        real_path = raw_path.resolve()
        assert str(raw_path) != str(real_path)
        sample = real_path / "data.txt"
        sample.write_text("from-tmp")

        shell = selected(native).tool_name
        cmd = {"command": python_command(native, "from pathlib import Path; print(Path('data.txt').read_text())"),
               "workdir": str(raw_path)}
        native.ui.answers.extend(["y", "y"])
        run_turn(
            native, "Read via /tmp symlink and run approved shell command",
            tool_reply("read", {"path": str(raw_path / "data.txt")}),
            tool_reply(shell, cmd),
            "done",
            reset=True,
        )
        read_res, shell_res = tool_results(native)[-2:]
        assert not read_res.is_error and "from-tmp" in read_res.text(), read_res.text()
        assert not shell_res.is_error and "from-tmp" in shell_res.text(), shell_res.text()
        # Both approval dialogs must display the resolved real path (/private/tmp/...).
        assert len(native.ui.questions) == 2
        assert all(str(real_path) in q for q in native.ui.questions)


def test_macos_seatbelt_trust_evaluation_agent_follows_network_mode(make_session):
    """Seatbelt enforces TrustEvaluationAgent lookup only when shell network is enabled."""
    native = native_session(make_session, {"darwin"})
    shell = selected(native).tool_name
    probe = (
        "import ctypes\n"
        "lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')\n"
        "port = ctypes.c_uint32\n"
        "lookup = lib.bootstrap_look_up\n"
        "lookup.argtypes = [port, ctypes.c_char_p, ctypes.POINTER(port)]\n"
        "out = port()\n"
        "status = lookup(port.in_dll(lib, 'bootstrap_port'), b'com.apple.TrustEvaluationAgent', ctypes.byref(out))\n"
        "print(f'status={status} port={bool(out.value)}')\n"
        "raise SystemExit(0 if status == 0 and out.value else 1)\n"
    )
    cmd = {"command": python_command(native, probe)}

    native.services["execution"].select_mode("workspace-edit")
    run_turn(native, "Probe TrustEvaluationAgent with network enabled", tool_reply(shell, cmd), "done", reset=True)
    allowed = tool_results(native)[-1]
    assert not allowed.is_error and "status=0 port=True" in allowed.text(), allowed.text()

    native.services["execution"].select_mode("read-only")
    run_turn(native, "Probe TrustEvaluationAgent with network disabled", tool_reply(shell, cmd), "done", reset=True)
    denied = tool_results(native)[-1]
    assert denied.is_error and "port=False" in denied.text(), denied.text()
