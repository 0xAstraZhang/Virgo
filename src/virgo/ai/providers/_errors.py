"""Safe diagnostics shared by provider adapters, independent of the Harness."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urlunsplit

from ...diagnostics import capture_error, safe_text

_CONTENT_FILTER = re.compile(
    r"\b(?:content exists risk|content_filter|content_policy_violation|responsibleaipolicyviolation"
    r"|content (?:filtering|management) policy|rejected (?:by|as a result of) (?:the |our )?(?:safety|content moderation) system"
    r"|violates? (?:our )?usage policy)\b", re.I,
)
_INVALID_REQUEST_FIELD = re.compile(
    r"\b(?:invalid|unknown|unrecognized|unsupported|unexpected|missing|bad) (?:request )?"
    r"(?:parameter|argument|field|schema|model|value|tool call id)\b"
    r"|\b(?:parameter|argument|field|model) \S+ (?:does not exist|(?:is )?(?:not supported|not found|invalid|unsupported))\b",
    re.I,
)


def is_content_filter_error(status: int | None, code: str | None, text: str) -> bool:
    if status not in (400, 422, None) or code == "context_length_exceeded":
        return False
    if isinstance(code, str) and code.lower() in ("content_policy_violation", "content_filter"):
        return True
    # A validation error can quote a field named "content_filter".
    return bool(_CONTENT_FILTER.search(text)) and not _INVALID_REQUEST_FIELD.search(text)


def retry_after_seconds(details: dict | None, *, now: float | None = None) -> float | None:
    context = details.get("context", {}) if isinstance(details, dict) else {}
    http = context.get("http", {}) if isinstance(context, dict) else {}
    value = http.get("retry_after") if isinstance(http, dict) else None
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        if not isinstance(value, str):
            return None
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            seconds = max(0.0, date.timestamp() - (datetime.now(UTC).timestamp() if now is None else now))
        except (TypeError, ValueError, OverflowError):
            return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _attribute(value, name):
    """Optional SDK properties can raise when no request/response was attached."""
    try:
        return getattr(value, name, None)
    except Exception:  # diagnostics must not replace the original failure
        return None


def sdk_error_fields(error: Exception) -> tuple[str | None, str]:
    """Prefer the designated error fields over SDK strings that can contain the whole body."""
    code = _attribute(error, "code")
    text = _attribute(error, "message") or str(error) or type(error).__name__
    body = _attribute(error, "body")
    if isinstance(body, dict):
        body = body.get("error", body)
        if isinstance(body, dict):
            code = code or body.get("code")
            if isinstance(message := body.get("message"), str):
                text = message
    return code if isinstance(code, str) else None, text


def _header(headers, name):
    try:
        return headers.get(name)
    except Exception:  # headers are optional metadata, including in test transports
        return None


def auth_secrets(model, token: str = "") -> tuple[str, ...]:
    """Credentials that must be redacted even when echoed in an ordinary header."""
    env = model.api_key_env
    if not env and model.provider in {"anthropic", "openai"}:
        env = model.provider.upper() + "_API_KEY"
    values = [token, model.options.get("apiKey"), model.options.get("token"),
              os.environ.get(env) if isinstance(env, str) else None]
    if model.provider == "anthropic":
        values.append(os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    return tuple(value for value in values if isinstance(value, str) and value)


def model_secrets(model, token: str = "") -> tuple[str, ...]:
    """Collect credentials from the authenticated request model for diagnostics."""
    values = list(auth_secrets(model, token))
    # Custom authentication headers need the same treatment as a normal API key.
    headers = model.options.get("headers")
    if isinstance(headers, dict):
        for name, value in headers.items():
            if isinstance(name, str) and name.lower() not in {"accept", "content-type", "user-agent"}:
                values.append(value)
                if isinstance(value, str) and value.lower().startswith(("bearer ", "basic ")):
                    values.append(value.partition(" ")[2])
    return tuple(value for value in values if isinstance(value, str) and value)


_SENSITIVE_HEADER = re.compile(r"authorization|api[-_]?key|token|cookie|secret|password|passwd|credential", re.I)


def sanitize_headers(headers, *, secrets: Iterable[str] = ()) -> dict[str, str]:
    if hasattr(headers, "multi_items"):
        headers = headers.multi_items()
    elif isinstance(headers, Mapping):
        headers = headers.items()
    result = {}
    secrets = tuple(secrets)
    for name, value in headers:
        name = (name.decode("ascii") if isinstance(name, bytes) else name).lower()
        if name in {"x-codex-turn-state", "chatgpt-account-id"} or _SENSITIVE_HEADER.search(name):
            result[name] = "[redacted]"
        else:
            value = safe_text(value.decode("latin-1") if isinstance(value, bytes) else value, secrets=secrets)
            result[name] = f"{result[name]}, {value}" if name in result else value
    return result


def _endpoint(value) -> str | None:
    """Keep a useful route without credentials, query parameters or fragments."""
    if value is None:
        return None
    try:
        parts = urlsplit(str(value))
        if not parts.hostname:
            return None
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        if parts.port is not None:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except Exception:  # malformed optional URL metadata must not mask the failure
        return None


def _http_context(error, response=None) -> dict:
    """Read only named transport fields; never dump requests, bodies or headers."""
    error_response = _attribute(error, "response")
    if error_response is not None:
        response = error_response
    headers = _attribute(response, "headers")
    request = _attribute(error, "request")
    if request is None and response is not None:
        request = _attribute(response, "request")
    values = {
        "status_code": _attribute(error, "status_code") or _attribute(response, "status_code"),
        "request_id": _attribute(error, "request_id")
        or _attribute(response, "_request_id")
        or _header(headers, "x-request-id") or _header(headers, "request-id") or _header(headers, "x-goog-request-id"),
        "retry_after": _attribute(error, "retry_after") or _header(headers, "retry-after"),
        "endpoint": _endpoint(_attribute(error, "endpoint") or _attribute(request, "url")),
    }
    body = _attribute(error, "body")
    if isinstance(body, dict):
        body = dict.get(body, "error", body)
        if isinstance(body, dict):
            for name in ("code", "type"):
                value = dict.get(body, name)
                if isinstance(value, (str, int)):
                    values["error_" + name] = value
    return {key: value for key, value in values.items() if value is not None}


def _provider_message(error) -> str | None:
    """SDK exception strings often contain the entire response JSON, not just its error."""
    body = _attribute(error, "body")
    if body is None:
        return None
    if isinstance(body, dict):
        error_body = dict.get(body, "error", body)
        if isinstance(error_body, dict) and isinstance(dict.get(error_body, "message"), str):
            message = error_body["message"]
        else:
            message = "The provider rejected the request."
    else:
        message = "The provider returned an error response."
    status = _attribute(error, "status_code")
    return f"Provider HTTP {status}: {message}" if status is not None else message


def _redact(value, secrets):
    if isinstance(value, str):
        return safe_text(value, secrets=secrets)
    if isinstance(value, dict):
        return {key: _redact(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, secrets) for item in value]
    return value


def attach_error(out, error, model, *, phase="provider.stream", token="", response=None, message=None) -> None:
    """Attach the original failure before an adapter turns it into a stream event.

    The concise UI message may remain generic for network failures; the diagnostic
    retains the actual exception and its cause. Cancellation is an expected stop.
    """
    secrets = model_secrets(model, token)
    message = message or _provider_message(error)
    out.error_message = safe_text(message or out.error_message or error, secrets=secrets)
    if out.stop_reason == "aborted":
        out.error_kind = "aborted"
        return
    if out.stop_reason != "error":
        return
    context = {"provider": model.provider, "model": model.id, "api": model.api}
    http = _http_context(error, response)
    if http:
        context["http"] = http
    if error is not None or out.error_details is None:
        out.error_details = capture_error(
            error if error is not None else out.error_message,
            phase=phase, kind=out.error_kind or "fatal", context=context, secrets=secrets,
            message=message,
        )
    else:
        # A decoded SSE failure may have been diagnosed before its SDK transport
        # supplied the actual credential or response headers.
        details = out.error_details
        details.setdefault("context", {}).update({key: value for key, value in context.items() if key != "http"})
        if http:
            details["context"].setdefault("http", {}).update(http)
        out.error_details = _redact(details, secrets)
