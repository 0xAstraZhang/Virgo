"""Long streams through the provider parsers, without network or SDK decoding time."""

import copy
from functools import partial
from itertools import chain, repeat
from statistics import median
from time import perf_counter
from types import SimpleNamespace

import pytest

from virgo.ai.providers import anthropic, faux, openai, responses
from virgo.ai.types import AssistantMessage, Context, Model, StreamOptions

PIECE = "abcdefghijklmnop"
CASES = [
    ("responses", "text"), ("responses", "thinking"),
    ("openai", "text"), ("openai", "thinking"),
    ("anthropic", "text"), ("anthropic", "thinking"),
    ("faux", "text"),
]


def parser(provider, field, count):
    """Build fixtures before timing. Each invocation gets a fresh message and wire iterator."""
    if provider == "responses":
        kind = "output_text" if field == "text" else "reasoning_summary_text"
        delta = {"type": f"response.{kind}.delta", "delta": PIECE}
        end = {"type": "response.completed"}
        model = Model("fixture", "fixture", "openai-responses")
        return lambda: responses.parse_events(
            chain(repeat(delta, count), [end]), model, AssistantMessage(), StreamOptions(),
        )
    if provider == "openai":
        d = SimpleNamespace(content=None, reasoning_content=None, tool_calls=None)
        setattr(d, "content" if field == "text" else "reasoning_content", PIECE)
        chunk = SimpleNamespace(choices=[SimpleNamespace(delta=d, finish_reason=None)])
        end = SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content=None, tool_calls=None), finish_reason="stop",
        )])
        return lambda: openai._events(chain(repeat(chunk, count), [end]), AssistantMessage())
    if provider == "anthropic":
        block = SimpleNamespace(type=field, signature=None, **{field: ""})
        start = SimpleNamespace(type="content_block_start", index=0, content_block=block)
        piece = SimpleNamespace(type=f"{field}_delta", **{field: PIECE})
        delta = SimpleNamespace(type="content_block_delta", index=0, delta=piece)
        stop = SimpleNamespace(type="content_block_stop", index=0)
        end = SimpleNamespace(type="message_stop")
        return lambda: anthropic._events(chain([start], repeat(delta, count), [stop, end]), AssistantMessage())
    reply = faux.reply(PIECE * count)
    return lambda: faux._events(reply, Context("", []), AssistantMessage(), StreamOptions())


@pytest.mark.parametrize("provider,field", CASES)
def test_partial_is_current_during_each_delta(provider, field):
    values, snapshots = [], []
    for event in parser(provider, field, 3)():
        if event.type == f"{field}_delta":
            snapshots.append(copy.deepcopy(event.partial.content[event.index]))
            values.append(getattr(event.partial.content[event.index], field))
    assert values == [PIECE, PIECE * 2, PIECE * 3]
    assert [getattr(block, field) for block in snapshots] == values


def test_streamed_offsets_count_characters_across_parts_on_interruption():
    wire = [
        {"type": "response.output_text.delta", "content_index": 0, "delta": "🌍\r\n"},
        {"type": "response.output_text.delta", "content_index": 0, "delta": "！"},
        {"type": "response.output_text.delta", "content_index": 1, "delta": "source"},
        {"type": "response.output_text.annotation.added", "content_index": 1,
         "annotation": {"start_index": 0, "end_index": 6}},
    ]
    out = AssistantMessage()
    events = responses.parse_events(wire, Model("fixture", "fixture", "openai-responses"), out, StreamOptions())
    first_delta = next(event for event in events if event.type == "text_delta")
    assert first_delta.partial.text() == "🌍\r\n"
    assert list(events)[-1].type == "error" and out.error_kind == "retryable"
    assert out.text() == "🌍\r\n！source"
    assert out.content[0].citations == [{"start_index": 4, "end_index": 10}]


def parse_duration(parse, field, count):
    start = perf_counter()
    for event in parse():
        last = event
    value = getattr(last.partial.content[0], field)
    elapsed = perf_counter() - start
    assert last.type == "done" and len(value) == len(PIECE) * count
    return elapsed


@pytest.mark.parametrize("provider,field", CASES)
def test_long_stream_accumulation_scales_with_text(provider, field):
    small, large = [partial(parse_duration, parser(provider, field, n), field, n) for n in (5_000, 20_000)]
    pairs = [(small(), large()) for _ in range(7)]
    short, long = [median(times) for times in zip(*pairs, strict=True)]
    print(f"{provider} {field}: {short * 1000:.3f} / {long * 1000:.3f} ms")
    assert long / short <= 6
