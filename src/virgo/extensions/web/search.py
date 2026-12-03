"""Hosted search when supported, one portable HTTP search tool otherwise."""

from __future__ import annotations

from ...i18n import english
from ...tools.web import make_web_search
from .access import WebAccess
from .commands import register


class Search(WebAccess):
    operation = "search"
    default_backend = "duckduckgo"

    def __init__(self, api):
        self.api = api
        self._legacy_backend = self.config.get("backend") == "brave"
        if self._legacy_backend:
            # A removed provider's key must never become a DeepSeek credential.
            self.api.settings.set("search.backend", "duckduckgo")
            self.api.settings.set("search.apiKeyEnv", None)
            self.api.ui.print(self.api.t("features.search.legacy"), "warn")
        self.validate_settings()
        self.tool = make_web_search(
            lambda: self.config,
            resolve_backend=self.execution_backend,
            resolve_api_key=lambda ctx: self.deepseek_key(self._model_for(ctx)),
            before_search=self.consume,
            execution_context=api.services["execution"].for_context,
        )

    def set_selection(self, choice: str) -> None:
        migration = {"apiKeyEnv": None} if self._legacy_backend else {}
        self._save_selection(choice, **migration)
        self._legacy_backend = False

    def _prepare_client(self, context, model, backend=None) -> None:
        backend = backend or self.backend_for(model)
        if backend == "deepseek" and not self.deepseek_key(model):
            raise ValueError(english("features.search.key"))
        limit = 128 if backend == "deepseek" else 2000
        for tool in context.tools:
            if tool.name == "web_search":
                tool.parameters["properties"]["query"].update(
                    maxLength=limit, description=english("features.search.query", limit=limit)
                )


def setup(api):
    register(
        Search(api),
        "choose search backend (/search [auto|duckduckgo|deepseek|off])",
        argument_hint="[auto|duckduckgo|deepseek|off]",
    )
