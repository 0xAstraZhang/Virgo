"""Model-visible continuation and recovery for large saved outputs."""

import re

import pytest

from virgo.ai.providers.openai import convert_messages
from virgo.tools.output import MAX_LINES, save_output_bytes

from tests.support.harness import run_tool


@pytest.fixture
def saved_output_reader(make_session, project):
    session = make_session(extensions=False, refresh_models=False)

    def save(data):
        record = save_output_bytes(data, project, "fixture", execution_context=session.main.execution_context)

        def read(**arguments):
            result = run_tool(session, "read saved output", "read_output", {"output_id": record.id, **arguments})
            return convert_messages("", [result])[0]["content"]

        return read

    return save


def byte_page(text):
    header, body = text.split("\n", 1)
    offsets = re.search(r" offset=(\d+) end_offset=(\d+) total_bytes=(\d+) next_offset=(\d+|null)\]", header)
    assert offsets, header
    start, end, total, cursor = offsets.groups()
    return int(start), int(end), int(total), None if cursor == "null" else int(cursor), body


@pytest.mark.parametrize("data", [
    "".join(f"{i:04}界\r\n" for i in range(6_000)).encode(),
    ("項\u2028" * 4_001).encode(),
    b"\xff" * 55_000,
    b"\x80" * 55_000,
], ids=["numbered-crlf", "unicode-line-breaks", "replacement-characters", "stray-continuation-bytes"])
def test_forward_byte_cursor_covers_only_model_visible_source_bytes(saved_output_reader, data):
    read = saved_output_reader(data)
    pos = 0
    while pos < len(data):
        start, end, total, cursor, body = byte_page(read(byte_offset=pos, byte_limit=30_000))
        assert start == pos < end <= total == len(data)
        assert body == data[start:end].decode("utf-8", errors="replace")
        assert cursor == (end if end < total else None)
        pos = end


def test_tail_byte_range_ends_with_actual_model_visible_tail(saved_output_reader):
    data = "".join(f"{i:04}界\n" for i in range(8_000)).encode()
    start, end, total, cursor, body = byte_page(saved_output_reader(data)(tail=True, byte_limit=30_000))
    assert end == total == len(data) and cursor is None
    assert body == data[start:end].decode("utf-8")
    assert body.endswith("7999界\n")


def test_tiny_tail_includes_the_last_complete_character(saved_output_reader):
    read = saved_output_reader("log🚀".encode())
    assert byte_page(read(tail=True, byte_limit=1)) == (3, 7, 7, None, "🚀")


def test_line_pages_fit_the_cursor_and_preserve_all_rows(saved_output_reader):
    data = "".join(f"row-{i}\n" for i in range(2 * MAX_LINES))
    read = saved_output_reader(data.encode())
    rows = []
    while len(rows) < 2 * MAX_LINES:
        text = read(line_offset=len(rows) + 1, line_limit=MAX_LINES)
        page = re.findall(r"(?m)^\d+\|(row-\d+)$", text)
        assert page
        rows.extend(page)
        if len(rows) < 2 * MAX_LINES:
            assert f"line_offset={len(rows) + 1}" in text
    assert rows == data.splitlines()


def test_long_line_message_points_to_a_working_byte_page(saved_output_reader):
    read = saved_output_reader("界\n".encode() + b"needle" + b"x" * (1024 * 1024) + b"\n")
    error = read(line_offset=2, line_limit=1)
    recovery = re.search(r"\bbyte_offset=(\d+)\b", error)
    assert recovery and "pattern search" not in error
    _, _, _, _, body = byte_page(read(byte_offset=int(recovery[1]), byte_limit=6))
    assert body == "needle"


def test_tail_line_range_includes_its_last_advertised_row(saved_output_reader):
    data = "".join(f"row-{i}\n" for i in range(2 * MAX_LINES))
    text = saved_output_reader(data.encode())(tail=True, line_limit=MAX_LINES)
    numbers = [int(value) for value in re.findall(r"(?m)^\d+\|row-(\d+)$", text)]
    assert numbers and numbers == list(range(numbers[0], 2 * MAX_LINES))
    assert f"{numbers[0] + 1}-{2 * MAX_LINES}" in text


def test_saved_tail_line_numbers_can_be_used_for_forward_reads(saved_output_reader):
    read = saved_output_reader("start\rprogress\u2028message\nfinal\n".encode())
    assert read(tail=True, line_limit=1).startswith("2|final\n")
    assert read(line_offset=2, line_limit=1) == "2|final\n"


def test_saved_tail_keeps_end_of_a_log_row_with_many_display_lines(saved_output_reader):
    data = ("stage\r" * 4000 + "finished\n").encode()
    tail = saved_output_reader(data)(tail=True, line_limit=1)
    assert "finished" in tail and "1-1 of 1" in tail
    assert "Full output ID:" not in tail and len(tail.splitlines()) <= MAX_LINES


@pytest.mark.parametrize("tool", ["read", "read_output"])
def test_finished_incomplete_utf8_bytes_stay_addressable(make_session, project, tool):
    session = make_session(extensions=False, refresh_models=False)
    payload = b"AAA\xe2\x80"
    (project / "fixture.txt").write_bytes(payload)
    record = save_output_bytes(payload, project, "fixture", execution_context=session.main.execution_context)
    for offset in (3, 4):
        if tool == "read":
            args = {"path": "fixture.txt", "byte_offset": offset, "byte_limit": 1}
            result = run_tool(session, "inspect final bytes", tool, args)
            assert result.is_error and "at least 3" in result.text()
            args["byte_limit"] = 3
            result = run_tool(session, "inspect malformed bytes", tool, args)
            start, end = result.details["byte_range"]
            body = result.content[0].text
        else:
            args = {"output_id": record.id, "byte_offset": offset, "byte_limit": 1}
            result = run_tool(session, "inspect final bytes", tool, args)
            assert result.is_error and "at least 3" in result.text()
            args["byte_limit"] = 3
            result = run_tool(session, "inspect malformed bytes", tool, args)
            start, end, _, _, body = byte_page(convert_messages("", [result])[0]["content"])
        assert start == offset < end <= len(payload)
        assert body == payload[start:end].decode("utf-8", errors="replace")


def test_search_reports_omitted_after_context(saved_output_reader):
    read = saved_output_reader(b"hit\n" + b"x"*500 + b"\n")
    result = read(pattern="hit", context=1, byte_limit=150)
    assert "1:hit" in result and "context" in result.lower()


def test_direct_reader_rejects_ambiguous_offsets(make_session):
    import threading

    from virgo.agent.types import ToolContext

    session = make_session()
    ctx = ToolContext("read", session.cwd, threading.Event(), origin=session.main.origin)
    reader = session.tool("read_output")
    result = reader.execute({"output_id": "unused", "offset": 2}, ctx)
    assert result.is_error and "line_offset/line_limit" in result.as_text()


def test_read_output_legacy_offset_arg_is_inline_validation_error_not_fatal(make_session, project):
    from tests.support.diagnostics import session_records

    session = make_session(persist=True)
    record = save_output_bytes(b"hello world\n", project, "fixture", execution_context=session.main.execution_context)
    result = run_tool(session, "read with legacy offset", "read_output", {"output_id": record.id, "offset": 2})
    assert result.is_error
    assert "error" not in result.details
    assert "byte_offset" in result.text()
    assert not session_records(session)


@pytest.mark.parametrize("tool", ["read", "read_output"])
def test_unknown_final_line_hint_recovers_actual_tail(make_session, project, monkeypatch, tool):
    from virgo.tools import read_output
    from virgo.tools.fs import read as file_read

    module = file_read if tool == "read" else read_output
    monkeypatch.setattr(module, "_TAIL_EXACT_COUNT_MAX_BYTES", 100)
    session = make_session(extensions=False, refresh_models=False)
    data = b"before\n" * 50 + b"x" * 60_000 + "END🚀".encode()
    if tool == "read":
        (project / "wide.txt").write_bytes(data)
        args = {"path": "wide.txt"}
        options = {"limit": 1}
    else:
        record = save_output_bytes(data, project, "fixture", execution_context=session.main.execution_context)
        args = {"output_id": record.id}
        options = {"line_limit": 1, "byte_limit": 1}
    failed = run_tool(session, "inspect last row", tool, {**args, **options, "tail": True})
    hint = failed.text()
    assert failed.is_error and "last line" in hint.lower(), hint
    if tool == "read":
        match = re.search(r"byte_offset=(\d+), byte_limit=(\d+)", hint)
        assert match, hint
        recovery = {"byte_offset": int(match[1]), "byte_limit": int(match[2])}
    else:
        assert "tail=true" in hint
        recovery = {"tail": True}
    page = run_tool(session, "recover final bytes", tool, {**args, **recovery})
    assert not page.is_error and page.content[-1].text.endswith("END🚀")


def test_clipped_unnumbered_tail_recovers_more_final_bytes(saved_output_reader, monkeypatch):
    from virgo.tools import read_output

    monkeypatch.setattr(read_output, "_TAIL_EXACT_COUNT_MAX_BYTES", 100)
    read = saved_output_reader(b"row\n" * 30 + b"last: " + b"x" * 600 + b"END")
    text = read(tail=True, line_limit=1, byte_limit=128)
    assert "END" in text and len(text.encode()) <= 128
    assert "last line" in text.lower() and "tail=true" in text
    assert "last: " in byte_page(read(tail=True))[-1]
