"""Bounded public-page reading via the official Fetch API, a proxy or DNS-pinned HTTP."""

from __future__ import annotations

import ipaddress
import json
import math
import queue
import re
import socket
import ssl
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

from ..agent.types import AgentTool, ToolResult
from ..ai.types import TextContent
from ..i18n import english
from ._http_status import http_failure_status
from ._web_page import _Page

DEEPSEEK_URL = "https://api.deepseek.com/v1/tools/fetch"
_DEEPSEEK_NO_FALLBACK_STATUSES = frozenset({401, 402, 403})
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_TEXT_TYPES = frozenset({"text/plain", "text/markdown", "application/json", "application/xml", "text/xml"})
_SURROGATES = re.compile(r"[\ud800-\udfff]")
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_FAKE_IP_NETWORK = ipaddress.IPv4Network("198.18.0.0/15")


class FetchError(ValueError):
    def __init__(self, message, *, cancelled=False, allow_fallback=True):
        super().__init__(message)
        self.cancelled = cancelled
        self.allow_fallback = allow_fallback and not cancelled


def _failure_message(error):
    import httpx

    # Transport exceptions can include URLs, credentials, or local paths.
    if isinstance(error, httpx.TimeoutException):
        return f"{english('tools.fetch.timeout')} ({type(error).__name__})"
    if isinstance(error, (httpx.HTTPError, OSError)):
        return f"{english('tools.fetch.network')} ({type(error).__name__})"
    return str(error)


def _check(ctx, deadline):
    if ctx.signal.is_set():
        raise FetchError(english("tools.fetch.cancelled"), cancelled=True)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchError(english("tools.fetch.timeout"))
    return remaining


def _wait(call, ctx, deadline):
    """Return on cancellation or expiry even while DNS or headers stall."""
    _check(ctx, deadline)
    stopped = threading.Event()
    results = queue.Queue(maxsize=1)

    def run():
        try:
            results.put(call(replace(ctx, signal=stopped)))
        except Exception as error:
            results.put(error)

    threading.Thread(target=run, name="virgo-web-fetch", daemon=True).start()
    try:
        while True:
            remaining = _check(ctx, deadline)
            try:
                value = results.get(timeout=min(0.05, remaining))
            except queue.Empty:
                continue
            _check(ctx, deadline)
            if isinstance(value, Exception):
                raise value
            return value
    finally:
        stopped.set()


def _public(address, *, error_key="tools.fetch.public_only", allow_fake_ip=False):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or (
            ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if ip in _NAT64_WELL_KNOWN else None
        )
        if embedded is not None:
            _public(embedded, error_key=error_key, allow_fake_ip=allow_fake_ip)
            return
    if allow_fake_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NETWORK:
        return
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise FetchError(english(error_key))


def _is_tls_cert_error(error: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = error
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def validate_url(url):
    import httpx

    if not isinstance(url, str) or not url or len(url) > 8192:
        raise FetchError(english("tools.fetch.url_size"))
    if any(c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159 for c in url):
        raise FetchError("URL contains whitespace or control characters.")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if parts.scheme not in {"http", "https"} or not host or "@" in parts.netloc or "%" in host or "\\" in url:
            raise ValueError()
        _ = parts.port  # Reject invalid or out-of-range ports before dispatch.
        parsed = httpx.URL(url).copy_with(fragment=None)
        normalized = str(parsed)
    except (ValueError, httpx.InvalidURL) as error:
        raise FetchError(english("tools.fetch.url_format")) from error
    if len(normalized) > 8192:
        raise FetchError(english("tools.fetch.url_size"))
    hostname = parsed.raw_host.decode("ascii").rstrip(".")
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
        raise FetchError(english("tools.fetch.public_only"))
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        # Proxies and OS resolvers can also interpret short or integer IPv4 literals.
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(hostname))
        except OSError:
            return normalized
    _public(address)
    return normalized


def _addresses(host, port, ctx, deadline):
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise FetchError(english("tools.fetch.dns")) from error
    _check(ctx, deadline)
    return list(dict.fromkeys(row[4][0] for row in records))


def _body(response, maximum, ctx, deadline):
    raw_len = response.headers.get("Content-Length", "").strip()
    if raw_len.isdigit() and int(raw_len) > maximum:
        raise FetchError(english("tools.fetch.large"))
    if response.headers.get("Content-Encoding", "identity").strip().lower() not in {"identity", "", "gzip", "deflate"}:
        raise FetchError(english("tools.fetch.encoding"))
    data = bytearray()
    for chunk in response.iter_bytes():
        _check(ctx, deadline)
        if response.num_bytes_downloaded > maximum:
            raise FetchError(english("tools.fetch.large"))
        if len(data) + len(chunk) > maximum:
            raise FetchError(english("tools.fetch.large_decoded"))
        data.extend(chunk)
    _check(ctx, deadline)
    return data


@contextmanager
def _http_stream(client, parsed, ctx, deadline, dns_error_key):
    import httpx

    headers = {"Accept-Encoding": "gzip, deflate", "User-Agent": "Virgo/0.3 (web fetch)"}
    transport = client._transport_for_url(parsed)
    if transport is not client._transport:
        with client.stream("GET", parsed, headers=headers, timeout=_check(ctx, deadline)) as response:
            yield response
        return

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = _addresses(parsed.host, port, ctx, deadline)
    if not addresses:
        raise FetchError(english("tools.fetch.no_address"))
    try:
        ipaddress.ip_address(parsed.host)
    except ValueError:
        is_hostname = True
    else:
        is_hostname = False
    for address in addresses:
        _public(address, error_key=dns_error_key, allow_fake_ip=is_hostname)

    for idx, address in enumerate(addresses):
        remaining = _check(ctx, deadline)
        left = len(addresses) - idx
        timeout = httpx.Timeout(remaining, connect=min(remaining / left, 5.0)) if left > 1 else remaining
        request = client.build_request("GET", parsed, headers=headers, timeout=timeout, extensions={"sni_hostname": parsed.host})
        # Keep the origin's Host, TLS identity and cookies. Sending the pinned URL
        # through Client.stream would select a proxy again and could undo NO_PROXY.
        pinned = httpx.Request("GET", parsed.copy_with(host=address), headers=request.headers, extensions=request.extensions)
        try:
            response = transport.handle_request(pinned)
        except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as error:
            if left == 1 or _is_tls_cert_error(error):
                raise
            continue
        with closing(response):
            response.request = request
            client.cookies.extract_cookies(response)
            yield response
        return


def _http(url, maximum, ctx, deadline, review, *, fallback=False):
    import httpx

    try:
        client = httpx.Client(follow_redirects=False)
    except (httpx.InvalidURL, ImportError, OSError, ValueError) as error:
        raise FetchError(english("tools.fetch.http_client", reason=type(error).__name__)) from error
    dns_error_key = "tools.fetch.dns_nonpublic_fallback" if fallback else "tools.fetch.dns_nonpublic"
    with client:
        for redirect in range(6):
            _check(ctx, deadline)
            if redirect and review:
                url = validate_url(review(url, ctx))
            parsed = httpx.URL(url)
            with _http_stream(client, parsed, ctx, deadline, dns_error_key) as response:
                _check(ctx, deadline)
                status = response.status_code
                if status in {301, 302, 303, 307, 308}:
                    if not (location := response.headers.get("location")):
                        raise FetchError(english("tools.fetch.no_location"))
                    url = validate_url(urljoin(url, location))
                    continue
                if status != 200:
                    reason = english("tools.fetch.rate_limited") if status == 429 else english("tools.fetch.http", status=status)
                    final = urlsplit(url)._replace(query="", fragment="").geturl()
                    raise FetchError(f"{reason} final_url={final} {http_failure_status(status, response.headers)}")
                media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                structured = media.startswith(("application/", "text/")) and media.endswith(("+json", "+xml"))
                if media not in _HTML_TYPES and media not in _TEXT_TYPES and not structured:
                    raise FetchError(english("tools.fetch.content_type", type=media or english("tools.fetch.unknown")))
                body = _body(response, maximum, ctx, deadline).decode(response.encoding or "utf-8", errors="replace")
            if media in _HTML_TYPES:
                title, body = _Page(url).extract(body)
                return title, body, "markdown", url
            return "", body, "markdown" if media == "text/markdown" else "text", url
    raise FetchError(english("tools.fetch.redirects"))


def _deepseek(url, key, maximum, ctx, deadline):
    import httpx

    if not key:
        raise FetchError(english("tools.fetch.key"), allow_fallback=False)
    try:
        client = httpx.Client(follow_redirects=False)
    except (httpx.InvalidURL, ImportError, OSError, ValueError) as error:
        raise FetchError(english("tools.fetch.deepseek_client", reason=type(error).__name__)) from error
    headers = {"Authorization": f"Bearer {key}", "Accept-Encoding": "gzip"}
    with client, client.stream("POST", DEEPSEEK_URL, headers=headers, json={"url": url}, timeout=_check(ctx, deadline)) as response:
        status = response.status_code
        if status != 200:
            reason = english("tools.fetch.deepseek_http", status=status)
            raise FetchError(f"{reason} {http_failure_status(status, response.headers)}",
                             allow_fallback=status not in _DEEPSEEK_NO_FALLBACK_STATUSES)
        raw = _body(response, maximum, ctx, deadline)
        try:
            data = json.loads(raw)
        except ValueError as error:
            raise FetchError(english("tools.fetch.deepseek_invalid")) from error
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and not _SURROGATES.search(data[k])
                                             for k in ("title", "content")):
        raise FetchError(english("tools.fetch.deepseek_invalid"))
    if not data["content"].strip():
        raise FetchError(english("tools.fetch.empty"))
    return " ".join(data["title"].split())[:1000], data["content"], "markdown", None


def make_web_fetch(settings, *, resolve_backend, resolve_api_key, before_fetch=None, review_redirect=None):
    def execute(args, ctx):
        import httpx

        started = time.monotonic()
        backend = None
        deepseek_error = None
        try:
            config = settings() if callable(settings) else settings
            configured_timeout = config.get("timeout", 20)
            timeout = float(configured_timeout)
            if isinstance(configured_timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
                raise FetchError(english("tools.fetch.timeout_config"))
            maximum = config.get("maxBytes", 2097152)
            if type(maximum) is not int or not 1 <= maximum <= 16 * 1024 * 1024:
                raise FetchError(english("tools.fetch.size_config"))
            deadline = started + timeout
            _check(ctx, deadline)
            url = validate_url(args.get("url"))
            if before_fetch:
                before_fetch(ctx)
            backend = resolve_backend(ctx)
            if backend == "deepseek":
                auto_fallback = config.get("mode", "auto") == "auto"
                fallback_reserve = min(timeout * 0.4, 8.0) if auto_fallback else 0.0
                deepseek_deadline = started + (timeout - fallback_reserve)
                try:
                    page = _wait(lambda c: _deepseek(url, resolve_api_key(ctx), maximum, c, deepseek_deadline),
                                 ctx, deepseek_deadline)
                except (httpx.HTTPError, OSError, ValueError, TypeError) as error:
                    if ctx.signal.is_set() or getattr(error, "cancelled", False):
                        raise
                    if not auto_fallback or not getattr(error, "allow_fallback", True):
                        raise
                    deepseek_error = _failure_message(error)
                    _check(ctx, deadline)
                    backend = "http"
            elif backend != "http":
                raise FetchError(english("tools.fetch.backend"))
            if backend == "http":
                page = _wait(lambda c: _http(url, maximum, c, deadline, review_redirect, fallback=deepseek_error is not None),
                             ctx, deadline)
            title, content, fmt, final = page
            _check(ctx, deadline)
            if not content.strip():
                raise FetchError(english("tools.fetch.empty"))
            duration = time.monotonic() - started
            details = {"backend": backend, "characters": len(content), "duration": duration}
            metadata = {"url": url, "final_url": final, "title": title, "format": fmt, "backend": backend,
                        "retrieved_at": datetime.now(UTC).isoformat(), "characters": len(content),
                        "total_bytes": len(content.encode("utf-8"))}
            if duration >= 10:
                metadata["duration_seconds"] = round(duration, 3)
            return ToolResult([TextContent(json.dumps(metadata, ensure_ascii=False)), TextContent(content)], details)
        except (httpx.HTTPError, OSError, ValueError, TypeError) as error:
            receipt = {"error": _failure_message(error)}
            details = {"result_format": "json"}
            if ctx.signal.is_set() or getattr(error, "cancelled", False):
                receipt["error"] = english("tools.fetch.cancelled")
                details["cancelled"] = True
            else:
                if backend is not None:
                    receipt["backend"] = backend
                if deepseek_error is not None:
                    receipt["deepseek_error"] = deepseek_error
            return ToolResult.error(json.dumps(receipt, ensure_ascii=False), details)

    return AgentTool.builtin("web_fetch", execute, {"url": {"type": "string", "minLength": 1, "maxLength": 8192}},
                             required=["url"], additional_properties=False, side_effect="read", execution_scope="web")
