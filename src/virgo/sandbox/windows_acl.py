"""Session-level Windows NTFS/ReFS ACL helpers using single-call OS inheritance.

Uses GetNamedSecurityInfoW / SetNamedSecurityInfoW (SE_FILE_OBJECT,
DACL_SECURITY_INFORMATION) with an explicit canonical binary ACL builder.
There is no per-file Python directory walk, no hardlink scanner, and no
retained per-file handle table.

Key Windows kernel invariants enforced here:
- Workspace writable grants omit FILE_DELETE_CHILD (0x40) and apply DELETE
  (0x10000) inherit-only so the workspace root cannot be deleted and protected
  children cannot be deleted/renamed via parent directory rights.
- Protected subpaths (such as unapproved project ``.virgo`` metadata and
  read-only subpaths) use SE_DACL_PROTECTED with explicit non-session host
  ACEs preserved and the session SID restricted to READ_EXECUTE (0x001200A9),
  because Windows' AppContainer access check ignores ACCESS_DENIED_ACE
  targeting AppContainer SIDs (S-1-15-2-*).
"""
from __future__ import annotations

import base64
import ctypes
import errno
import os
import stat
import struct
import sys
import threading
from contextlib import closing, contextmanager
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .._win32 import (
    DWORD,
    HANDLE,
    PSID,
    WORD,
)
from .._win32 import (
    bind_api as _api,
)
from .._win32 import (
    is_reparse_point as _is_reparse_point,
)

__all__ = [
    "AAP_SID_BYTES",
    "ALL_APPLICATION_PACKAGES_SID",
    "NULL_DEVICE_REQUIRED_ACCESS",
    "WORLD_SID_BYTES",
    "acl_state_lock",
    "ancestor_lacks_aap",
    "can_open_write_dac",
    "capture_dacl_snapshot",
    "dacl_allows_aap_null_access",
    "grant_root_access",
    "has_aap_read_access",
    "is_appcontainer_package_sid",
    "is_dacl_protected",
    "is_native_x64_win10_plus",
    "is_protected_readonly_for_sid",
    "is_windows_appcontainer_supported",
    "null_device_allows_appcontainer",
    "protect_readonly_path",
    "revoke_sid_from_root",
    "scan_residual_aces",
]

PACL = ctypes.c_void_p

ALL_APPLICATION_PACKAGES_SID = "S-1-15-2-1"
# Well-known binary SIDs (MS-DTYP 2.4.2.2):
# S-1-15-2-1 (APPLICATION PACKAGE AUTHORITY\ALL APPLICATION PACKAGES)
AAP_SID_BYTES = struct.pack("<BB6sII", 1, 2, b"\x00\x00\x00\x00\x00\x0f", 2, 1)
# S-1-1-0 (Everyone / World)
WORLD_SID_BYTES = struct.pack("<BB6sI", 1, 1, b"\x00\x00\x00\x00\x00\x01", 0)

SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000

SE_DACL_PROTECTED = 0x1000

# ACE types
ACCESS_ALLOWED_ACE_TYPE = 0
_DENY_ACE_TYPES = frozenset({1, 6, 10, 12})
_STANDARD_ACE_TYPES = frozenset({0, 1, 2, 3, 9, 10, 13, 14})
_OBJECT_ACE_TYPES = frozenset({5, 6, 7, 8, 11, 12, 15, 16})

# ACE flags
OBJECT_INHERIT_ACE = 0x01
CONTAINER_INHERIT_ACE = 0x02
INHERIT_ONLY_ACE = 0x08
INHERITED_ACE = 0x10

# NTFS file access masks
FILE_READ_DATA = 0x00000001
FILE_WRITE_DATA = 0x00000002
FILE_APPEND_DATA = 0x00000004
FILE_READ_EA = 0x00000008
FILE_WRITE_EA = 0x00000010
FILE_EXECUTE = 0x00000020
FILE_DELETE_CHILD = 0x00000040
FILE_READ_ATTRIBUTES = 0x00000080
FILE_WRITE_ATTRIBUTES = 0x00000100
DELETE = 0x00010000
READ_CONTROL = 0x00020000
WRITE_DAC = 0x00040000
WRITE_OWNER = 0x00080000
SYNCHRONIZE = 0x00100000
GENERIC_ALL = 0x10000000
GENERIC_EXECUTE = 0x20000000
GENERIC_WRITE = 0x40000000
GENERIC_READ = 0x80000000

FILE_GENERIC_READ = (
    READ_CONTROL | FILE_READ_DATA | FILE_READ_ATTRIBUTES | FILE_READ_EA | SYNCHRONIZE
)  # 0x00120089
FILE_GENERIC_EXECUTE = (
    READ_CONTROL | FILE_READ_ATTRIBUTES | FILE_EXECUTE | SYNCHRONIZE
)  # 0x001200A0
READ_EXECUTE_MASK = FILE_GENERIC_READ | FILE_GENERIC_EXECUTE  # 0x001200A9

_WRITE_SPECIFIC_BITS = (
    FILE_WRITE_DATA | FILE_APPEND_DATA | FILE_WRITE_EA | FILE_WRITE_ATTRIBUTES
)  # 0x00000116
FILE_GENERIC_WRITE = READ_CONTROL | _WRITE_SPECIFIC_BITS | SYNCHRONIZE  # 0x00120116
NULL_DEVICE_REQUIRED_ACCESS = FILE_GENERIC_READ | FILE_GENERIC_WRITE  # 0x0012019F

# Writable directory root mask: no DELETE on root itself, NEVER FILE_DELETE_CHILD (0x40).
WRITE_NO_DELETE_MASK = READ_EXECUTE_MASK | _WRITE_SPECIFIC_BITS  # 0x001201BF
# Standard Modify without FILE_DELETE_CHILD (0x40), WRITE_DAC, WRITE_OWNER.
MODIFY_NO_DELETE_CHILD_MASK = WRITE_NO_DELETE_MASK | DELETE  # 0x001301BF

_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102
_ACL_STATE_MUTEX_NAME = "Local\\VirgoAppContainerStateLock"

_MUTEX_INIT_LOCK = threading.Lock()
_ACL_STATE_MUTEX_HANDLE: HANDLE | None = None

if sys.platform == "win32":
    import win32event
    import win32file
    import win32security

    from .._win32 import GetCurrentProcess as _GetCurrentProcess
    from .._win32 import IsWow64Process2 as _IsWow64Process2
    from .._win32 import system_dll, win32_call

    # Install the exact packed ACL, including opaque ACE types and directory inheritance.
    _SetNamedSecurityInfoW = _api(
        system_dll("advapi32.dll"), "SetNamedSecurityInfoW",
        [w.LPWSTR, DWORD, DWORD, PSID, PSID, PACL, PACL], DWORD,
    )


def _get_state_mutex() -> HANDLE:
    global _ACL_STATE_MUTEX_HANDLE
    if _ACL_STATE_MUTEX_HANDLE:
        return _ACL_STATE_MUTEX_HANDLE
    with _MUTEX_INIT_LOCK:
        if not _ACL_STATE_MUTEX_HANDLE:
            # Default user DACL (lpMutexAttributes=None) in session-local Local\ namespace;
            # requires zero Administrator privileges and synchronizes concurrent Virgo processes.
            _ACL_STATE_MUTEX_HANDLE = win32_call(win32event.CreateMutex, None, False, _ACL_STATE_MUTEX_NAME)
    return _ACL_STATE_MUTEX_HANDLE


@contextmanager
def acl_state_lock(timeout_ms: int = 30000):
    """Cross-process per-user mutex serializing shared DACL RMW and DOS drive allocation."""
    handle = _get_state_mutex()
    status = win32_call(win32event.WaitForSingleObject, handle, timeout_ms)
    if status not in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
        if status == _WAIT_TIMEOUT:
            raise TimeoutError("Timed out waiting for Windows sandbox state mutex")
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        win32event.ReleaseMutex(handle)


def _normalize_win_path(path: str | Path) -> str:
    raw = os.path.abspath(os.fspath(path))
    if len(raw) >= 248 and not raw.startswith("\\\\?\\"):
        if raw.startswith("\\\\"):
            return "\\\\?\\UNC\\" + raw[2:]
        return "\\\\?\\" + raw
    return raw


def _sid_str_to_bytes(sid_str: str) -> bytes:
    return bytes(win32_call(win32security.ConvertStringSidToSid, sid_str))


def _build_ace(ace_type: int, ace_flags: int, access_mask: int, sid_bytes: bytes) -> bytes:
    return struct.pack("<BBHI", ace_type, ace_flags, 8 + len(sid_bytes), access_mask) + sid_bytes


def _ace_sid_bytes(ace: bytes) -> bytes | None:
    if len(ace) < 8:
        return None
    ace_type = ace[0]
    if ace_type in _STANDARD_ACE_TYPES:
        offset = 8
    elif ace_type in _OBJECT_ACE_TYPES and len(ace) >= 12:
        obj_flags = struct.unpack_from("<I", ace, 8)[0]
        offset = 12 + (16 if obj_flags & 1 else 0) + (16 if obj_flags & 2 else 0)
    else:
        return None
    if offset + 8 > len(ace) or ace[offset] != 1:
        return None
    end = offset + 8 + 4 * ace[offset + 1]
    return ace[offset:end] if end <= len(ace) else None


def dacl_allows_aap_null_access(aces: list[bytes], *, is_null: bool = False) -> bool:
    """Return True if a parsed DACL grants S-1-15-2-1 read/write access (0x0012019F)."""
    if is_null:
        return True
    allowed = 0
    denied = 0
    for ace in aces:
        if len(ace) < 8 or (ace[1] & INHERIT_ONLY_ACE):
            continue
        sid = _ace_sid_bytes(ace)
        if sid is None:
            continue
        raw_mask = struct.unpack_from("<I", ace, 4)[0]
        mask = raw_mask
        if raw_mask & GENERIC_ALL:
            mask |= NULL_DEVICE_REQUIRED_ACCESS
        if raw_mask & GENERIC_READ:
            mask |= FILE_GENERIC_READ
        if raw_mask & GENERIC_WRITE:
            mask |= FILE_GENERIC_WRITE
        if ace[0] in _DENY_ACE_TYPES and sid in (AAP_SID_BYTES, WORLD_SID_BYTES):
            denied |= mask & ~allowed
        elif ace[0] == ACCESS_ALLOWED_ACE_TYPE and sid == AAP_SID_BYTES:
            allowed |= mask & ~denied
    return (allowed & NULL_DEVICE_REQUIRED_ACCESS) == NULL_DEVICE_REQUIRED_ACCESS


def is_native_x64_win10_plus() -> bool:
    """Return True only for native x64 Python running on x64 Windows 10+."""
    if sys.platform != "win32":
        return False
    if sys.getwindowsversion().major < 10 or ctypes.sizeof(ctypes.c_void_p) != 8:
        return False
    try:
        process_machine, native_machine = WORD(), WORD()
        if not _IsWow64Process2(
            _GetCurrentProcess(), ctypes.byref(process_machine), ctypes.byref(native_machine)
        ):
            return False
        return process_machine.value == 0 and native_machine.value == 0x8664
    except (AttributeError, OSError):
        return False


def null_device_allows_appcontainer() -> bool:
    """Read-only probe checking whether \\Device\\Null grants S-1-15-2-1 read/write access.

    Windows 11 servicing builds with updated null.sys (10.0.26100.8972+, WIL Feature
    60692039) natively grant ALL APPLICATION PACKAGES (S-1-15-2-1) 0x001201BF on
    \\Device\\Null so unelevated Standard AppContainer children can open NUL and
    subprocess.DEVNULL. Older Windows 10, older Windows 11, and stock Windows Server
    2022/2025 lack this ACE and return False.
    """
    if sys.platform != "win32":
        return False
    try:
        with closing(_open_file(r"\\?\GLOBALROOT\Device\Null", READ_CONTROL)) as handle:
            descriptor = win32_call(win32security.GetKernelObjectSecurity, handle, DACL_SECURITY_INFORMATION)
            parsed = _parse_dacl(bytes(descriptor), r"\Device\Null")
        return dacl_allows_aap_null_access(parsed.aces, is_null=parsed.is_null)
    except OSError:
        return False


def is_windows_appcontainer_supported() -> bool:
    """Return True when native x64 Windows 10+ grants S-1-15-2-1 on \\Device\\Null."""
    return is_native_x64_win10_plus() and null_device_allows_appcontainer()


def _ace_mask(ace: bytes) -> int:
    return struct.unpack_from("<I", ace, 4)[0] if len(ace) >= 8 else 0


def _canonical_order(aces: list[bytes]) -> list[bytes]:
    exp_deny: list[bytes] = []
    exp_allow: list[bytes] = []
    inh_deny: list[bytes] = []
    inh_allow: list[bytes] = []
    for ace in aces:
        inherited = bool(ace[1] & INHERITED_ACE)
        is_deny = ace[0] in _DENY_ACE_TYPES
        if not inherited:
            (exp_deny if is_deny else exp_allow).append(ace)
        else:
            (inh_deny if is_deny else inh_allow).append(ace)
    return exp_deny + exp_allow + inh_deny + inh_allow


@dataclass
class _ParsedDacl:
    revision: int
    protected: bool
    is_null: bool
    aces: list[bytes]


def _parse_dacl(descriptor: bytes, label: str) -> _ParsedDacl:
    # Self-relative SECURITY_DESCRIPTOR: revision, control and four 32-bit offsets.
    _, _, control, _, _, _, offset = struct.unpack_from("<BBHLLLL", descriptor)
    protected = bool(control & SE_DACL_PROTECTED)
    if not offset:
        return _ParsedDacl(2, protected, True, [])
    acl_rev, _, acl_size, ace_count, _ = struct.unpack_from("<BBHHH", descriptor, offset)
    raw = descriptor[offset:offset + acl_size]
    aces: list[bytes] = []
    pos = 8
    for _ in range(ace_count):
        if pos + 4 > len(raw):
            raise OSError(f"Malformed DACL on {label}")
        ace_size = struct.unpack_from("<H", raw, pos + 2)[0]
        if ace_size < 4 or pos + ace_size > len(raw):
            raise OSError(f"Malformed ACE in DACL on {label}")
        aces.append(raw[pos : pos + ace_size])
        pos += ace_size
    return _ParsedDacl(acl_rev, protected, False, aces)


def _read_dacl(win_path: str) -> _ParsedDacl:
    descriptor = win32_call(win32security.GetNamedSecurityInfo, win_path, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION)
    return _parse_dacl(bytes(descriptor), win_path)


def _open_file(path: str, access: int, flags: int = 0):
    return win32_call(win32file.CreateFile, path, access, 0x7, None, win32file.OPEN_EXISTING, flags, None)


def _pack_acl(revision: int, aces: list[bytes]) -> ctypes.Array[ctypes.c_char]:
    has_object = any(ace[0] in _OBJECT_ACE_TYPES for ace in aces)
    acl_rev = max(revision, 4 if has_object else 2)
    acl_size = 8 + sum(len(ace) for ace in aces)
    if acl_size > 65535 or len(aces) > 65535:
        raise OSError(f"Constructed DACL exceeds 64KB Windows ACL limit ({acl_size} bytes)")
    payload = struct.pack("<BBHHH", acl_rev, 0, acl_size, len(aces), 0) + b"".join(aces)
    return ctypes.create_string_buffer(payload, acl_size)


def _apply_dacl(win_path: str, revision: int, aces: list[bytes], sec_info: int) -> None:
    acl_buf = _pack_acl(revision, _canonical_order(aces))
    path_buf = ctypes.create_unicode_buffer(win_path)
    err = _SetNamedSecurityInfoW(
        path_buf,
        SE_FILE_OBJECT,
        sec_info,
        None,
        None,
        ctypes.cast(acl_buf, PACL),
        None,
    )
    if err != 0:
        raise ctypes.WinError(err)


def _write_dacl_preserving_protection(win_path: str, previous: _ParsedDacl, new_aces: list[bytes]) -> None:
    if previous.protected:
        sec_info = DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
        entries = new_aces
    else:
        sec_info = DACL_SECURITY_INFORMATION
        entries = [ace for ace in new_aces if not (ace[1] & INHERITED_ACE)]
    _apply_dacl(win_path, previous.revision, entries, sec_info)


def _is_directory_no_follow(path: str | Path) -> bool:
    return stat.S_ISDIR(os.lstat(path).st_mode)


def is_appcontainer_package_sid(sid_bytes: bytes) -> bool:
    """Return True if ``sid_bytes`` is a per-package AppContainer SID (S-1-15-2-<r1>-...).

    Excludes well-known S-1-15-2-1 (ALL APPLICATION PACKAGES) and S-1-15-2-2 (ARAP),
    which have only two sub-authorities.
    """
    return (
        len(sid_bytes) >= 16
        and sid_bytes[0] == 1
        and sid_bytes[1] >= 3
        and sid_bytes[2:8] == b"\x00\x00\x00\x00\x00\x0f"
        and struct.unpack_from("<I", sid_bytes, 8)[0] == 2
    )


def _has_other_appcontainer_sid(aces: list[bytes], exclude_sid_bytes: bytes | None) -> bool:
    for ace in aces:
        raw = _ace_sid_bytes(ace)
        if raw is not None and is_appcontainer_package_sid(raw) and raw != exclude_sid_bytes:
            return True
    return False


def grant_root_access(path: str | Path, sid_str: str, *, writable: bool) -> None:
    """Grant ``sid_str`` read-only or writable access on ``path`` in one OS call.

    Directories receive OI|CI inheritable ACEs propagated by SetNamedSecurityInfoW.
    Writable directories deliberately omit FILE_DELETE_CHILD (0x40) and apply
    DELETE (0x10000) inherit-only (OI|CI|IO) so protected children cannot be
    deleted or renamed via parent directory rights.
    """
    win_path = _normalize_win_path(path)
    sid_bytes = _sid_str_to_bytes(sid_str)
    is_dir = _is_directory_no_follow(win_path)
    with acl_state_lock():
        previous = _read_dacl(win_path)
        if previous.is_null:
            raise OSError(errno.EPERM, "Refusing to overwrite a NULL DACL on Windows", win_path)

        base_aces = [
            ace
            for ace in previous.aces
            if not (
                not (ace[1] & INHERITED_ACE)
                and ace[0] not in _DENY_ACE_TYPES
                and _ace_sid_bytes(ace) == sid_bytes
            )
        ]

        if is_dir:
            oi_ci = OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
            if writable:
                new_entries = [
                    _build_ace(ACCESS_ALLOWED_ACE_TYPE, oi_ci, WRITE_NO_DELETE_MASK, sid_bytes),
                    _build_ace(ACCESS_ALLOWED_ACE_TYPE, oi_ci | INHERIT_ONLY_ACE, DELETE, sid_bytes),
                ]
            else:
                new_entries = [
                    _build_ace(ACCESS_ALLOWED_ACE_TYPE, oi_ci, READ_EXECUTE_MASK, sid_bytes)
                ]
        else:
            mask = MODIFY_NO_DELETE_CHILD_MASK if writable else READ_EXECUTE_MASK
            new_entries = [_build_ace(ACCESS_ALLOWED_ACE_TYPE, 0, mask, sid_bytes)]

        _write_dacl_preserving_protection(win_path, previous, base_aces + new_entries)


def capture_dacl_snapshot(path: str | Path, exclude_sid_str: str | None = None) -> dict[str, Any]:
    """Snapshot protection state and non-session explicit ACEs before protecting ``path``."""
    win_path = _normalize_win_path(path)
    previous = _read_dacl(win_path)
    exclude_bytes = _sid_str_to_bytes(exclude_sid_str) if exclude_sid_str else None
    has_other_ac = _has_other_appcontainer_sid(previous.aces, exclude_bytes)
    explicit_b64 = [
        base64.b64encode(ace).decode("ascii")
        for ace in previous.aces
        if not (ace[1] & INHERITED_ACE)
        and (exclude_bytes is None or _ace_sid_bytes(ace) != exclude_bytes)
        and not (
            (raw := _ace_sid_bytes(ace)) is not None and is_appcontainer_package_sid(raw)
        )
    ]
    return {
        "was_protected": previous.protected and not has_other_ac,
        "has_other_appcontainer_sid": has_other_ac,
        "original_explicit_aces_b64": explicit_b64,
    }


def is_dacl_protected(path: str | Path) -> bool:
    """Return True if ``path`` currently has SE_DACL_PROTECTED set."""
    return _read_dacl(_normalize_win_path(path)).protected


def is_protected_readonly_for_sid(path: str | Path, sid_str: str) -> bool:
    """Return True if ``path`` already has protected read-only ACEs for ``sid_str``."""
    win_path = _normalize_win_path(path)
    sid_bytes = _sid_str_to_bytes(sid_str)
    parsed = _read_dacl(win_path)
    if not parsed.protected:
        return False
    sid_aces = [ace for ace in parsed.aces if _ace_sid_bytes(ace) == sid_bytes]
    return (
        len(sid_aces) == 1
        and sid_aces[0][0] == ACCESS_ALLOWED_ACE_TYPE
        and _ace_mask(sid_aces[0]) == READ_EXECUTE_MASK
    )


def protect_readonly_path(path: str | Path, sid_str: str) -> None:
    """Restrict ``sid_str`` on ``path`` to read-only via SE_DACL_PROTECTED + ALLOW(RX).

    Preserves all non-session ACEs (keeping full host/user/IDE/git access) as
    explicit entries, drops inherited writable ACEs for ``sid_str``, and adds
    explicit READ_EXECUTE (0x001200A9) for ``sid_str`` in one SetNamedSecurityInfoW call.
    """
    win_path = _normalize_win_path(path)
    sid_bytes = _sid_str_to_bytes(sid_str)
    is_dir = _is_directory_no_follow(win_path)
    flags = (OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE) if is_dir else 0
    with acl_state_lock():
        previous = _read_dacl(win_path)
        if previous.is_null:
            raise OSError(errno.EPERM, "Refusing to overwrite a NULL DACL on Windows", win_path)

        preserved = [
            bytes([ace[0], ace[1] & ~INHERITED_ACE]) + ace[2:]
            for ace in previous.aces
            if _ace_sid_bytes(ace) != sid_bytes
        ]
        readonly_ace = _build_ace(ACCESS_ALLOWED_ACE_TYPE, flags, READ_EXECUTE_MASK, sid_bytes)
        _apply_dacl(
            win_path,
            previous.revision,
            [*preserved, readonly_ace],
            DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
        )


def revoke_sid_from_root(
    path: str | Path,
    sid_str: str,
    *,
    ignore_missing: bool = False,
    restore_unprotected: bool = False,
    original_explicit_aces_b64: list[str] | None = None,
) -> None:
    """Remove all explicit ACEs for ``sid_str`` from ``path`` in one OS call.

    When ``restore_unprotected=True``, restores UNPROTECTED_DACL_SECURITY_INFORMATION
    with ``original_explicit_aces_b64`` so Windows re-inherits parent ACEs and
    propagates ``sid_str`` removal down the subtree—unless another AppContainer
    session SID is still protecting ``path``, in which case only ``sid_str`` is
    removed while preserving SE_DACL_PROTECTED for the surviving session(s).
    """
    win_path = _normalize_win_path(path)
    sid_bytes = _sid_str_to_bytes(sid_str)
    with acl_state_lock():
        try:
            previous = _read_dacl(win_path)
        except OSError as exc:
            if ignore_missing and exc.winerror in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
                return
            raise

        if restore_unprotected and not _has_other_appcontainer_sid(previous.aces, sid_bytes):
            decoded = [
                base64.b64decode(item)
                for item in (original_explicit_aces_b64 or [])
            ]
            keep = [
                ace
                for ace in decoded
                if _ace_sid_bytes(ace) != sid_bytes
                and not (
                    (raw := _ace_sid_bytes(ace)) is not None and is_appcontainer_package_sid(raw)
                )
            ]
            _apply_dacl(
                win_path,
                previous.revision,
                keep,
                DACL_SECURITY_INFORMATION | UNPROTECTED_DACL_SECURITY_INFORMATION,
            )
            return

        if previous.protected:
            retained = [ace for ace in previous.aces if _ace_sid_bytes(ace) != sid_bytes]
            changed = len(retained) != len(previous.aces)
        else:
            explicit_before = [ace for ace in previous.aces if not (ace[1] & INHERITED_ACE)]
            retained = [ace for ace in explicit_before if _ace_sid_bytes(ace) != sid_bytes]
            changed = len(retained) != len(explicit_before)

        if changed:
            _write_dacl_preserving_protection(win_path, previous, retained)


def has_aap_read_access(path: str | Path, *, require_execute: bool = True) -> bool:
    """Return True if ALL APPLICATION PACKAGES (S-1-15-2-1) has read/execute access on ``path``."""
    win_path = _normalize_win_path(path)
    try:
        parsed = _read_dacl(win_path)
    except OSError:
        return False
    if parsed.is_null:
        return True
    needed = (FILE_READ_DATA | FILE_EXECUTE) if require_execute else FILE_READ_DATA
    granted = 0
    for ace in parsed.aces:
        if ace[0] != ACCESS_ALLOWED_ACE_TYPE:
            continue
        if ace[1] & INHERIT_ONLY_ACE:
            continue
        if _ace_sid_bytes(ace) != AAP_SID_BYTES:
            continue
        mask = _ace_mask(ace)
        if mask & GENERIC_ALL:
            return True
        if mask & GENERIC_READ:
            granted |= FILE_GENERIC_READ
        if mask & GENERIC_EXECUTE:
            granted |= FILE_GENERIC_EXECUTE
        granted |= mask
    return (granted & needed) == needed


def can_open_write_dac(path: str | Path) -> bool:
    """Read-only probe checking whether the current user can open ``path`` with WRITE_DAC."""
    try:
        _open_file(_normalize_win_path(path), WRITE_DAC, _FILE_FLAG_BACKUP_SEMANTICS).Close()
        return True
    except OSError:
        return False


def ancestor_lacks_aap(workspace: str | Path) -> bool:
    """Return True if any ancestor directory of ``workspace`` lacks S-1-15-2-1 read access."""
    current = Path(os.path.abspath(os.fspath(workspace))).parent
    while True:
        if not has_aap_read_access(current, require_execute=False):
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def scan_residual_aces(root: str | Path, sid_str: str) -> list[str]:
    """Read-only audit walking ``root`` (pruning reparse points) for remaining ``sid_str`` ACEs."""
    sid_bytes = _sid_str_to_bytes(sid_str)
    root_path = os.path.abspath(os.fspath(root))
    residuals: list[str] = []

    def _check(target: str) -> None:
        try:
            parsed = _read_dacl(_normalize_win_path(target))
        except OSError as exc:
            if exc.winerror in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
                return
            raise
        if any(_ace_sid_bytes(ace) == sid_bytes for ace in parsed.aces):
            residuals.append(target)

    if not os.path.exists(root_path):
        return residuals

    _check(root_path)
    if _is_directory_no_follow(root_path) and not _is_reparse_point(root_path):
        for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
            safe_dirs: list[str] = []
            for dname in dirnames:
                dpath = os.path.join(dirpath, dname)
                _check(dpath)
                if not _is_reparse_point(dpath):
                    safe_dirs.append(dname)
            dirnames[:] = safe_dirs
            for fname in filenames:
                _check(os.path.join(dirpath, fname))

    residuals.sort()
    return residuals
