"""Small HTTP search clients; no browser, crawler, or additional dependency."""

from __future__ import annotations

import json
import math
import os
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from ..agent.types import AgentTool, ToolContext, ToolResult
from ..ai.types import TextContent
from ..i18n import english
from ._http_status import http_failure_status

MAX_BYTES = 1_048_576
MAX_RESULTS = 10
DUCKDUCKGO_URL = "https://html.duckduckgo.com/html/"
DEEPSEEK_URL = "https://api.deepseek.com/v1/tools/search"


class SearchError(Exception):
    def __init__(self, message, *, cancelled=False):
        super().__init__(message)
        self.cancelled = cancelled


def _text(value: str, limit: int) -> str:
    return " ".join(value.split())[:limit]


def _url(value: str) -> str | None:
    if value.startswith("//"):
        value = "https:" + value
    try:
        parts = urlsplit(value)
        if parts.hostname in {"duckduckgo.com", "html.duckduckgo.com", "lite.duckduckgo.com"} or (
            not parts.netloc and parts.path == "/l/"
        ):
            value = parse_qs(parts.query).get("uddg", [""])[0]
            parts = urlsplit(value)
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
            return None
    except ValueError:
        return None
    return value if len(value) <= 8192 else None


class _Results(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results: list[dict] = []
        self.seen: set[str] = set()
        self.current: dict | None = None
        self.capture: str | None = None
        self.end_tag: str | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag == "a" and classes & {"result__a", "result-link"}:
            self.current = None
            self.capture = self.end_tag = None
            url = _url(attrs.get("href") or "")
            if url and url not in self.seen and len(self.results) < MAX_RESULTS:
                self.seen.add(url)
                self.current = {"title": "", "url": url, "snippet": ""}
                self.results.append(self.current)
                self.capture, self.end_tag = "title", tag
        elif classes & {"result__snippet", "result-snippet"} and self.current:
            self.capture, self.end_tag = "snippet", tag

    def handle_endtag(self, tag):
        if tag == self.end_tag:
            self.capture = self.end_tag = None

    def handle_data(self, data):
        if self.capture and self.current is not None:
            cap = 400 if self.capture == "title" else 1600
            self.current[self.capture] = (self.current[self.capture] + data)[:cap]


def _duckduckgo(body: str, limit: int) -> list[dict]:
    lower = body.lower()
    if any(marker in lower for marker in ("anomaly.js", "anomaly-modal", "challenge-form")):
        raise SearchError(english("tools.search.ddg_challenge"))
    parser = _Results()
    parser.feed(body)
    parser.close()
    results = [
        {"title": _text(row["title"], 300), "url": row["url"], "snippet": _text(row["snippet"], 1000)}
        for row in parser.results
        if row["title"].strip()
    ][:limit]
    if not results and not any(
        marker in lower for marker in ("no results found", "no-results", "no more results")
    ):
        raise SearchError(english("tools.search.ddg_invalid"))
    return results


def _deepseek(body: str, limit: int) -> list[dict]:
    try:
        data = json.loads(body)
        if not isinstance(data, dict) or "error" in data:
            raise ValueError("invalid search response")
        rows = data.get("results")
        if not isinstance(rows, list):
            raise ValueError("invalid results")
    except (ValueError, TypeError, AttributeError) as error:
        raise SearchError(english("tools.search.deepseek_invalid")) from error
    results, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = _url(row.get("url", "")) if isinstance(row.get("url"), str) else None
        title = row.get("title")
        if not url or url in seen or not isinstance(title, str) or not title.strip():
            continue
        seen.add(url)
        snippet = row.get("summary")
        if not isinstance(snippet, str) or not snippet.strip():
            snippet = row.get("snippet")
        results.append(
            {
                "title": _text(title, 300),
                "url": url,
                "snippet": _text(snippet, 1000) if isinstance(snippet, str) else "",
            }
        )
        if len(results) == limit:
            break
    return results


def _check_cancelled(ctx: ToolContext) -> None:
    if ctx.signal.is_set():
        raise SearchError(english("tools.search.cancelled"), cancelled=True)


def _wait(call, ctx: ToolContext, deadline: float):
    """Bound cancellation and deadline even while DNS or HTTP headers stall."""
    _check_cancelled(ctx)
    if time.monotonic() >= deadline:
        raise SearchError(english("tools.search.timeout"))
    stopped = threading.Event()
    results: queue.Queue = queue.Queue(maxsize=1)

    def run():
        try:
            results.put((True, call(replace(ctx, signal=stopped))))
        except Exception as error:
            results.put((False, error))

    threading.Thread(target=run, name="virgo-web-search", daemon=True).start()
    try:
        while True:
            _check_cancelled(ctx)
            if time.monotonic() >= deadline:
                raise SearchError(english("tools.search.timeout"))
            try:
                ok, value = results.get(timeout=0.05)
            except queue.Empty:
                continue
            _check_cancelled(ctx)
            if not ok:
                raise value
            return value
    finally:
        stopped.set()


def _fetch(
    url: str, params: dict, headers: dict, timeout: float, ctx: ToolContext, *, json_body: dict | None = None
) -> str:
    import httpx

    _check_cancelled(ctx)
    deadline = time.monotonic() + timeout
    try:
        client = httpx.Client(timeout=timeout, follow_redirects=False)
    except (httpx.InvalidURL, ImportError, OSError, ValueError) as error:
        raise SearchError(english("tools.search.client", reason=type(error).__name__)) from error
    with client:
        with client.stream(
            "POST" if json_body is not None else "GET", url, params=params, headers=headers, json=json_body
        ) as response:
            _check_cancelled(ctx)
            status = response.status_code
            if status == 202:
                raise SearchError(english("tools.search.challenge"))
            if status == 429:
                raise SearchError(english("tools.search.rate_limit") + " " + http_failure_status(status, response.headers))
            if status in (401, 403):
                raise SearchError(english("tools.search.denied"))
            if status == 402:
                raise SearchError(english("tools.search.balance"))
            if status != 200:
                raise SearchError(english("tools.search.http", status=status) + " " + http_failure_status(status, response.headers))
            content = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                _check_cancelled(ctx)
                if time.monotonic() > deadline:
                    raise SearchError(english("tools.search.timeout"))
                if len(content) + len(chunk) > MAX_BYTES:
                    raise SearchError(english("tools.search.large"))
                content.extend(chunk)
            _check_cancelled(ctx)
            return content.decode("utf-8", errors="replace")


def make_web_search(
    settings: dict | Callable[[], dict],
    *,
    resolve_backend: Callable[[ToolContext], str] | None = None,
    resolve_api_key: Callable[[ToolContext], str] | None = None,
    before_search: Callable[[ToolContext], None] | None = None,
) -> AgentTool:
    """Resolve search settings, backend and credentials for each call."""

    def execute(args: dict, ctx: ToolContext) -> ToolResult:
        import httpx

        try:
            _check_cancelled(ctx)
            query = args.get("query")
            limit = args.get("limit", 5)
            if not isinstance(query, str) or not query.strip() or len(query) > 2000:
                raise SearchError(english("tools.search.query"))
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RESULTS:
                raise SearchError(english("tools.search.limit"))
            config = settings() if callable(settings) else settings
            configured_timeout = config.get("timeout", 15)
            timeout = float(configured_timeout)
            if isinstance(configured_timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
                raise SearchError(english("tools.search.timeout_config"))
            backend = resolve_backend(ctx) if resolve_backend else config.get("backend", "duckduckgo")
            headers = {"User-Agent": "Virgo/0.3 (web search)", "Accept": "text/html"}
            json_body = None
            if backend == "duckduckgo":
                url, params, parse = DUCKDUCKGO_URL, {"q": query.strip()}, _duckduckgo
            elif backend == "deepseek":
                if len(query.strip()) > 128:
                    raise SearchError(english("tools.search.deepseek_query"))
                env_name = config.get("apiKeyEnv", "DEEPSEEK_API_KEY")
                key = (
                    resolve_api_key(ctx)
                    if resolve_api_key
                    else (os.environ.get(env_name, "") if isinstance(env_name, str) else "")
                )
                if not isinstance(key, str) or not key.strip():
                    raise SearchError(english("tools.search.key"))
                headers = {"Accept": "application/json", "Authorization": f"Bearer {key}"}
                url, params, parse = DEEPSEEK_URL, {}, _deepseek
                json_body = {"query": query.strip(), "count": limit, "need_content": False}
            else:
                raise SearchError(english("tools.search.backend"))
            if before_search is not None:
                before_search(ctx)
            deadline = time.monotonic() + timeout
            body = _wait(
                lambda call_ctx: _fetch(url, params, headers, timeout, call_ctx, json_body=json_body),
                ctx,
                deadline,
            )
            rows = parse(body, limit)
            result = {
                "query": query.strip(),
                "backend": backend,
                "retrieved_at": datetime.now(UTC).isoformat(),
                "results": rows,
            }
            # Escape lone surrogates from search JSON so the receipt can be sent as UTF-8.
            payload = json.dumps(result, ensure_ascii=False).encode("utf-8", "backslashreplace").decode("utf-8")
            return ToolResult([TextContent(payload)], details={"count": len(rows), "backend": backend})
        except httpx.TimeoutException as error:
            # Exception text may contain the request URL or credentials. The
            # transport class still distinguishes read, connect and pool timeouts.
            return ToolResult.error(f"{english('tools.search.timeout')} ({type(error).__name__})")
        except httpx.HTTPError as error:
            return ToolResult.error(f"{english('tools.search.network')} ({type(error).__name__})")
        except (SearchError, ValueError, TypeError) as error:
            return ToolResult.error(
                str(error), details={"cancelled": True} if getattr(error, "cancelled", False) else None
            )

    return AgentTool.builtin(
        "web_search", execute,
        {
            "query": {"type": "string", "minLength": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS},
        },
        required=["query"],
        additional_properties=False,
        side_effect="read",
        execution_scope="web",
    )
