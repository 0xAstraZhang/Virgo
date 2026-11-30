"""Responses protocol fixtures shared by the SDK and Codex account transports."""
from virgo.ai.providers import responses
from virgo.ai.types import AssistantMessage, StreamOptions

OVERLOAD = {"type": "service_unavailable_error", "code": "server_is_overloaded",
            "message": "Our servers are currently overloaded. Please try again later."}


def terminal_response(status="completed", **fields):
    return {"type": f"response.{status}", "response": {"status": status, **fields}}


def replay_responses(model, events, *, api="", web_search=False):
    """Return the message supplied to the parser and all events it emitted."""
    out = AssistantMessage(api=api)
    parsed = list(responses.parse_events(events, model, out, StreamOptions(), web_search=web_search))
    return out, parsed
