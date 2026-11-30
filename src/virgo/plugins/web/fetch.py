"""Fetch configuration and client execution; native routing is shared with search."""

from __future__ import annotations

from ...agent.types import ToolCallEvent
from ...i18n import english
from ...tools.web_fetch import FetchError, make_web_fetch
from .access import WebAccess
from .commands import register


class Fetch(WebAccess):
    operation = "fetch"
    default_backend = "http"

    def __init__(self, api):
        self.api = api
        self.validate_settings()
        tokens = self.config.get("maxContentTokens", 8000)
        if type(tokens) is not int or not 1 <= tokens <= 100000:
            raise ValueError(self.api.t("features.fetch.max_tokens"))
        self.tool = make_web_fetch(
            lambda: self.config,
            resolve_backend=self.execution_backend,
            resolve_api_key=lambda ctx: self.deepseek_key(self._model_for(ctx)),
            before_fetch=self.consume,
            review_redirect=self._redirect,
            execution_context=api.services["execution"].for_context,
        )

    def _prepare_client(self, context, model, backend=None):
        backend = backend or self.backend_for(model)
        if backend not in {"http", "deepseek"}:
            raise ValueError(english("features.fetch.backend"))
        if not self.client_available(backend, model):
            raise ValueError(english("features.fetch.key"))

    def _redirect(self, url, ctx):
        ev = ToolCallEvent(
            ctx.call_id + "-redirect",
            "web_fetch",
            {"url": url},
            self.tool,
            ctx.agent,
            ctx.cwd,
            ctx.signal,
            ctx.origin,
        )
        blocked = self.api.authorize_tool(ev)
        if blocked:
            raise FetchError(blocked.reason)
        return ev.args["url"]


def setup(api):
    register(Fetch(api), "choose page reader (/fetch [auto|http|deepseek|off])")
