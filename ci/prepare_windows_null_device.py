"""CI-only helper aligning GitHub Actions Windows Server \\Device\\Null with Win11 Feature 60692039.

Windows 11 servicing builds with updated null.sys (10.0.26100.8972+, WIL Feature 60692039)
natively grant ALL APPLICATION PACKAGES (S-1-15-2-1) and ALL RESTRICTED APPLICATION PACKAGES
(S-1-15-2-2) 0x001201BF on \\Device\\Null. Stock Windows Server 2022/2025 CI runners omit
those ACEs.

Virgo production code never mutates \\Device\\Null: unsupported Windows hosts default to
No-Limit with WSL2 / No-Limit / Update Windows guidance and fail closed on explicit sandbox
modes. This CI helper exists solely to:
  1. Verify that stock Windows Server runners actually trigger the unsupported-OS fallback
     and fail-closed precheck (--verify-unsupported).
  2. Apply Microsoft's exact null.sys 10.0.26100.9818 ACEs onto \\Device\\Null on the CI
     runner so the full Standard AppContainer isolation suite (including NUL/DEVNULL and
     pure non-Admin Standard User acceptance) can execute end to end.
"""
from __future__ import annotations

import argparse
import os
import struct
import sys
import tempfile
from contextlib import contextmanager
from ctypes import c_int32
from pathlib import Path
from unittest.mock import patch

if sys.platform == "win32":
    import win32file
    import win32security

DEVICE_PATH = r"\\?\GLOBALROOT\Device\Null"
READ_CONTROL = 0x00020000
WRITE_DAC = 0x00040000
DACL_SECURITY_INFORMATION = 0x00000004
SE_DACL_PROTECTED = 0x1000
UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000

ACCESS_ALLOWED_ACE_TYPE = 0
NULL_SYS_APPCONTAINER_MASK = 0x001201BF  # Exact mask written by Microsoft null.sys 10.0.26100.9818
NULL_REQUIRED_MASK = 0x0012019F  # FILE_GENERIC_READ | FILE_GENERIC_WRITE
TARGET_SIDS = ("S-1-15-2-1", "S-1-15-2-2")


# Self-relative SECURITY_DESCRIPTOR offsets are relative to the beginning of the buffer.
# Keep ACEs as bytes: PyACL.AddAccessAllowedAce reorders unrelated entries and
# PyACL.GetAce cannot represent every callback and object ACE we must preserve.
_SD_HEADER = struct.Struct("<BBHLLLL")
_ACL_HEADER = struct.Struct("<BBHHH")


@contextmanager
def _open_null(access):
    handle = win32file.CreateFile(DEVICE_PATH, access, 0x7, None, win32file.OPEN_EXISTING, 0, None)
    try:
        yield handle
    finally:
        handle.Close()


def _ace_sid(ace: bytes) -> bytes | None:
    if len(ace) < 8:
        return None
    ace_type = ace[0]
    if ace_type in {0, 1, 2, 3, 9, 10, 13, 14}:
        offset = 8
    elif ace_type in {5, 6, 7, 8, 11, 12, 15, 16} and len(ace) >= 12:
        flags = struct.unpack_from("<I", ace, 8)[0]
        offset = 12 + (16 if flags & 1 else 0) + (16 if flags & 2 else 0)
    else:
        return None
    if offset + 8 > len(ace) or ace[offset] != 1:
        return None
    end = offset + 8 + 4 * ace[offset + 1]
    return ace[offset:end] if end <= len(ace) else None


def _read_null_dacl(handle):
    raw_sd = bytes(win32security.GetKernelObjectSecurity(handle, DACL_SECURITY_INFORMATION))
    _, _, control, _, _, _, offset = _SD_HEADER.unpack_from(raw_sd)
    if not offset:
        return None, control, []
    revision, _, size, ace_count, _ = _ACL_HEADER.unpack_from(raw_sd, offset)
    raw = raw_sd[offset:offset + size]
    aces: list[bytes] = []
    pos = 8
    for _ in range(ace_count):
        if pos + 4 > len(raw):
            raise OSError("Malformed DACL on \\Device\\Null")
        size = struct.unpack_from("<H", raw, pos + 2)[0]
        if size < 4 or pos + size > len(raw):
            raise OSError("Malformed ACE on \\Device\\Null")
        aces.append(raw[pos : pos + size])
        pos += size
    return revision, control, aces


def _has_aap_access(aces: list[bytes], sid_raw: bytes) -> bool:
    for ace in aces:
        if ace[0] == ACCESS_ALLOWED_ACE_TYPE and not (ace[1] & 0x08) and _ace_sid(ace) == sid_raw:
            mask = struct.unpack_from("<I", ace, 4)[0]
            if (mask & NULL_REQUIRED_MASK) == NULL_REQUIRED_MASK:
                return True
    return False


def check_null_device() -> bool:
    with _open_null(READ_CONTROL) as handle:
        revision, _, aces = _read_null_dacl(handle)
        sid = bytes(win32security.ConvertStringSidToSid(TARGET_SIDS[0]))
        return revision is None or _has_aap_access(aces, sid)


def prepare_null_device() -> None:
    with _open_null(READ_CONTROL | WRITE_DAC) as handle:
        acl_rev, control, aces = _read_null_dacl(handle)
        if acl_rev is None:
            print(r"\Device\Null has a NULL DACL; no change needed.")
            return
        target_bytes = [bytes(win32security.ConvertStringSidToSid(sid)) for sid in TARGET_SIDS]
        if all(_has_aap_access(aces, raw) for raw in target_bytes):
            print(r"\Device\Null already grants S-1-15-2-1 and S-1-15-2-2 (Win11 Feature 60692039 parity).")
            return
        target_set = set(target_bytes)
        retained = [ace for ace in aces if _ace_sid(ace) not in target_set]
        added = [
            struct.pack("<BBHI", ACCESS_ALLOWED_ACE_TYPE, 0, 8 + len(raw), NULL_SYS_APPCONTAINER_MASK) + raw
            for raw in target_bytes
        ]
        new_aces = retained + added
        total_len = 8 + sum(len(ace) for ace in new_aces)
        acl = _ACL_HEADER.pack(acl_rev, 0, total_len, len(new_aces), 0) + b"".join(new_aces)
        # Set only the DACL. Preserve defaulted, auto-inheritance, and protection flags.
        sd_control = 0x8004 | (control & 0x1508)  # SE_SELF_RELATIVE | SE_DACL_PRESENT
        header = _SD_HEADER.pack(1, 0, sd_control, 0, 0, 0, _SD_HEADER.size)
        descriptor = win32security.SECURITY_DESCRIPTOR(header + acl)
        protection = (
            PROTECTED_DACL_SECURITY_INFORMATION
            if (control & SE_DACL_PROTECTED)
            else UNPROTECTED_DACL_SECURITY_INFORMATION
        )
        # pywin32 accepts a signed Win32 LONG for the security-information bitmask.
        info = c_int32(DACL_SECURITY_INFORMATION | protection).value
        win32security.SetKernelObjectSecurity(handle, info, descriptor)
        _, _, verified = _read_null_dacl(handle)
        if not all(_has_aap_access(verified, raw) for raw in target_bytes):
            raise RuntimeError(r"Failed to verify S-1-15-2-1 / S-1-15-2-2 ACEs on \Device\Null")
        print(
            r"Prepared \Device\Null with Microsoft null.sys 10.0.26100.9818 ACEs "
            "(S-1-15-2-1 and S-1-15-2-2, mask 0x001201BF)."
        )


def verify_unsupported_fallback() -> None:
    """Verify real stock unsupported-Windows behavior before CI prepares \\Device\\Null."""
    if check_null_device():
        print(
            r"Runner natively grants S-1-15-2-1 on \Device\Null (Win11 Feature 60692039); "
            "skipping pre-prep unsupported-OS check."
        )
        return

    from virgo.execution import ExecutionUnavailable, default_execution_mode, is_windows_sandbox_supported
    from virgo.harness.session import AgentSession
    from virgo.harness.ui import UI
    from virgo.sandbox.windows_sandbox import precheck_windows_sandbox

    assert is_windows_sandbox_supported() is False
    assert default_execution_mode() == "no-limit"

    class _CaptureUI(UI):
        def __init__(self):
            self.lines: list[str] = []

        def print(self, text="", style=None):
            self.lines.append(str(text))

    with tempfile.TemporaryDirectory(prefix="virgo-unsupported-win-") as tmp:
        root = Path(tmp)
        home = root / "home"
        workspace = root / "proj"
        home.mkdir()
        workspace.mkdir()
        with patch.dict(os.environ, VIRGO_HOME=str(home)):
            for first_start in (True, False):
                ui = _CaptureUI()
                session = AgentSession(workspace, home=home, ui=ui, model="faux/test", session=None,
                                       extensions=False, refresh_models=False)
                try:
                    if first_start:
                        assert session.services["execution"].selected_mode_id == "no-limit"
                        notice = "\n".join(ui.lines)
                        assert all(word in notice for word in ("WSL2", "No-Limit", "Update Windows")), notice
                    else:
                        assert not any("WSL2" in line for line in ui.lines), ui.lines
                finally:
                    session.shutdown()

            try:
                precheck_windows_sandbox()
            except ExecutionUnavailable as exc:
                assert exc.reason == "windows_null_device_unavailable", exc.reason
                text = str(exc)
                assert "WSL2" in text and "No-Limit" in text and "Update Windows" in text, text
            else:
                raise AssertionError("Expected precheck_windows_sandbox() to fail closed on stock Windows Server")
    print("Verified real unsupported-Windows fallback (default no-limit, 3-option notice, and fail-closed precheck).")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help=r"Check whether \Device\Null allows S-1-15-2-1")
    group.add_argument(
        "--verify-unsupported",
        action="store_true",
        help="Verify unsupported-Windows default No-Limit + notice + fail-closed precheck before CI prep",
    )
    args = parser.parse_args()
    if sys.platform != "win32":
        print("Not running on native Windows; nothing to do.")
        return 0
    if args.check:
        ok = check_null_device()
        print(f"null_device_allows_appcontainer={ok}")
        return 0 if ok else 1
    if args.verify_unsupported:
        verify_unsupported_fallback()
        return 0
    prepare_null_device()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
