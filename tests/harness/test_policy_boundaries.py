"""Broker policy boundary tests: symlinks, $HOME carveouts, and platform default mode selection."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import virgo.execution as ex
from virgo.ai.providers import faux
from virgo.execution import ExecutionUnavailable
from virgo.sandbox.platform import NativePolicy

from tests.support.execution import profile_session
from tests.support.harness import RecordingUI, run_turn, tool_reply, tool_results


@pytest.mark.parametrize("network_allowed", [False, True])
def test_macos_trust_evaluation_requires_network_permission(tmp_path, network_allowed):
    policy = NativePolicy(tmp_path, read_only=True, network_allowed=network_allowed, private_paths=(), grants=())
    _, _, profile = policy._macos(Path("/usr/bin/sandbox-exec"), tmp_path)
    if network_allowed:
        assert '(allow mach-lookup (global-name "com.apple.TrustEvaluationAgent"))' in profile.splitlines()
    else:
        assert "com.apple.TrustEvaluationAgent" not in profile


@pytest.mark.skipif(os.name != "posix", reason="POSIX metadata symlink")
def test_claude_md_symlink_to_agents_md_and_single_file_edit(broker_session, project, tmp_path):
    """CLAUDE.md -> AGENTS.md works seamlessly; single external file Edit reuses session grant."""
    agents = project / "AGENTS.md"
    agents.write_text("project instructions")
    claude = project / "CLAUDE.md"
    claude.symlink_to(agents)

    external_rc = tmp_path / ".zshrc"
    external_rc.write_text("export FOO=1\n")

    session = broker_session(ui=RecordingUI(["y", "n"]))
    run_turn(
        session, "Read CLAUDE.md, update AGENTS.md, edit approved external file twice, and decline .virgo write",
        tool_reply("read", {"path": "CLAUDE.md"}),
        faux.reply(tools=[
            ("write", {"path": "AGENTS.md", "content": "updated instructions"}),
            ("edit", {"path": str(external_rc), "old_string": "export FOO=1", "new_string": "export FOO=2"}),
        ]),
        faux.reply(tools=[
            ("edit", {"path": str(external_rc), "old_string": "export FOO=2", "new_string": "export FOO=3"}),
            ("write", {"path": ".virgo/settings.json", "content": "{}"}),
        ]),
        "done",
        reset=True,
    )
    read_res, agents_write, edit1_res, edit2_res, virgo_write = tool_results(session)
    assert not read_res.is_error and "project instructions" in read_res.text()
    assert not agents_write.is_error and agents.read_text() == "updated instructions"
    assert not edit1_res.is_error, edit1_res.text()
    assert not edit2_res.is_error, edit2_res.text()
    assert external_rc.read_text() == "export FOO=3\n"
    assert virgo_write.is_error and virgo_write.details["status"] == "resource_denied"
    # Approval prompt #0 shows only the resolved external file (reused for edit2); prompt #1 is .virgo.
    assert len(session.ui.questions) == 2
    assert str(external_rc.resolve()) in session.ui.questions[0]
    assert ".virgo" in session.ui.questions[1]


@pytest.mark.skipif(os.name != "posix", reason="POSIX $HOME workspace")
def test_posix_home_as_workspace_carves_out_private_dir(make_session, tmp_path, monkeypatch):
    """POSIX workspace containing private ~/.virgo runs cleanly while hiding private state."""
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    private_dir = fake_home / ".virgo"
    private_dir.mkdir(mode=0o700)
    (private_dir / "private").mkdir(parents=True, exist_ok=True)
    (private_dir / "private" / "auth.json").write_text('{"secret": "top-secret"}')
    (fake_home / "notes.txt").write_text("hello home")

    monkeypatch.setenv("VIRGO_HOME", str(private_dir))
    session = make_session(
        cwd=fake_home, home=private_dir,
        settings={"execution": {"mode": "workspace-edit"}},
        extensions=False, refresh_models=False,
    )
    try:
        scratch = session.session_scratch_dir(session.store)
        roots = {str(fake_home.resolve()), str(scratch)}
        assert set(session.main.execution_context.resources.read_paths) == roots
        system = session.main.request_context([]).system
        boundary = json.loads(system.split("<execution_boundary>")[1].split("\n", 1)[0])
        assert set(boundary["mode_defaults"]["read_paths"]) == roots
        run_turn(
            session, "Work inside $HOME while private .virgo stays carved out",
            faux.reply(tools=[
                ("read", {"path": "notes.txt"}),
                ("read", {"path": ".virgo/private/auth.json"}),
                ("write", {"path": "created.txt", "content": "ok"}),
                ("write", {"path": str(scratch / "working.txt"), "content": "cached"}),
                ("glob", {"pattern": "**/*"}),
            ]),
            "done",
            reset=True,
        )
        read_ok, read_priv, write_ok, scratch_write, glob_ok = tool_results(session)
        assert not read_ok.is_error and "hello home" in read_ok.text()
        assert read_priv.is_error and read_priv.details["status"] == "resource_denied"
        assert read_priv.details["boundary"]["reason"] == "protected_path"
        assert not write_ok.is_error and (fake_home / "created.txt").read_text() == "ok"
        assert not scratch_write.is_error and (scratch / "working.txt").read_text() == "cached"
        assert not glob_ok.is_error and "auth.json" not in glob_ok.text()
    finally:
        session.shutdown()


def _windows_sandbox(monkeypatch, *, supported, precheck):
    """Replace Windows capability discovery on the actual session setup path."""
    backend = SimpleNamespace(precheck_windows_sandbox=precheck)
    monkeypatch.setattr("virgo.sandbox.windows_acl.is_windows_appcontainer_supported", lambda: supported)
    monkeypatch.setitem(sys.modules, "virgo.sandbox.windows_sandbox", backend)
    monkeypatch.setattr("virgo.sandbox.windows_sandbox", backend, raising=False)
    monkeypatch.setattr("virgo.execution_policy.is_native_windows", lambda: True)
    monkeypatch.setattr("virgo.harness.session.is_native_windows", lambda: True)
    return backend


def test_native_windows_defaults_to_workspace_edit_and_prechecks_appcontainer(project, monkeypatch):
    """Supported Win11 (Feature 60692039) defaults to Workspace-Edit with no experimental badge."""
    precheck = Mock()
    fake_ws = _windows_sandbox(monkeypatch, supported=True, precheck=precheck)
    assert ex.is_windows_sandbox_supported() is True
    assert ex.default_execution_mode() == "workspace-edit"

    ui = RecordingUI()
    with profile_session(project, ui=ui) as session:
        assert session.services["execution"].selected_mode_id == "workspace-edit"
        precheck.assert_called()
        # No startup No-Limit / WSL2 / experimental warning on supported Win11
        assert not any("experimental" in line.lower() or "no-limit" in line.lower() for line in ui.lines)

        session.prompt("/permissions list")
        assert "experimental" not in ui.lines[-1].lower()
        session.prompt("/permissions show")
        assert "[experimental]" not in ui.lines[-1].lower()

        # Precheck fails closed cleanly when Windows filtering services (BFE/MpsSvc) are unavailable
        def fail_network_services():
            raise ExecutionUnavailable(
                "Windows network isolation requires the running BFE service.",
                reason="windows_network_isolation_unavailable",
                dimension="windows_appcontainer_sandbox",
            )

        fake_ws.precheck_windows_sandbox = fail_network_services
        with pytest.raises(ExecutionUnavailable) as exc_info:
            session.services["execution"].select_mode("read-only")
        assert exc_info.value.reason == "windows_network_isolation_unavailable"
        assert session.services["execution"].selected_mode_id == "workspace-edit"


def test_unsupported_native_windows_defaults_to_no_limit_with_guidance(project, monkeypatch):
    """Unsupported Windows (without Feature 60692039 / \\Device\\Null AAP) defaults to No-Limit with 3 options."""
    import struct

    import virgo.sandbox.windows_acl as wa

    # Pure-Python DACL check: stock Server 2025 (WD-only) fails, Win11 null.sys 0x1201BF (AC) passes,
    # explicit DENY on AC fails, and NULL DACL passes.
    def _ace(ace_type: int, mask: int, sid: bytes) -> bytes:
        return struct.pack("<BBHI", ace_type, 0, 8 + len(sid), mask) + sid

    wd_only = [_ace(0, 0x001201BF, wa.WORLD_SID_BYTES)]
    win11_null = [*wd_only, _ace(0, 0x001201BF, wa.AAP_SID_BYTES)]
    denied_aap = [_ace(1, 0x00000002, wa.AAP_SID_BYTES), *win11_null]
    assert wa.dacl_allows_aap_null_access(wd_only) is False
    assert wa.dacl_allows_aap_null_access(win11_null) is True
    assert wa.dacl_allows_aap_null_access(denied_aap) is False
    assert wa.dacl_allows_aap_null_access([], is_null=True) is True

    def fail_null_device():
        raise ExecutionUnavailable(
            "Native Windows AppContainer sandboxing requires Windows 11 with updated null.sys "
            "(Feature 60692039). Options:\n"
            "  1. WSL2\n"
            "  2. No-Limit (--permission no-limit)\n"
            "  3. Update Windows",
            reason="windows_null_device_unavailable",
            dimension="windows_null_device",
        )

    _windows_sandbox(monkeypatch, supported=False, precheck=fail_null_device)
    assert ex.is_windows_sandbox_supported() is False
    assert ex.default_execution_mode() == "no-limit"

    # Explicit No-Limit does not probe Windows AppContainer support or emit the default-downgrade notice.
    explicit_ui = RecordingUI()
    fail_probe = Mock(return_value=False)

    monkeypatch.setattr(wa, "is_windows_appcontainer_supported", fail_probe)
    with profile_session(project, ui=explicit_ui, settings={"execution": {"mode": "no-limit"}}) as explicit:
        assert explicit.services["execution"].selected_mode_id == "no-limit"
        fail_probe.assert_not_called()
        assert not any("WSL2" in line for line in explicit_ui.lines)
    monkeypatch.setattr(wa, "is_windows_appcontainer_supported", lambda: False)

    ui = RecordingUI()
    with profile_session(project, ui=ui) as session:
        assert session.services["execution"].selected_mode_id == "no-limit"
        notice = "\n".join(ui.lines)
        assert "WSL2" in notice
        assert "No-Limit" in notice
        assert "Update Windows" in notice
        assert "60692039" in notice

        # Second startup in the same VIRGO_HOME must not repeat the one-time notice.
        ui2 = RecordingUI()
        with profile_session(project, ui=ui2):
            assert not any("WSL2" in line for line in ui2.lines)

        # Explicit sandbox selection fails closed with the 3 options rather than falling back silently.
        with pytest.raises(ExecutionUnavailable) as exc_info:
            session.services["execution"].select_mode("workspace-edit")
        assert exc_info.value.reason == "windows_null_device_unavailable"
        msg = str(exc_info.value)
        assert "WSL2" in msg and "No-Limit" in msg and "Update Windows" in msg
        assert session.services["execution"].selected_mode_id == "no-limit"
