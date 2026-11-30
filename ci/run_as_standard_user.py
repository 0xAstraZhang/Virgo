"""Launch a Windows CI command under a pure non-Administrators Standard User account.

Used by .github/workflows/windows-sandbox.yml to prove native Windows Standard
AppContainer isolation passes under a pure *Users-only Standard User token
(TokenElevationType == 1 / Default, IsUserAnAdmin() == False, S-1-5-32-544
absent from TokenGroups), not only under elevated runneradmin or UAC split tokens.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from ctypes import wintypes as w
from pathlib import Path

if sys.platform != "win32":  # pragma: no cover - Windows CI helper
    raise SystemExit("ci/run_as_standard_user.py requires Windows")

import win32api
import win32con
import win32event
import win32job
import win32process
import win32security
from win32com.shell import shell

LOGON_WITH_PROFILE = 1
ADMINISTRATORS_SID = "S-1-5-32-544"


class _StartupInfoW(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("lpReserved", w.LPWSTR),
        ("lpDesktop", w.LPWSTR),
        ("lpTitle", w.LPWSTR),
        ("dwX", w.DWORD),
        ("dwY", w.DWORD),
        ("dwXSize", w.DWORD),
        ("dwYSize", w.DWORD),
        ("dwXCountChars", w.DWORD),
        ("dwYCountChars", w.DWORD),
        ("dwFillAttribute", w.DWORD),
        ("dwFlags", w.DWORD),
        ("wShowWindow", w.WORD),
        ("cbReserved2", w.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", w.HANDLE),
        ("hStdOutput", w.HANDLE),
        ("hStdError", w.HANDLE),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", w.HANDLE),
        ("hThread", w.HANDLE),
        ("dwProcessId", w.DWORD),
        ("dwThreadId", w.DWORD),
    ]


_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_advapi32.CreateProcessWithLogonW.argtypes = [
    w.LPCWSTR,
    w.LPCWSTR,
    w.LPCWSTR,
    w.DWORD,
    w.LPCWSTR,
    w.LPWSTR,
    w.DWORD,
    ctypes.c_void_p,
    w.LPCWSTR,
    ctypes.POINTER(_StartupInfoW),
    ctypes.POINTER(_ProcessInformation),
]
_advapi32.CreateProcessWithLogonW.restype = w.BOOL

# pywin32's CreateJobObject requires a name; the CI launch uses a private unnamed job.
_create_job = ctypes.WinDLL("kernel32", use_last_error=True).CreateJobObjectW
_create_job.argtypes = [ctypes.c_void_p, w.LPCWSTR]
_create_job.restype = w.HANDLE


def inspect_current_token() -> dict[str, object]:
    """Include deny-only Administrators membership when checking a split token."""
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        groups = win32security.GetTokenInformation(token, win32security.TokenGroups)
        admins = win32security.ConvertStringSidToSid(ADMINISTRATORS_SID)
        return {
            "username": os.environ.get("USERNAME"),
            "is_user_an_admin": bool(shell.IsUserAnAdmin()),
            "token_elevation": int(win32security.GetTokenInformation(token, win32security.TokenElevation)),
            "token_elevation_type": win32security.GetTokenInformation(token, win32security.TokenElevationType),
            "has_administrators_sid": any(sid == admins for sid, _ in groups),
        }
    finally:
        token.Close()


def assert_standard_user() -> int:
    info = inspect_current_token()
    print(json.dumps(info, indent=2))
    failures: list[str] = []
    if info["is_user_an_admin"]:
        failures.append("IsUserAnAdmin() must be False")
    if info["token_elevation"] != 0:
        failures.append(f"TokenElevation must be 0, got {info['token_elevation']}")
    if info["token_elevation_type"] != win32security.TokenElevationTypeDefault:
        failures.append(
            f"TokenElevationType must be {win32security.TokenElevationTypeDefault} (pure Standard User), "
            f"got {info['token_elevation_type']}"
        )
    if info["has_administrators_sid"]:
        failures.append(f"TokenGroups must not contain {ADMINISTRATORS_SID}")
    if failures:
        raise SystemExit("Standard user token check failed: " + "; ".join(failures))
    return 0


def launch_as_user(
    username: str,
    password: str,
    command: list[str],
    cwd: Path,
    *,
    domain: str = ".",
    log_file: Path | None = None,
    timeout_s: float = 1200.0,
) -> int:
    cmdline = subprocess.list2cmdline(command)
    cmd_buf = ctypes.create_unicode_buffer(cmdline)
    startup = _StartupInfoW()
    startup.cb = ctypes.sizeof(startup)
    proc_info = _ProcessInformation()

    with ExitStack() as handles:
        job = _create_job(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        handles.callback(win32api.CloseHandle, job)
        info_class = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, info_class)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, info_class, limits)

        if not _advapi32.CreateProcessWithLogonW(
            username, domain, password, LOGON_WITH_PROFILE, None, cmd_buf,
            subprocess.CREATE_NO_WINDOW | win32con.CREATE_SUSPENDED,
            None, str(cwd), ctypes.byref(startup), ctypes.byref(proc_info),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        process, thread = proc_info.hProcess, proc_info.hThread
        handles.callback(win32api.CloseHandle, process)
        handles.callback(win32api.CloseHandle, thread)
        try:
            win32job.AssignProcessToJobObject(job, process)
        except Exception:
            win32process.TerminateProcess(process, 1)
            raise
        win32process.ResumeThread(thread)
        status = win32event.WaitForSingleObject(process, max(1, int(timeout_s * 1000)))
        if status == win32event.WAIT_TIMEOUT:
            win32job.TerminateJobObject(job, 124)
            win32event.WaitForSingleObject(process, 5000)
            rc = 124
        else:
            rc = win32process.GetExitCodeProcess(process)
        win32job.TerminateJobObject(job, 1)

    if log_file is not None and log_file.exists():
        sys.stdout.write(log_file.read_text(encoding="utf-8", errors="replace"))
        sys.stdout.flush()
    return rc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inspect-token", action="store_true")
    parser.add_argument("--assert-standard-user", action="store_true")
    parser.add_argument("--username")
    parser.add_argument("--domain", default=".")
    parser.add_argument("--password-env", default="VIRGO_STD_PASSWORD")
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("--timeout", type=float, default=1200.0)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    if args.inspect_token:
        print(json.dumps(inspect_current_token(), indent=2))
        return 0
    if args.assert_standard_user:
        return assert_standard_user()

    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not args.username or not cmd:
        parser.error("--username and a command after '--' are required")
    password = os.environ.get(args.password_env)
    if not password:
        parser.error(f"Environment variable {args.password_env} is unset or empty")
    return launch_as_user(
        args.username,
        password,
        cmd,
        args.cwd.resolve(),
        domain=args.domain,
        log_file=args.log_file,
        timeout_s=args.timeout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
