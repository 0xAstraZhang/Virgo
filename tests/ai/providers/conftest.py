from __future__ import annotations

import copy
import threading
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler

import pytest

from virgo.ai.providers._http import AsyncSDKBridge
from virgo.ai.transform import normalize
from virgo.ai.types import (
    AssistantMessage,
    Context,
    ImageContent,
    StreamOptions,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)

from tests.support.http import bypass_proxies, fake_api, serve, sse


@pytest.fixture(params=["mixed", "image-only", "interleaved", "text", "empty", "non-vision"])
def responses_read(request, pixel_png):
    """Exercise the same read history and wire assertions through either Responses transport."""
    caption = TextContent("Image: pixel.png")
    png = ImageContent(pixel_png, "image/png")
    text = {"type": "input_text", "text": "Image: pixel.png"}
    image = {"type": "input_image", "image_url": f"data:image/png;base64,{pixel_png}", "detail": "auto"}
    blocks, output = {
        "mixed": ([caption, png], [text, image]),
        "image-only": ([png], [image]),
        "interleaved": ([caption, png, TextContent("crop"), ImageContent("Yg==", "image/jpeg")], [
            text, image, {"type": "input_text", "text": "crop"},
            {"type": "input_image", "image_url": "data:image/jpeg;base64,Yg==", "detail": "auto"},
        ]),
        "text": ([TextContent(" first "), TextContent("last\n")], " first \nlast\n"),
        "empty": ([], "(no output)"),
        "non-vision": ([caption, png], "Image: pixel.png\n[image omitted: reader does not accept images]"),
    }[request.param]
    history = [
        UserMessage("read the image"),
        AssistantMessage([ToolCall("call_1|fc_1", "read", {"path": "pixel.png"})]),
        ToolResultMessage("call_1|fc_1", "read", blocks),
    ]

    def check(adapter, model, server, expected_stop):
        model.id, model.vision = "reader", request.param != "non-vision"
        history[1].api = model.api
        before = copy.deepcopy(history)
        context = Context("", normalize(history, model))
        assert adapter.stream(model, context, StreamOptions()).result().stop_reason == expected_stop
        items = server["requests"][0]["json"]["input"]
        assert (items[1]["call_id"], items[1]["id"]) == ("call_1", "fc_1")
        assert items[2:] == [{"type": "function_call_output", "call_id": "call_1", "output": output}]
        assert history == before

    return check


@pytest.fixture
def declared_effort(declared_by, effort):
    def build(adapter, model):
        if declared_by == "supported":
            model.supported_reasoning_levels = ("high", effort)
        elif declared_by == "default":
            model.default_reasoning_level = effort
        return adapter.build_params(model, Context("", [UserMessage("hi")]), StreamOptions(effort=effort))

    return build


@pytest.fixture
def cancelled_signal():
    signal = threading.Event()
    signal.set()
    return signal


@pytest.fixture
def server(monkeypatch):
    """A loopback provider API; see ``tests.support.http.fake_api`` for the state a test scripts."""
    bypass_proxies(monkeypatch)
    with fake_api() as state:
        yield state


@pytest.fixture
def keepalive_server(monkeypatch):
    """Record peers for persistent HTTP/1.1. An omitted body uses the delayed chunked SSE tail."""
    bypass_proxies(monkeypatch)

    @contextmanager
    def start(body=None):
        peers = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                peers.append(self.client_address)
                self.send_response(200)
                if body is not None:
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                named = self.path == "/responses"
                message = {"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                           "content": [{"type": "output_text", "text": "ok", "annotations": []}]}
                for event in (
                    {"type": "response.output_text.delta", "output_index": 0, "delta": "ok"},
                    {"type": "response.completed", "response": {"id": "r1", "status": "completed", "output": [message]}},
                ):
                    self.chunk(sse([event], named=named, done=False))
                time.sleep(0.01)
                self.chunk(b"data: [DONE]\n\n")
                self.chunk(b"")  # End of HTTP chunked encoding.

            def chunk(self, data):
                self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                self.wfile.flush()

            def log_message(self, *_args):
                pass

        with serve(Handler) as url:
            yield url, peers

    return start


@pytest.fixture
def check_chunked_connection_reuse(keepalive_server):
    def check(open_stream, *, cache_key=None):
        with keepalive_server() as (url, peers), closing(AsyncSDKBridge()) as bridge:
            opts = StreamOptions(io_bridge=bridge, prompt_cache_key=cache_key)
            for _ in range(4):
                result = open_stream(url, opts).result()
                assert result.stop_reason == "stop" and result.text() == "ok"
            assert len(peers) == 4 and len(set(peers)) == 1

    return check
