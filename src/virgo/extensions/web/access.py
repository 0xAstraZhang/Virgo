"""Shared web permission, request binding and credential policy, independent of routing."""

from __future__ import annotations

import hashlib
import json
import os

from ...ai.web import deepseek_endpoint, endpoint, offers_for
from ...i18n import english
from .service import web_service


class WebAccess:
    operation: str
    default_backend: str

    def validate_settings(self):
        if self.mode not in {"auto", "native", "builtin", "off"}:
            raise ValueError(self.api.t(f"features.{self.operation}.mode"))
        limit = self.max_uses
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError(self.api.t(f"features.{self.operation}.max_uses"))

    @property
    def config(self) -> dict:
        return self.api.settings.get(self.operation, {})

    @property
    def selection(self) -> str:
        return self.config.get("backend", self.default_backend) if self.mode == "builtin" else self.mode

    def set_selection(self, choice: str) -> None:
        self._save_selection(choice)

    def _save_selection(self, choice: str, **extra) -> None:
        if choice not in {"auto", self.default_backend, "deepseek", "off"}:
            raise ValueError(self.api.t(f"features.{self.operation}.selection"))
        if choice == "deepseek" and not self.deepseek_key(self.api.model):
            raise ValueError(self.api.t(f"features.{self.operation}.key"))
        builtin = choice not in {"auto", "off"}
        selection = {
            "mode": "builtin" if builtin else choice,
            "backend": choice if builtin else self.default_backend,
            **extra,
        }
        self.api.settings.save_user({self.operation: selection})
        for key, value in selection.items():
            self.api.settings.set(f"{self.operation}.{key}", value)
        web_service(self.api).clear()

    def client_available(self, backend, model):
        return backend == self.default_backend or backend == "deepseek" and bool(self.deepseek_key(model))

    @property
    def mode(self) -> str:
        return self.config.get("mode", "auto")

    @property
    def max_uses(self) -> int | None:
        return self.config.get("maxUses")

    def _runtime(self, ctx):
        runtime = self.api.runtime_for_context(ctx)
        if runtime is None:
            raise ValueError(english("features.web.context", operation=self.operation))
        return runtime

    def consume(self, ctx):
        web_service(self.api).consume(self._runtime(ctx), self.operation, self.max_uses)

    def deepseek_key(self, model=None) -> str:
        """Read credentials at use time; never send a proxy's model key to DeepSeek."""
        env_name = self.config.get("apiKeyEnv")
        if env_name is not None:
            key = os.environ.get(env_name, "") if isinstance(env_name, str) else ""
            return key.strip()
        candidate = model if model is not None and deepseek_endpoint(model) else self.api.resolve("deepseek/_search")
        if not deepseek_endpoint(candidate):
            return ""
        credential = self.api.auth.all().get(candidate.provider)
        if credential:
            if credential.get("type") != "api_key":
                return ""
            connection = credential.get("connection")
            if connection is not None and (
                not isinstance(connection, dict) or connection.get("api") != candidate.api
                or str(connection.get("baseUrl", "")).rstrip("/") != (candidate.base_url or "").rstrip("/")
            ):
                return ""
            key = credential.get("key")
        else:
            key = candidate.options.get("apiKey") or os.environ.get(candidate.api_key_env or "", "")
        return key.strip() if isinstance(key, str) else ""

    def _model_for(self, ctx):
        runtime = self._runtime(ctx)
        # Retries can use a different model without changing runtime.model. Keep
        # that request's choice local to its runtime, including parallel agents.
        state = web_service(self.api).state_for(runtime)
        original, request = state.models if state is not None else (runtime.model, runtime.model)
        return request if original is runtime.model else runtime.model

    def key(self, model) -> tuple:
        credential = self.api.auth.all().get(model.provider, {})
        # Invalidate on account/key changes without retaining secrets in the cache.
        identity = json.dumps(credential, sort_keys=True, default=str)
        identity += str(model.options.get("apiKey") or os.environ.get(model.api_key_env or "", ""))
        return (model.provider, endpoint(model), model.api, model.id,
                hashlib.sha256(identity.encode()).hexdigest())

    def _permitted(self) -> bool:
        provider = self.api.services.get("execution")
        return provider is not None and not self.api.has_tool_hooks(f"web_{self.operation}")

    def execution_backend(self, ctx):
        runtime = self._runtime(ctx)
        model = runtime.model
        state = web_service(self.api).state_for(runtime)
        if state is not None and state.models[0] is runtime.model:
            model = state.models[1]
            if state.backend_config.get(self.operation) == self.config and self.operation in state.backends:
                backend = state.backends[self.operation]
                if backend is None:
                    raise ValueError(english("features.web.client_disabled", operation=self.operation))
                return backend
        return self.backend_for(model)

    def backend_for(self, model) -> str:
        if self.mode == "off":
            raise ValueError(english('features.web.disabled', operation=self.operation))
        if self.mode != "builtin" and model.options.get("native" + self.operation.title()) is not False:
            for offer in offers_for(model):
                if (offer.native and not offer.hosted and offer.capabilities == {self.operation}
                        and self.client_available(offer.backend, model)):
                    return offer.backend
        if self.mode == "native":
            raise ValueError(english('features.web.native_client', operation=self.operation))
        return self.config.get("backend", self.default_backend)
