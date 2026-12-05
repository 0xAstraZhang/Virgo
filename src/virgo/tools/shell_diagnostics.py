"""Explain common shell failures using the effective sandbox policy."""

from __future__ import annotations

import ntpath
import re
from dataclasses import asdict, dataclass
from pathlib import PureWindowsPath

from ..i18n import english

_NETWORK_RE = re.compile(
    r"could not resolve|failed to resolve|name resolution|getaddrinfo|name or service not known|nodename nor servname|"
    r"dns (?:error|lookup failed)|couldn.t connect|connection refused|network (?:is )?unreachable|econnrefused|enetunreach|"
    r"connect[^\n]*(?:not permitted|permission denied|eacces|eperm)", re.I,
)
_SERVICE_RE = re.compile(r"(?:^|[\s;/|&])(?:mdls|mdfind|security|pbpaste|pbcopy|open)(?=\s|$)")
_WRITE_ERROR_RE = re.compile(
    r"read-only file system|\berofs\b|errno 30\b|failure writing output|failed writing (?:body|received data)"
    r"|failed to create the file|cannot create (?:regular file|directory)", re.I,
)
_PERMISSION_RE = re.compile(
    r"operation not permitted|permission denied|access is denied|access to the path[^\n]* is denied"
    r"|unauthorizedaccessexception|errno (?:1|13)\b|\b(?:eperm|eacces)\b", re.I,
)
_WINDOWS_PATH = re.compile(r"""(?:[a-z]:[/\\]|\\\\)[^'"<>|:\r\n]+""", re.I)
_TMP_PATH = re.compile(r"""(?:^|[\s"'=:(>])/(?:private/)?tmp(?:/|[\s"'&;|):]|$)""")
_HEREDOC_TMP_RE = re.compile(
    r"cannot create temp file for here[- ]document[ \t]*$"
    r"|\bhere[- ]document\b[^\n]*(?:operation not permitted|permission denied|read-only file system)", re.I | re.M,
)


@dataclass(frozen=True)
class SandboxHint:
    code: str
    dimension: str
    message_key: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _hint(code, dimension, suffix):
    key = f"tools.output.sandbox_{suffix}_hint"
    return SandboxHint(code, dimension, key, english(key))


def sandbox_failure_details(command: str, output_text: str, boundary: dict | None) -> SandboxHint | None:
    if not isinstance(boundary, dict) or boundary.get("provider") != "sandbox":
        return None
    effective = (boundary.get("effective") or {}).get("native_process") or boundary.get("requested") or {}
    if effective.get("unrestricted"):
        return None
    backend = boundary.get("backend")
    if effective.get("network_allowed") is False and _NETWORK_RE.search(output_text):
        return _hint("network_disabled", "network_allowed", "network")
    if backend == "seatbelt" and _SERVICE_RE.search(command) and re.search(
        r"not permitted|not allowed|denied|connection invalid|couldn.t communicate", output_text, re.I,
    ):
        return _hint("host_service_restricted", "host_services", "service")

    windows = backend == "windows-appcontainer"
    write_paths = effective.get("write_paths") or []
    tmp_read_only = not windows and not any(
        (p.rstrip("/") or "/") in {"/", "/tmp", "/private/tmp"} for p in write_paths
    )
    heredoc_tmp_denied = tmp_read_only and _HEREDOC_TMP_RE.search(output_text)
    write_error = _WRITE_ERROR_RE.search(output_text)
    if not (heredoc_tmp_denied or write_error or _PERMISSION_RE.search(output_text)):
        return None
    output = ntpath.normcase(output_text) if windows else output_text
    if any((ntpath.normcase(p) if windows else p) in output for p in effective.get("read_deny_paths", [])):
        return _hint("read_protected_path", "read_paths", "private_read")
    if windows and not write_error:
        roots = [PureWindowsPath(p) for p in effective.get("read_paths", [])]
        for line in output_text.splitlines():
            if re.search(r"access (?:is denied|to the path.* is denied)|permission denied", line, re.I):
                for match in _WINDOWS_PATH.finditer(line):
                    path = PureWindowsPath(ntpath.normpath(match[0].rstrip()))
                    if not any(path.is_relative_to(root) for root in roots):
                        return _hint("read_outside_boundary", "read_paths", "read")

    if heredoc_tmp_denied:
        return _hint("heredoc_tmp_denied", "write_paths", "heredoc")
    if tmp_read_only and (_TMP_PATH.search(output_text) or _TMP_PATH.search(command)):
        return _hint("tmp_read_only", "write_paths", "tmp")
    workspace = boundary.get("workspace")
    workspace_writable = bool(workspace) and any(
        (ntpath.normcase(workspace) if windows else workspace) == (ntpath.normcase(p) if windows else p)
        for p in write_paths
    )
    if (
        not write_paths
        or (not workspace_writable and boundary.get("mode") == "read-only")
        or (
            not workspace_writable
            and all(
                p.replace("\\", "/").rstrip("/").endswith("/scratch") or "/cache/" in p.replace("\\", "/")
                for p in write_paths
            )
        )
    ):
        return _hint("read_only_mode", "write_paths", "windows_readonly" if windows else "readonly")
    return _hint("write_outside_boundary", "write_paths", "windows_write" if windows else "write")


def sandbox_failure_hint(command: str, output_text: str, boundary: dict | None) -> str | None:
    hint = sandbox_failure_details(command, output_text, boundary)
    return hint.message if hint else None
