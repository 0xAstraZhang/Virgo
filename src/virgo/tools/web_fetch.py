"""Bounded public-page reading: official Fetch API or DNS-pinned HTTP."""

from __future__ import annotations

import errno
import ipaddress
import json
import math
import queue
import re
import socket
import threading
import time
import zlib
from dataclasses import replace
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from ..agent.types import AgentTool, ToolResult
from ..i18n import english
from ._http_status import http_failure_status
from .output import MAX_LINES, exceeds_budget, save_output, truncate_head

DEEPSEEK_URL = "https://api.deepseek.com/v1/tools/fetch"
_DEEPSEEK_NO_FALLBACK_STATUSES = frozenset({401, 402, 403})
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_TEXT_TYPES = frozenset({"text/plain", "text/markdown", "application/json", "application/xml", "text/xml"})
_PREVIEW_BYTES = 32 * 1024
_TITLE_CHARS = 1000
_JSON_LINE_SEPARATORS = re.compile(r"[\x85\u2028\u2029]")
_SURROGATES = re.compile(r"[\ud800-\udfff]")


def _is_supported_media(media: str) -> bool:
    return (
        media in _HTML_TYPES
        or media in _TEXT_TYPES
        or (media.startswith(("application/", "text/")) and media.endswith(("+json", "+xml")))
    )


class FetchError(ValueError):
    def __init__(self, message, *, cancelled=False, allow_fallback=True):
        super().__init__(message)
        self.cancelled = cancelled
        self.allow_fallback = allow_fallback


def _failure_message(error):
    import httpx

    # Transport exceptions can include URLs, credentials, or local paths.
    if isinstance(error, httpx.TimeoutException):
        return f"{english('tools.fetch.timeout')} ({type(error).__name__})"
    if isinstance(error, (httpx.HTTPError, OSError)):
        return f"{english('tools.fetch.network')} ({type(error).__name__})"
    return str(error)


def _check(ctx, deadline):
    """Return the remaining seconds or raise on cancellation or expiry."""
    if ctx.signal.is_set():
        raise FetchError(english("tools.fetch.cancelled"), cancelled=True)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchError(english("tools.fetch.timeout"))
    return remaining


def _wait(call, ctx, deadline):
    """Cancellation/deadline bounds the caller even while DNS or HTTP headers stall.

    Dispatched read requests may still finish remotely. The worker owns its finite
    transport timeout and never publishes a result or follows redirects after stop.
    """
    _check(ctx, deadline)
    stopped = threading.Event()
    results = queue.Queue(maxsize=1)

    def run():
        try:
            results.put((True, call(replace(ctx, signal=stopped))))
        except Exception as error:
            results.put((False, error))

    threading.Thread(target=run, name="virgo-web-fetch", daemon=True).start()
    try:
        while True:
            remaining = _check(ctx, deadline)
            try:
                ok, value = results.get(timeout=min(0.05, remaining))
            except queue.Empty:
                continue
            _check(ctx, deadline)
            if not ok:
                raise value
            return value
    finally:
        stopped.set()


def _public(address, *, error_key="tools.fetch.public_only"):
    ip = ipaddress.ip_address(address)
    if (
        not ip.is_global
        or ip.is_multicast
        or getattr(ip, "ipv4_mapped", None)
        and not ip.ipv4_mapped.is_global
    ):
        raise FetchError(english(error_key))


def validate_url(url):
    import httpx

    if not isinstance(url, str) or not url or len(url) > 8192:
        raise FetchError(english("tools.fetch.url_size"))
    if any(c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159 for c in url):
        raise FetchError("URL contains whitespace or control characters.")
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
        ):
            raise ValueError()
        _ = parts.port
        host = parts.hostname
        if "%" in host or "\\" in url:
            raise ValueError()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            hostname = host.lower().rstrip(".")
            if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
                raise FetchError(english("tools.fetch.public_only")) from None
        else:
            _public(host)
    except FetchError:
        raise
    except ValueError as error:
        raise FetchError(english("tools.fetch.url_format")) from error
    return str(httpx.URL(url).copy_with(fragment=None))


def _addresses(host, port, ctx, deadline):
    # The caller already runs _http in a cancellable worker. Check again after
    # the OS resolver returns so a cancelled request cannot proceed to connect.
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise FetchError(english("tools.fetch.dns")) from error
    _check(ctx, deadline)
    return list(dict.fromkeys(row[4][0] for row in records))


def _bounded_chunks(response, maximum, ctx, deadline):
    raw_size = 0
    for chunk in response.iter_raw():
        _check(ctx, deadline)
        raw_size += len(chunk)
        if raw_size > maximum:
            raise FetchError(english("tools.fetch.large"))
        yield chunk
    _check(ctx, deadline)


def _inflate_into(decoder, chunk, data, maximum):
    data.extend(decoder.decompress(chunk, maximum - len(data) + 1))
    if len(data) > maximum:
        raise FetchError(english("tools.fetch.large_decoded"))


def _deflate_body(chunks, maximum):
    # A raw stream can start with a valid zlib header. Keep each interpretation
    # only while it fits the limit and the bytes still form a single stream.
    candidates = [(zlib.decompressobj(bits), bytearray()) for bits in (zlib.MAX_WBITS, -zlib.MAX_WBITS)]
    oversized = False
    for chunk in chunks:
        for candidate in candidates.copy():
            decoder, data = candidate
            try:
                _inflate_into(decoder, chunk, data, maximum)
                if decoder.unused_data:
                    raise FetchError(english("tools.fetch.incomplete"))
            except (zlib.error, FetchError):
                oversized = oversized or len(data) > maximum
                candidates.remove(candidate)
                if not candidates:
                    if oversized:
                        raise FetchError(english("tools.fetch.large_decoded")) from None
                    raise
    for decoder, data in candidates:
        if decoder.eof:
            return bytes(data)
    raise FetchError(english("tools.fetch.large_decoded" if oversized else "tools.fetch.incomplete"))


def _body(response, maximum, ctx, deadline):
    encoding = response.headers.get("content-encoding", "identity").lower().strip()
    chunks = _bounded_chunks(response, maximum, ctx, deadline)
    if encoding == "deflate":
        return _deflate_body(chunks, maximum)
    data = bytearray()
    if encoding == "gzip":
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        for chunk in chunks:
            while chunk:
                if decoder.eof:
                    _check(ctx, deadline)
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                _inflate_into(decoder, chunk, data, maximum)
                chunk = decoder.unused_data
        if not decoder.eof:
            raise FetchError(english("tools.fetch.incomplete"))
    elif encoding in {"identity", ""}:
        for chunk in chunks:
            data.extend(chunk)
    else:
        raise FetchError(english("tools.fetch.encoding"))
    return bytes(data)


class _Page(HTMLParser):
    """Conservative text extraction; no script execution or external resource loading."""

    ignored = {"script", "style", "nav", "header", "footer", "noscript", "svg", "template"}
    layout_ignored = {"nav", "header", "footer"}
    blocks = {"p", "div", "section", "article", "main", "ul", "ol", "li", "blockquote", "table", "tr"}

    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.url, self.parts, self.title = url, [], []
        self.skip: list[str] = []
        self.content_depth = 0
        self.in_title = False
        self.in_pre = False
        self.in_code = False
        self.in_row_cell = False
        self.links: list[tuple[str, int]] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"main", "article"}:
            # Recover readable content after an unclosed layout element.
            if self.skip and all(t in self.layout_ignored for t in self.skip):
                self.skip.clear()
            if not self.skip:
                self.content_depth += 1
        if tag in self.ignored and not (tag == "header" and self.content_depth):
            self.skip.append(tag)
        if self.skip:
            return
        if tag == "title":
            self.in_title = True
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "tr":
            self.in_row_cell = False
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            if self.in_row_cell:
                self.parts.append(" | ")
            self.in_row_cell = True
        elif tag in self.blocks or tag == "br":
            self.parts.append("\n" + ("- " if tag == "li" else ""))
        elif tag == "pre":
            self.in_pre = True
            self.parts.append("\n```\n")
        elif tag == "code" and not self.in_pre:
            self.in_code = True
            self.parts.append("`")
        elif tag == "a":
            try:
                target = urljoin(self.url, attrs["href"]) if "href" in attrs else ""
                valid = urlsplit(target).scheme in {"http", "https"}
            except ValueError:
                target, valid = "", False
            self.links.append((target if valid else "", len(self.parts)))
            if valid:
                self.parts.append("[")

    def handle_endtag(self, tag):
        if self.skip:
            if tag in self.ignored:
                for i in range(len(self.skip) - 1, -1, -1):
                    if self.skip[i] == tag:
                        del self.skip[i:]
                        break
            return
        if tag in {"main", "article"}:
            self.content_depth = max(0, self.content_depth - 1)
        if tag == "title":
            self.in_title = False
        elif tag == "tr":
            self.in_row_cell = False
            self.parts.append("\n")
        elif tag in self.blocks or tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n\n")
        elif tag == "pre":
            self.in_pre = False
            self.parts.append("\n```\n")
        elif tag == "code" and self.in_code:
            self.in_code = False
            self.parts.append("`")
        elif tag == "a" and self.links:
            target, start_idx = self.links.pop()
            if target:
                label = "".join(self.parts[start_idx + 1 :]).strip()
                if not label:
                    # Drop empty links like [](https://...) instead of emitting noise.
                    del self.parts[start_idx:]
                else:
                    self.parts.append("](" + target.replace("(", "%28").replace(")", "%29") + ")")

    def handle_data(self, data):
        if not self.skip:
            (self.title if self.in_title else self.parts).append(data)


def _http(url, maximum, ctx, deadline, review):
    import httpx

    with httpx.Client(follow_redirects=False, trust_env=False) as client:
        for redirect in range(6):
            _check(ctx, deadline)
            url = validate_url(url)
            if redirect and review:
                url = validate_url(review(url, ctx))
            parsed = httpx.URL(url)
            addresses = _addresses(
                parsed.host, parsed.port or (443 if parsed.scheme == "https" else 80), ctx, deadline
            )
            if not addresses:
                raise FetchError(english("tools.fetch.no_address"))
            for address in addresses:
                _public(address, error_key="tools.fetch.dns_nonpublic")
            headers = {
                "Host": parsed.netloc.decode(),
                "User-Agent": "Virgo/0.3 (web fetch)",
                "Accept-Encoding": "gzip, deflate",
            }
            next_url = None
            for idx, address in enumerate(addresses):
                # Connect to exactly the validated address. HTTP Host and TLS SNI/certificate
                # verification retain the original hostname; no second DNS resolution or proxy.
                pinned = parsed.copy_with(host=address)
                try:
                    with client.stream(
                        "GET",
                        pinned,
                        headers=headers,
                        timeout=_check(ctx, deadline),
                        extensions={"sni_hostname": parsed.host},
                    ) as response:
                        _check(ctx, deadline)
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location:
                                raise FetchError(english("tools.fetch.no_location"))
                            next_url = urljoin(url, location)
                            break
                        if response.status_code != 200:
                            status = response.status_code
                            reason = english("tools.fetch.rate_limited") if status == 429 else english("tools.fetch.http", status=status)
                            # Redirect query strings can contain signed tokens.
                            final = urlsplit(url)._replace(query="", fragment="").geturl()
                            raise FetchError(f"{reason} final_url={final} {http_failure_status(status, response.headers)}")
                        media = response.headers.get("content-type", "").split(";")[0].strip().lower()
                        if not _is_supported_media(media):
                            raise FetchError(
                                english("tools.fetch.content_type", type=media or english("tools.fetch.unknown"))
                            )
                        body = _body(response, maximum, ctx, deadline).decode(
                            response.encoding or "utf-8", errors="replace"
                        )
                except (httpx.ConnectError, httpx.ConnectTimeout, OSError):
                    if idx + 1 < len(addresses):
                        continue
                    raise
                if media in _HTML_TYPES:
                    page = _Page(url)
                    page.feed(body)
                    page.close()
                    title = " ".join("".join(page.title).split())[:_TITLE_CHARS]
                    body = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", "".join(page.parts)).strip()
                    return title, body, "markdown", url
                return "", body, "markdown" if media == "text/markdown" else "text", url
            if next_url is not None:
                url = next_url
                continue
    raise FetchError(english("tools.fetch.redirects"))


def _escape_json_lines(text):
    # JSON already escapes ASCII line breaks. Escape the remaining splitlines()
    # separators so decoded page text does not use up lines in the wire receipt.
    return _JSON_LINE_SEPARATORS.sub(lambda m: f"\\u{ord(m[0]):04x}", text)


def _fetch_receipt(metadata, body, save_body):
    # The JSON envelope gets the line budget. Preview the body by bytes.
    shown, cut = truncate_head(body, max_bytes=_PREVIEW_BYTES, max_lines=_PREVIEW_BYTES)
    result = {**metadata, "truncated": cut, "characters": len(body), "total_bytes": len(body.encode("utf-8"))}
    details = {"backend": result["backend"], "characters": len(body), "truncated": cut, "result_format": "json"}
    escape_lines = False

    def error_receipt(message, **fields):
        error = {"error": message, **fields}
        if "duration_seconds" in metadata:
            error["duration_seconds"] = metadata["duration_seconds"]
        return ToolResult.error(json.dumps(error, ensure_ascii=False), details=details)

    def render(preview):
        payload = {**result, "content": preview}
        if "output_id" in result:
            payload["next_offset"] = len(preview.encode("utf-8"))
        text = json.dumps(payload, ensure_ascii=False)
        return _escape_json_lines(text) if escape_lines else text

    def fitting_preview():
        nonlocal escape_lines
        text = render(shown)
        if not exceeds_budget(text):
            return text
        if not escape_lines and len(text.splitlines()) > MAX_LINES:
            escape_lines = True
            text = _escape_json_lines(text)
            if not exceeds_budget(text):
                return text
        return None

    def fit_title():
        nonlocal escape_lines
        if not exceeds_budget(render("")):
            return
        if escape_lines:
            # Shorten the body in the original representation if only escaping
            # it would force the title out of the metadata budget.
            escape_lines = False
            if not exceeds_budget(render("")):
                return
            escape_lines = True
        if result["title"]:
            result["title_truncated"] = True
            result["title"] = result["title"][:_TITLE_CHARS]
            if exceeds_budget(render("")):
                result["title"] = ""

    if not cut:
        if receipt := fitting_preview():
            return ToolResult.text(receipt, details=details)
        fit_title()
        if result.get("title_truncated") and (receipt := fitting_preview()):
            return ToolResult.text(receipt, details=details)

    details["truncated"] = True
    try:
        output_id = save_body()
    except (OSError, ValueError, RuntimeError) as error:
        reason = errno.errorcode.get(getattr(error, "errno", None), type(error).__name__)
        return error_receipt(english("tools.fetch.store_failed", reason=reason))
    result.update(output_id=output_id, truncated=True)
    details["output_id"] = output_id
    # This branch has already committed the full body for paging. The preview
    # must leave at least one source character to read after it.
    if not cut:
        shown = shown[:-1]
    if receipt := fitting_preview():
        return ToolResult.text(receipt, details=details)

    fit_title()
    receipt = render("")
    if exceeds_budget(receipt):
        return error_receipt(english("tools.fetch.receipt_url_size"), output_id=output_id, next_offset=0)

    # JSON width, line count and the UTF-8 cursor grow monotonically with the
    # prefix length. Search only the original bounded preview, on character boundaries.
    lo, hi = 0, len(shown)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = render(shown[:mid])
        if exceeds_budget(candidate):
            hi = mid - 1
        else:
            lo, receipt = mid, candidate
    return ToolResult.text(receipt, details=details)


def make_web_fetch(settings, *, resolve_backend, resolve_api_key, before_fetch=None, review_redirect=None,
                   execution_context=None):
    def execute(args, ctx):
        import httpx

        started = time.monotonic()
        deepseek_error = None
        try:
            config = settings() if callable(settings) else settings
            timeout, maximum = float(config.get("timeout", 20)), config.get("maxBytes", 2097152)
            if not math.isfinite(timeout) or timeout <= 0 or timeout > 60:
                raise FetchError(english("tools.fetch.timeout_config"))
            if type(maximum) is not int or not 1 <= maximum <= 16 * 1024 * 1024:
                raise FetchError(english("tools.fetch.size_config"))
            deadline = started + timeout
            _check(ctx, deadline)
            url = validate_url(args.get("url"))
            if before_fetch:
                before_fetch(ctx)
            backend = resolve_backend(ctx)

            def retrieve_deepseek(call_ctx):
                key = resolve_api_key(ctx)
                if not key:
                    raise FetchError(english("tools.fetch.key"), allow_fallback=False)
                try:
                    client = httpx.Client(follow_redirects=False)
                except (httpx.InvalidURL, ImportError, OSError, ValueError) as error:
                    raise FetchError(english("tools.fetch.deepseek_client", reason=type(error).__name__)) from error
                with client:
                    with client.stream(
                        "POST",
                        DEEPSEEK_URL,
                        timeout=_check(call_ctx, deadline),
                        headers={"Authorization": f"Bearer {key}", "Accept-Encoding": "gzip"},
                        json={"url": url},
                    ) as response:
                        if response.status_code != 200:
                            raise FetchError(
                                english("tools.fetch.deepseek_http", status=response.status_code) + " " + http_failure_status(response.status_code, response.headers),
                                allow_fallback=response.status_code not in _DEEPSEEK_NO_FALLBACK_STATUSES,
                            )
                        raw = _body(response, maximum, call_ctx, deadline)
                        try:
                            data = json.loads(raw)
                        except ValueError as error:
                            raise FetchError(english("tools.fetch.deepseek_invalid")) from error
                if (
                    not isinstance(data, dict)
                    or not isinstance(data.get("title"), str)
                    or not isinstance(data.get("content"), str)
                    or _SURROGATES.search(data["title"])
                    or _SURROGATES.search(data["content"])
                ):
                    raise FetchError(english("tools.fetch.deepseek_invalid"))
                if not data["content"].strip():
                    raise FetchError(english("tools.fetch.empty"))
                return data["title"], data["content"], "markdown", None

            def retrieve_http(call_ctx):
                title, content, fmt, final = _http(url, maximum, call_ctx, deadline, review_redirect)
                if not content.strip():
                    raise FetchError(english("tools.fetch.empty"))
                return title, content, fmt, final

            if backend == "deepseek":
                can_fallback_http = config.get("mode", "auto") == "auto"
                try:
                    title, content, fmt, final = _wait(retrieve_deepseek, ctx, deadline)
                except (httpx.HTTPError, OSError, ValueError, TypeError, zlib.error) as error:
                    _check(ctx, deadline)
                    if (
                        not can_fallback_http
                        or getattr(error, "cancelled", False)
                        or getattr(error, "allow_fallback", True) is False
                    ):
                        raise
                    deepseek_error = _failure_message(error)
                    backend = "http"
            elif backend != "http":
                raise FetchError(english("tools.fetch.backend"))
            if backend == "http":
                title, content, fmt, final = _wait(retrieve_http, ctx, deadline)
            _check(ctx, deadline)

            metadata = {
                "url": url,
                "final_url": final,
                "title": title,
                "format": fmt,
                "backend": backend,
                "retrieved_at": datetime.now(UTC).isoformat(),
            }
            duration = time.monotonic() - started
            if duration >= 10:
                metadata["duration_seconds"] = round(duration, 3)

            def save_body():
                access = execution_context(ctx) if execution_context else None
                return str(save_output(content, ctx.cwd, "web-fetch", execution_context=access))

            result = _fetch_receipt(metadata, content, save_body)
            result.details["duration"] = time.monotonic() - started
            return result
        except (httpx.HTTPError, OSError, ValueError, TypeError, zlib.error) as error:
            receipt = {"error": _failure_message(error)}
            details = {"result_format": "json"}
            if getattr(error, "cancelled", False):
                details["cancelled"] = True
            elif deepseek_error:
                receipt["deepseek_error"] = deepseek_error
            return ToolResult.error(json.dumps(receipt, ensure_ascii=False), details)

    return AgentTool.builtin(
        "web_fetch", execute,
        {
            "url": {"type": "string", "minLength": 1, "maxLength": 8192},
        },
        required=["url"],
        additional_properties=False,
        side_effect="read",
        execution_scope="web",
    )
