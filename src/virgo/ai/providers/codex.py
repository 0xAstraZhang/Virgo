"""ChatGPT account transport using the OpenAI Codex SSE protocol."""

from __future__ import annotations

from ..stream import EventStream, StreamEvent
from ..types import AssistantMessage, Context, Model, StreamOptions
from ..web import is_web_unsupported
from . import responses
from ._errors import attach_error
from ._http import ProviderError, cancelled, classify_error, json_events


def build_params(model: Model, ctx: Context, opts: StreamOptions) -> dict:
    params = responses.common_params(model, ctx, opts)
    params.update(
        instructions=ctx.system or "You are a helpful assistant.",
        text={"verbosity": "low"}, include=["reasoning.encrypted_content"],
        tool_choice="auto", parallel_tool_calls=True,
    )
    if opts.prompt_cache_key:
        params["prompt_cache_key"] = opts.prompt_cache_key
    return params


def _endpoint(model: Model) -> str:
    base = (model.base_url or "https://chatgpt.com/backend-api").rstrip("/")
    if base.endswith("/codex/responses"):
        return base
    if base.endswith("/codex"):
        return base + "/responses"
    return base + "/codex/responses"


def _normalize_events(events):
    for event in events:
        # Some Codex deployments use response.done for the same terminal event.
        if event.get("type") == "response.done":
            event = {**event, "type": "response.completed"}
        yield event


def stream(model: Model, ctx: Context, opts: StreamOptions) -> EventStream:
    out = AssistantMessage(api=model.api, provider=model.provider, model=model.id)
    return EventStream(_events(model, ctx, opts, out), out)


def _events(model: Model, ctx: Context, opts: StreamOptions, out: AssistantMessage):
    token = model.options.get("apiKey", "")
    try:
        if cancelled(opts.signal):
            raise ProviderError("Aborted by user.", "aborted")
        if not token:
            raise ProviderError("Sign in with /login auth openai before using this model.")
        account_id = model.options.get("authMetadata", {}).get("accountId")
        if not account_id:
            raise ProviderError("The OpenAI login has no account ID. Sign in again with /login auth openai.")
        headers = {
            "originator": "virgo",
            "OpenAI-Beta": "responses=experimental",
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            **model.options.get("headers", {}),
            "Authorization": f"Bearer {token}",
            "chatgpt-account-id": account_id,
        }
        if opts.prompt_cache_key:
            headers.setdefault("session-id", opts.prompt_cache_key)
            headers.setdefault("thread-id", opts.prompt_cache_key)
        body = build_params(model, ctx, opts)
        with json_events(
            _endpoint(model), headers, opts.request_params(body), opts.signal,
            io_bridge=opts.io_bridge, codex_session=opts.prompt_cache_key or "", on_dispatch=opts.on_dispatch,
            on_response=opts.on_response, observation_id=opts.observation_id, response_dir=opts.response_dir,
            request_dir=opts.request_dir, on_request=opts.on_request, request_secrets=opts.request_secrets or (token,),
        ) as (events, allow_drain):
            for event in responses.parse_events(
                _normalize_events(events), model, out, opts, web_search=bool(ctx.web_tools),
            ):
                if out.error_message:
                    attach_error(out, None, model, token=token)
                if event.type in ("done", "error"):
                    if event.type == "done":
                        allow_drain()
                    events.close()  # Release the response before publishing the terminal event.
                yield event
    except Exception as error:
        kind, message = classify_error(error, token)
        if ctx.web_tools and is_web_unsupported(error, "search"):
            kind = "search_unsupported"
        out.stop_reason = "aborted" if kind == "aborted" or cancelled(opts.signal) else "error"
        out.error_kind = kind
        out.error_message = message
        attach_error(out, error, model, token=token)
        yield StreamEvent("error", out)
