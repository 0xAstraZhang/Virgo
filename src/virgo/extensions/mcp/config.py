"""Validate MCP endpoints, redact connection secrets and derive stable tool identities."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from urllib.parse import unquote, unquote_plus, urlsplit

CALL_TIMEOUT = 300.0
_ENV_VAR = re.compile(r"\$\{(\w+)\}")
_SECRET_NAME = re.compile(r"token|password|secret|credential|api[-_]?key|authorization", re.I)


class MCPConnectionError(Exception):
    def __init__(self, message: str, *, stderr: str = "", boundary: dict | None = None):
        super().__init__(message)
        self.stderr = stderr
        self.boundary = boundary


class MCPCallCancelled(Exception):
    pass


def _expand(value: str) -> str:
    return _ENV_VAR.sub(lambda match: os.environ.get(match.group(1), ""), value)


def _validate_tool_patterns(value, field: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise MCPConnectionError(f"MCP server {field} must be a list of nonempty strings")
    return tuple(item.strip() for item in value)


@dataclass(frozen=True)
class _StdioEndpoint:
    command: str
    args: list[str]
    env: dict[str, str]


@dataclass(frozen=True)
class _URLEndpoint:
    transport: str
    url: str
    headers: dict[str, str]


def _timeout(config: dict, field: str, default: float) -> float:
    value = config.get(field, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise MCPConnectionError(f"MCP server {field} must be a positive number")
    return float(value)


def _stdio_endpoint(config: dict) -> _StdioEndpoint:
    raw_command = config.get("command")
    if not isinstance(raw_command, str) or not raw_command.strip():
        raise MCPConnectionError("MCP server command must be a nonempty string")
    command = _expand(raw_command).strip()
    if not command:
        raise MCPConnectionError("MCP server command expanded to an empty string")

    raw_args = config.get("args")
    if raw_args is None:
        args: list[str] = []
    elif not isinstance(raw_args, list) or any(not isinstance(item, str) for item in raw_args):
        raise MCPConnectionError("MCP server args must be a list of strings")
    else:
        args = [_expand(item) for item in raw_args]

    raw_env = config.get("env")
    if raw_env is None:
        env: dict[str, str] = {}
    elif not isinstance(raw_env, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in raw_env.items()
    ):
        raise MCPConnectionError("MCP server env must be an object mapping string keys to string values")
    else:
        env = {key: _expand(value) for key, value in raw_env.items()}

    return _StdioEndpoint(command, args, env)


class _RepeatedKeys(dict):
    """A JSON object that contained duplicate member names before conversion to a dict."""


def _json_object(pairs):
    obj = dict(pairs)
    return obj if len(obj) == len(pairs) else _RepeatedKeys(obj)


def _url_endpoint(config: dict, transport: str) -> _URLEndpoint:
    url = config["url"]
    if not isinstance(url, str) or not url or re.search(r"[\s\x00-\x1f\x7f-\x9f#]", url):
        raise MCPConnectionError("MCP server url must be an absolute HTTP(S) URL without whitespace, controls or fragments")
    try:
        parts = urlsplit(url)
        authority = parts.netloc.rsplit("@", 1)[-1]
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or "\\" in authority
            or not re.fullmatch(r"(?:\[[^\]]+\]|[^:\[\]]+)(?::[0-9]+)?", authority)
        ):
            raise ValueError
        _ = parts.port  # urlsplit validates the port range on access.
        parts.hostname.encode("idna")
        url.encode("utf-8")
    except ValueError:
        raise MCPConnectionError("MCP server url requires an HTTP(S) scheme, hostname and valid port") from None

    raw = config.get("headers", {})
    if not isinstance(raw, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in raw.items()):
        raise MCPConnectionError("MCP server headers must be an object mapping strings to strings")
    if isinstance(raw, _RepeatedKeys):
        raise MCPConnectionError("MCP server headers contain a duplicate name")
    headers = {}
    variables = {var for value in raw.values() for var in _ENV_VAR.findall(value)}
    missing = sorted(variables.difference(os.environ))
    if missing:
        raise MCPConnectionError(f"MCP server headers reference unset environment variables: {', '.join(missing)}")
    for name, value in raw.items():
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise MCPConnectionError("MCP server headers contain an invalid HTTP field name")
        if name.lower() in headers:
            raise MCPConnectionError(f"MCP server headers contain a duplicate name: {name}")
        expanded = _expand(value)
        if not re.fullmatch(r"[\t\x20-\x7e]*", expanded) or expanded != expanded.strip(" \t"):
            raise MCPConnectionError(f"MCP server headers contain an invalid HTTP field value for {name}")
        headers[name.lower()] = expanded
    return _URLEndpoint(transport, url, headers)


@dataclass(frozen=True)
class _ServerConfig:
    endpoint: _StdioEndpoint | _URLEndpoint
    timeout: float
    call_timeout: float
    include_tools: tuple[str, ...] | None
    exclude_tools: tuple[str, ...]

    def allows(self, name: str) -> bool:
        included = self.include_tools is None or any(fnmatch.fnmatchcase(name, p) for p in self.include_tools)
        return included and not any(fnmatch.fnmatchcase(name, p) for p in self.exclude_tools)


def _validate_config(config: dict) -> _ServerConfig:
    if not isinstance(config, dict):
        raise MCPConnectionError("MCP server configuration must be a JSON object")
    if ("command" in config) == ("url" in config):
        raise MCPConnectionError("MCP server requires exactly one of command and url")
    stdio = "command" in config
    selectors = {}
    for key in ("type", "transport"):
        if key in config:
            value = config[key]
            if not isinstance(value, str) or value not in {"stdio", "http", "streamable-http", "sse"}:
                raise MCPConnectionError(f"MCP server {key} is not a supported transport")
            selectors[key] = "streamable-http" if value == "http" else value
    if len(set(selectors.values())) > 1:
        raise MCPConnectionError("MCP server type and transport disagree")
    transport = next(iter(selectors.values()), "stdio" if stdio else "streamable-http")
    if (transport == "stdio") != stdio:
        raise MCPConnectionError(f"MCP server {'/'.join(selectors)} conflicts with the configured endpoint")
    for field in (("headers",) if stdio else ("args", "env")):
        if field in config:
            raise MCPConnectionError(f"MCP server {field} is incompatible with {transport}")
    endpoint = _stdio_endpoint(config) if stdio else _url_endpoint(config, transport)
    return _ServerConfig(
        endpoint=endpoint,
        timeout=_timeout(config, "timeout", 30.0),
        call_timeout=_timeout(config, "callTimeout", CALL_TIMEOUT),
        include_tools=_validate_tool_patterns(config.get("includeTools"), "includeTools"),
        exclude_tools=_validate_tool_patterns(config.get("excludeTools"), "excludeTools") or (),
    )


def _config_fingerprint(endpoint: _StdioEndpoint | _URLEndpoint) -> str:
    # Persistent approvals hash the original field names and sorted mapping items.
    fields = {name: sorted(value.items()) if isinstance(value, dict) else value
              for name, value in vars(endpoint).items()}
    payload = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _secrets(config: dict) -> tuple[str, ...]:
    """Values that must not reach diagnostics or the terminal."""
    raw_env = config.get("env")
    values = [value for value in raw_env.values() if isinstance(value, str)] if isinstance(raw_env, dict) else []
    raw_args = config.get("args")
    args = [value for value in raw_args if isinstance(value, str)] if isinstance(raw_args, list) else []
    sensitive = []
    previous = ""
    for value in args:
        if _SECRET_NAME.search(previous):
            sensitive.append(value)
        name, separator, data = value.partition("=")
        if separator and _SECRET_NAME.search(name):
            sensitive.append(data)
        previous = value if value.startswith("-") else ""
    found = {_expand(value) for value in [*values, *sensitive]}
    headers = config.get("headers")
    if isinstance(headers, dict):
        for name, value in headers.items():
            if not isinstance(value, str):
                continue
            expanded = _expand(value)
            components = [expanded, *(os.environ.get(var, "") for var in _ENV_VAR.findall(value))]
            for component in components:
                found.update((component, unquote(component)))
            if isinstance(name, str) and name.lower() in {"authorization", "proxy-authorization"}:
                # Peers may quote the credential without its authentication scheme.
                auth_parts = expanded.split(maxsplit=1)
                if len(auth_parts) == 2:
                    credential = auth_parts[1]
                    found.update(form for form in (credential, unquote(credential)) if len(form) >= 3)
    url = config.get("url")
    if isinstance(url, str):
        try:
            parts = urlsplit(url)
        except ValueError:
            pass  # URL validation errors never include the supplied URL.
        else:
            for value in (parts.username, parts.password):
                if value:
                    found.update((value, unquote(value)))
            for pair in parts.query.split("&"):
                value = pair.partition("=")[2]
                found.update((value, unquote(value), unquote_plus(value)))
    return tuple(found - {""})


def _norm(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", value)


def tool_name(server: str, tool: str, *, disambiguate: bool = False) -> str:
    raw = f"mcp__{_norm(server)}__{_norm(tool)}"
    if len(raw) <= 64 and not disambiguate:
        return raw
    digest = hashlib.sha256(f"{server}\0{tool}".encode()).hexdigest()[:8]
    return f"{raw[:55]}_{digest}"
