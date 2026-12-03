"""Tests for session-persisted Broker OutputStore, piped shell capture, and read_output."""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from io import BytesIO

import pytest

from virgo.ai.providers import faux
from virgo.ai.providers.openai import convert_messages
from virgo.execution import FileAccessDenied, HostContext
from virgo.execution_types import ExecutionFailed
from virgo.i18n import english
from virgo.output_store import OutputStore
from virgo.tools import output
from virgo.tools.output import MAX_BYTES, MAX_LINES, CommandOutput, budget, display_output, save_output

from tests.support.harness import run_turn, tool_results
from tests.support.sandbox import python_command, run


def read_outputs(session, *queries):
    calls = [("read_output", arguments) for arguments in queries]
    run_turn(session, "inspect saved output", faux.reply(tools=calls), "done", reset=True)
    return tool_results(session)[-len(calls):]


@pytest.fixture
def saved_queries(make_session, project):
    """Run a batch against one saved record through the model's normal tool calls."""
    def arrange(payload, **options):
        session = make_session(**options)
        record = save_output(payload, project, "fixture", execution_context=session.main.execution_context)

        def query(*requests):
            return read_outputs(session, *({"output_id": record.id, **args} for args in requests))

        return query
    return arrange


def provider_text(results):
    return convert_messages("", results)[0]["content"]


def test_display_output_reports_custom_byte_budget():
    output = CommandOutput("界" * 3000, truncated=True, total_bytes=9000)
    preview = display_output(output, max_bytes=4096)
    heading, tail = preview.split("\n", 1)
    assert "Output truncated" in heading and "4KB" in heading
    assert len(preview.encode()) <= 4096 and tail and output.text.endswith(tail)


@pytest.mark.parametrize("truncate", [output.truncate_head, output.truncate_tail])
def test_large_text_previews_only_allocate_the_requested_window(truncate):
    import tracemalloc

    text = "行\r\n" * 120_000
    tracemalloc.start()
    try:
        shown, cut = truncate(text, max_lines=4, max_bytes=32)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert cut and shown == "行\r\n" * 4
    assert peak < 128 * 1024


@pytest.mark.parametrize("keep", ["head", "tail"])
@pytest.mark.parametrize("original", [
    "row \n" * (MAX_LINES + 1),
    "🚀界" * (MAX_BYTES // 7 + 1),
    "b" * 65_535 + "\r\n" + "界" * 65_536 + "\u2028last",
], ids=["lines", "utf8-bytes", "mixed-line-endings-across-blocks"])
def test_budget_includes_english_notice_and_id(tmp_path, original, keep):
    ctx = HostContext.unrestricted(tmp_path, outputs=OutputStore(tmp_path / "records"))
    preview = budget(original, tmp_path, "test", keep, execution_context=ctx)
    assert len(preview.encode()) <= MAX_BYTES
    assert len(preview.splitlines()) <= MAX_LINES
    [path] = ctx.outputs.directory.glob("*.log")
    assert path.read_bytes() == original.encode()
    body, _ = preview.rsplit("\n\n", 1)
    assert body and (original.startswith(body) if keep == "head" else body in original)
    assert preview == english("tools.output.budget", shown=body, count=len(body.splitlines()),
                        where=english("tools.output.first" if keep == "head" else "tools.output.last"),
                        total=len(original.splitlines()), path=path.stem)


def test_budget_reports_truncation_only_when_text_is_cut(tmp_path):
    exact = "".join(f"{i}\n" for i in range(MAX_LINES))
    assert budget(exact, tmp_path, "t") == exact
    assert not (tmp_path / ".virgo").exists()
    longer = "".join(f"{i}\n" for i in range(MAX_LINES + 5))
    for keep, where in (("head", "first"), ("tail", "last")):
        preview = budget(longer, tmp_path, "t", keep=keep)
        body, notice = preview.rsplit("\n\n", 1)
        assert longer.startswith(body) if keep == "head" else longer.endswith(body)
        assert len(preview.splitlines()) <= MAX_LINES
        assert f"showing the {where} {len(body.splitlines())} of {MAX_LINES + 5} lines" in notice


@pytest.mark.parametrize("retain", [False, True])
def test_in_memory_session_retains_outputs_only_for_evaluation(make_session, project, tmp_path, retain):
    session = make_session(eval_artifacts=tmp_path / "eval" if retain else None)
    outputs = session.output_store_for(session.store)
    record = save_output("result", project, "fixture", execution_context=session.main.execution_context)
    session.shutdown()
    assert outputs.directory.exists() is retain
    if retain:
        reopened = OutputStore(outputs.directory)
        assert reopened.read(reopened.lookup(record.id))[0] == b"result"


def test_byte_cursor_is_visible_in_provider_messages(make_session, project):
    session = make_session(extensions=False, refresh_models=False)
    payload = "AB界CD"
    record = save_output(payload, project, "fixture", execution_context=session.main.execution_context)
    offset, chunks = 0, []
    for expected_next in ("2", "6", "null"):
        results = read_outputs(session, {"output_id": record.id, "byte_offset": offset, "byte_limit": 4})
        message = provider_text(results)
        header, separator, body = message.partition("\n")
        cursor = re.search(r"\bnext_offset=(\d+|null)\b", header)
        assert cursor, f"Missing model-visible continuation in {message!r}"
        assert separator and cursor[1] == expected_next
        assert f"output_id={record.id}" in header and "total_bytes=7" in header
        chunks.append(body)
        if cursor[1] != "null":
            offset = int(cursor[1])
    assert "".join(chunks) == payload


def test_search_cursor_survives_a_tiny_preview(saved_queries):
    query = saved_queries("hit\nhit\n", extensions=False, refresh_models=False)
    visible = provider_text(query({"pattern": "hit", "byte_limit": 5}))
    assert "1:hit" in visible and "line_offset=2" in visible


def test_small_search_page_locates_a_match_that_cannot_be_displayed(saved_queries):
    query = saved_queries("first\n界\nlast\n", extensions=False)
    result, = query({"pattern": "界", "byte_limit": 3})
    assert not result.is_error and "matched line 2" in result.text() and "offset=6" in result.text()
    assert result.details["matches"] == 1
    recovered, = query({"byte_offset": 6, "byte_limit": 3})
    assert recovered.content[-1].text == "界"


def test_saved_output_reports_empty_eof_and_invalid_offsets(saved_queries):
    query = saved_queries("one\ntwo\n", extensions=False)
    eof, past, search_past = query({"byte_offset": 8}, {"byte_offset": 90}, {"pattern": "two", "line_offset": 30})
    assert not eof.is_error and "end of output" in eof.text().lower() and "8" in eof.text()
    assert past.is_error and "90" in past.text() and "8" in past.text()
    assert search_past.is_error and "30" in search_past.text() and "2 lines" in search_past.text()
    empty, = saved_queries("", extensions=False)({})
    assert not empty.is_error and "empty" in empty.text().lower() and "0 bytes" in empty.text()


@pytest.mark.parametrize("args", [{"pattern": "late"}, {"line_offset": 1}, {"line_offset": 2}])
def test_live_output_line_queries_respect_their_announced_snapshot(make_session, monkeypatch, args):
    session = make_session(extensions=False)
    store = session.main.execution_context.outputs
    record, writer = store._open_spool()
    open_read = store.open_read

    @contextmanager
    def growing(record):
        with open_read(record) as (stream, size):
            writer.write(b"late row\n")
            yield stream, size

    with writer:
        writer.write(b"early row\n")
        monkeypatch.setattr(store, "open_read", growing)
        result, = read_outputs(session, {"output_id": record.id, **args})
    if args.get("line_offset") == 2:
        assert result.is_error and "1 lines" in result.text()
    else:
        assert not result.is_error and "late row" not in result.text()
        assert result.details["total_bytes"] == len(b"early row\n")


@pytest.mark.parametrize("limits", [{}, {"byte_limit": 160}], ids=["default", "small-page"])
def test_saved_search_keeps_distant_hit_visible(saved_queries, limits):
    query = saved_queries("界" * 900 + "NEEDLE\n")
    body = provider_text(query({"pattern": "NEEDLE", **limits}))
    assert "1:…" in body and "NEEDLE" in body and len(body) < 520


def test_saved_search_reports_unsearched_bytes_and_can_resume(saved_queries):
    prefix = "first\n"
    wide = "a" * (1024 * 1024) + "NEEDLE\n"
    read = saved_queries(prefix + wide + "last NEEDLE\n")

    def query(**params):
        return provider_text(read(params))

    body = query(pattern="NEEDLE", line_offset=2)
    assert "line 2" in body and "line_offset=3" in body and "no matches" not in body.lower()
    assert f"[{len(prefix)}, {len(prefix) + len(wide)})" in body
    assert query(pattern="NEEDLE", line_offset=2) == body
    assert "3:last NEEDLE" in query(pattern="NEEDLE", line_offset=3)
    assert "NEEDLE" in query(byte_offset=len(prefix) + len(wide) - 7, byte_limit=7)


@pytest.mark.parametrize("extra", ["", "b"])
def test_regex_end_anchor_only_matches_a_complete_line(saved_queries, extra):
    data = "x" * (1024 * 1024 - 1) + "A" + extra
    result, = saved_queries(data)({"pattern": "A$"})
    if extra:
        assert result.details["matches"] == 0 and result.details["truncated"]
        assert "[0, 1048577)" in result.text() and "line_offset=" not in result.text()
    else:
        assert result.details["matches"] == 1 and result.text().endswith("A")


def test_read_output_survives_session_resume(make_session, project):
    """Output spilled in a persisted session remains readable after session resume."""
    payload = "line-content-" + ("你好世界🚀" * 10000)
    first = make_session(session="new", extensions=False, refresh_models=False)
    try:
        record = save_output(payload, project, "shell", execution_context=first.main.execution_context)
        output_id = str(record)
        session_path = first.store.path
        assert session_path is not None
        # Ensure the session file is non-empty so shutdown retains it.
        run_turn(first, "keep session", "saved", reset=True)
    finally:
        first.shutdown()

    resumed = make_session(session=session_path, extensions=False, refresh_models=False)
    collected = []
    offset = 0
    while True:
        res, = read_outputs(resumed, {"output_id": output_id, "byte_offset": offset, "byte_limit": 4096})
        assert not res.is_error, res.text()
        text = res.content[-1].text
        assert "\ufffd" not in text, "UTF-8 boundary alignment must not split multibyte characters"
        collected.append(text)
        next_offset = res.details["next_offset"]
        if next_offset is None:
            break
        offset = next_offset
    assert "".join(collected) == payload


def test_deferred_spill_to_detached_store_fails_on_close(tmp_path):
    store = OutputStore(tmp_path / "records")
    capture = store.create_deferred(spill_after=0)
    store.detach()
    with pytest.raises(ExecutionFailed, match="Output capture failed.*deleted session"):
        with capture:
            os.write(capture.fileno(), b"hello")
    assert capture.closed and not capture._reader.is_alive()
    assert not list(store.directory.glob("*.log"))


@pytest.mark.parametrize("failure", ["detach", "write", "close"])
def test_failed_spill_drains_child_and_removes_incomplete_record(make_session, project, monkeypatch, failure):
    session = make_session(session="new", settings={"execution": {"mode": "no-limit"}},
                           extensions=False, refresh_models=False)
    store = session.main.execution_context.outputs
    open_spool = store._open_spool
    targets = []

    def fail_spool(prefix):
        if failure == "detach":
            store.detach()
        record, target = open_spool(prefix)
        targets.append(target)

        class FaultyFile:
            def write(self, chunk):
                if failure == "write":
                    raise OSError("simulated write failure")
                return target.write(chunk)

            def close(self):
                target.close()
                if failure == "close":
                    raise OSError("simulated close failure")

        return record, FaultyFile()

    monkeypatch.setattr(store, "_open_spool", fail_spool)
    command = python_command(session, "import sys; sys.stdout.buffer.write(b'x' * (2 << 20)); "
                             "open('finished', 'ab').write(b'1')")
    result = run(session, command, timeout=10)
    assert (project / "finished").read_bytes() == b"1"
    assert result.is_error and result.details.get("status") == "execution_failed", result
    reason = "deleted session" if failure == "detach" else f"simulated {failure} failure"
    assert "Output capture failed" in result.text() and reason in result.text()
    assert not result.details.get("output_id")
    assert len(targets) == (0 if failure == "detach" else 1)
    assert all(target.closed for target in targets)
    assert not list(store.directory.glob("*.log")) and not store._records


def test_untruncated_command_leaves_no_log_files(make_session, project):
    """Normal un-truncated foreground commands must not leave leftover .log files."""
    session = make_session(
        session="new", settings={"execution": {"mode": "no-limit"}},
        extensions=False, refresh_models=False,
    )
    store = session.main.execution_context.outputs
    result = run(session, python_command(session, "print('hello-short-output')"))
    assert not result.is_error and "hello-short-output" in result.text()
    assert result.details["output_id"] is None
    logs = list(store.directory.glob("*.log")) if store.directory.exists() else []
    assert logs == [], f"Unexpected leftover log files: {logs}"


def test_truncated_command_persists_record_and_trash_cleans_up(make_session, project, trash):
    """Truncated command persists an output_id; trashing the session deletes its outputs."""
    session = make_session(
        session="new", settings={"execution": {"mode": "no-limit"}},
        extensions=False, refresh_models=False,
    )
    session_path = session.store.path
    assert session_path is not None
    out_dir = session.main.execution_context.outputs.directory
    result = run(session, python_command(session, f"print('x' * {MAX_BYTES + 4096})"))
    assert not result.is_error and result.details["truncated"] is True
    output_id = result.details["output_id"]
    assert output_id and output_id.startswith("out_")
    assert list(out_dir.glob("*.log"))

    page, = read_outputs(session, {"output_id": output_id, "byte_offset": 0, "byte_limit": 100})
    assert not page.is_error and page.content[-1].text == "x" * 100

    session.trash_session(session_path)
    assert not out_dir.exists()


def test_utf8_pagination_on_a_seekable_snapshot(tmp_path):
    class SnapshotStore(OutputStore):
        @contextmanager
        def open_read(self, record):
            with super().open_read(record) as (source, total), BytesIO(source.read()) as snapshot:
                yield snapshot, total

    store = SnapshotStore(tmp_path / "outputs")
    record, stream = store.create()
    with stream:
        stream.write("A界BC".encode())
    assert store.read(record, offset=1, limit=4, align_utf8=True) == ("界B".encode(), 6, 1)
    assert store.read(record, offset=2, limit=3, align_utf8=True) == (b"BC", 6, 4)


@pytest.mark.parametrize("tail", [True, False])
def test_live_utf8_snapshot_defers_only_incomplete_final_bytes(tmp_path, tail):
    store = OutputStore(tmp_path / "outputs")
    record, spool = store._open_spool()
    with spool:
        spool.write(b"abc\xff\xe7")
        assert store.read(record, align_utf8=True, tail=tail) == (b"abc\xff", 5, 0)
    assert store.read(record, align_utf8=True, tail=tail) == (b"abc\xff\xe7", 5, 0)


def test_live_utf8_cursor_waits_for_complete_characters(tmp_path):
    store = OutputStore(tmp_path / "outputs")
    record, spool = store._open_spool()
    payload = "🚀a界β".encode()
    cursor = 0
    received = []
    with spool:
        for size, byte in enumerate(payload, 1):
            spool.write(bytes([byte]))
            data, total, start = store.read(record, offset=cursor, align_utf8=True)
            assert start == cursor and total == size
            received.append(data.decode())
            cursor = start + len(data)
            assert cursor == len(payload[:size].decode(errors="ignore").encode())
    assert "".join(received).encode() == payload


def test_read_output_exposes_cursor_before_partially_written_character(make_session):
    session = make_session(extensions=False, refresh_models=False)
    store = session.main.execution_context.outputs
    record, spool = store._open_spool()
    with spool:
        char = "界".encode()
        spool.write(b"start" + char[:2])
        first, = read_outputs(session, {"output_id": record.id})
        assert first.details["total_bytes"] == 7 and first.details["next_offset"] == 5
        assert first.content[-1].text == "start"
        spool.write(char[2:])
    last, = read_outputs(session, {"output_id": record.id, "byte_offset": first.details["next_offset"]})
    assert last.details["next_offset"] is None and last.content[-1].text == "界"


def test_live_read_stays_within_reported_size(tmp_path):
    class GrowingStore(OutputStore):
        @contextmanager
        def open_read(self, record):
            with super().open_read(record) as (source, total):
                spool.write(b"later")
                yield source, total

    store = GrowingStore(tmp_path / "outputs")
    record, spool = store._open_spool()
    with spool:
        spool.write(b"first")
        assert store.read(record, align_utf8=True) == (b"first", 5, 0)


def test_utf8_pagination_and_cross_session_isolation(tmp_path):
    """UTF-8 boundary alignment, TTL pruning, and cross-session output isolation."""
    outputs_root = tmp_path / "outputs"
    store_a = OutputStore(outputs_root / "session-a")
    store_b = OutputStore(outputs_root / "session-b")

    sample = "中文测试🎉🚀αβγ" * 50
    rec, pipe = store_a.create("test")
    with pipe:
        pipe.write(sample.encode("utf-8"))

    # Read with small odd byte limit (7 bytes) to force cuts inside 3-byte and 4-byte UTF-8 chars.
    chunks = []
    offset = 0
    while True:
        data, total, start = store_a.read(rec, offset=offset, limit=7, align_utf8=True)
        decoded = data.decode("utf-8")  # Must decode strictly without errors!
        chunks.append(decoded)
        end = start + len(data)
        if end >= total:
            break
        offset = end
    assert "".join(chunks) == sample

    # Cross-session isolation.
    with pytest.raises(FileAccessDenied):
        store_b.lookup(rec.id)

def test_read_output_search_tail_and_line_paging(saved_queries):
    lines = [f"line-{i:03d} payload" for i in range(1, 26)]
    lines[4] = "line-005 ERROR: failed on item[0]"
    lines[11] = "line-012 warning: retry later"
    lines[19] = "line-020 error: second item[0] failure"
    payload = "\n".join(lines) + "\n"

    query = saved_queries(payload, persist=True, extensions=False, refresh_models=False)
    lit, first_hit, second_hit, tail_res, page_res, miss = query(
        {"pattern": "item[0]", "fixed_strings": True, "context": 1},
        {"pattern": "error", "ignore_case": True, "max_matches": 1},
        {"pattern": "error", "ignore_case": True, "line_offset": 6},
        {"tail": True, "line_limit": 3},
        {"line_offset": 10, "line_limit": 3},
        {"pattern": "nonexistent-needle"},
    )

    assert not lit.is_error
    assert lit.text().splitlines() == [
        "4-line-004 payload",
        "5:line-005 ERROR: failed on item[0]",
        "6-line-006 payload",
        "--",
        "19-line-019 payload",
        "20:line-020 error: second item[0] failure",
        "21-line-021 payload",
    ]
    assert lit.details["matches"] == 2 and lit.details["truncated"] is False

    assert not first_hit.is_error
    assert "5:line-005 ERROR" in first_hit.text()
    assert first_hit.details["truncated"] is True
    assert first_hit.details["next_line_offset"] == 20

    assert not second_hit.is_error
    assert second_hit.text() == "20:line-020 error: second item[0] failure"
    assert second_hit.details["truncated"] is False

    assert not tail_res.is_error
    assert tail_res.text().startswith("23|line-023 payload\n24|line-024 payload\n25|line-025 payload\n")
    assert "23-25 of 25" in tail_res.text()
    assert tail_res.details["lines"] == [23, 25]

    assert not page_res.is_error
    assert page_res.text().startswith("10|line-010 payload\n11|line-011 payload\n12|line-012 warning: retry later\n")
    assert page_res.details["next_line_offset"] == 13

    assert not miss.is_error and miss.text() == "(no matches)"


def test_read_output_tail_bytes_aligns_utf8_and_validates_conflicts(saved_queries):
    payload = "开头" + ("中文测试🚀" * 100)
    query = saved_queries(payload, persist=True, extensions=False, refresh_models=False)
    tail_bytes, bad_pat, bad_off, bad_tail, bad_flags = query(
        {"tail": True, "byte_limit": 17},
        {"pattern": "测试", "tail": True},
        {"byte_offset": 0, "tail": True},
        {"tail": True, "line_offset": 2},
        {"ignore_case": True},
    )

    assert not tail_bytes.is_error
    assert "\ufffd" not in tail_bytes.text()
    assert payload.endswith(tail_bytes.content[-1].text) and tail_bytes.details["tail"] is True
    assert bad_pat.is_error and "pattern" in bad_pat.text()
    assert bad_off.is_error and "offset" in bad_off.text()
    assert bad_tail.is_error and "tail" in bad_tail.text()
    assert bad_flags.is_error and "pattern" in bad_flags.text()


def test_file_tool_schemas_keep_english_descriptions_in_chinese_ui(broker_session):
    session = broker_session(preset="read-only", settings={"language": "zh-CN"})
    specs = {tool.name: tool for tool in session.main.request_context([]).tools}
    for name in ("read", "glob", "grep", "read_output"):
        assert specs[name] == session.tool(name).spec()
        assert specs[name].description == english(f"tools.{name}.description")
        for prop, schema in specs[name].parameters["properties"].items():
            if "description" in schema:
                assert schema["description"] == english(f"tools.{name}.parameters.properties.{prop}.description")


@pytest.mark.parametrize("payload,query,error,details", [
    pytest.param("a" * (MAX_BYTES - 4) + "\nsecond line\n", {"line_limit": 1}, True, {}, id="lines"),
    pytest.param("match-" + "x" * 180 + "\nmatch-second\n", {"pattern": "match", "byte_limit": 200},
                 False, {"truncated": True}, id="search"),
    pytest.param("first line\n" + "b" * 180 + "\n", {"tail": True, "line_limit": 1, "byte_limit": 200},
                 False, {"lines": [2, 2]}, id="tail"),
])
def test_read_output_strict_byte_budget_on_first_line_across_modes(saved_queries, payload, query, error, details):
    read = saved_queries(payload, persist=True, extensions=False, refresh_models=False)
    result, = read(query)
    assert result.is_error is error
    assert len(result.text().encode("utf-8")) <= query.get("limit", MAX_BYTES)
    assert "Output truncated:" not in result.text()
    for key, value in details.items():
        assert result.details[key] == value


def test_read_output_line_paging_eof_and_single_near_limit_line(make_session, project):
    session = make_session(session="new", extensions=False, refresh_models=False)
    rec_nl = save_output("a\nb\nc\n", project, "nl", execution_context=session.main.execution_context)
    rec_nonl = save_output("a\nb\nc", project, "nonl", execution_context=session.main.execution_context)
    rec_exact = save_output("a" * (MAX_BYTES - 4), project, "exact", execution_context=session.main.execution_context)
    past_nl, past_nonl, last_nonl, exact_one = read_outputs(
        session,
        {"output_id": str(rec_nl), "line_offset": 4},
        {"output_id": str(rec_nonl), "line_offset": 4},
        {"output_id": str(rec_nonl), "line_offset": 3},
        {"output_id": str(rec_exact), "line_limit": 1},
    )

    assert past_nl.is_error and "(3 lines)" in past_nl.text()
    assert past_nonl.is_error and "(3 lines)" in past_nonl.text()
    assert not last_nonl.is_error and last_nonl.text() == "3|c" and last_nonl.details["next_line_offset"] is None
    assert not exact_one.is_error and len(exact_one.text().encode("utf-8")) == MAX_BYTES - 2


def test_read_output_tail_lines_bounds_memory_on_wide_lines(make_session, project):
    import tracemalloc

    session = make_session(session="new", extensions=False, refresh_models=False)
    # Write 16 lines of 1 MiB each (16 MiB total) directly to the output pipe.
    record, pipe = session.main.execution_context.open_output(project, "wide")
    one_mib_line = (b"z" * (1024 * 1024 - 1)) + b"\n"
    with pipe:
        for _ in range(16):
            pipe.write(one_mib_line)

    tracemalloc.start()
    try:
        res, = read_outputs(session, {"output_id": str(record), "tail": True, "line_limit": 16})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert not res.is_error
    assert len(res.text().encode("utf-8")) <= MAX_BYTES
    assert res.details["total_lines"] == 16
    assert peak < 4 * 1024 * 1024, f"Tail line scan retained too much memory: {peak} bytes"


def test_read_output_tail_lines_seeks_directly_above_large_threshold(make_session, project, monkeypatch):
    from virgo.tools import read_output as read_output_mod

    monkeypatch.setattr(read_output_mod, "_TAIL_EXACT_COUNT_MAX_BYTES", 1024)
    session = make_session(session="new", extensions=False, refresh_models=False)
    payload = "".join(f"row-{i}\n" for i in range(1, 500))
    record = save_output(payload, project, "big", execution_context=session.main.execution_context)
    res, = read_outputs(session, {"output_id": str(record), "tail": True, "line_limit": 3, "byte_limit": 200})
    assert not res.is_error
    assert "row-499" in res.text() and "row-498" in res.text()
    assert res.details["total_lines"] is None


@pytest.mark.parametrize("mode", [{}, {"tail": True}, {"line_limit": 1}])
def test_read_output_accepts_explicit_search_defaults(saved_queries, mode):
    query = saved_queries("first\nlast\n", extensions=False, refresh_models=False)
    implicit, explicit = query(mode, {**mode, "fixed_strings": False, "ignore_case": False,
                                      "context": 0, "max_matches": 100})
    assert not explicit.is_error, explicit.text()
    assert explicit.text() == implicit.text()
    for key in ("total_bytes", "next_offset", "next_line_offset", "lines"):
        assert explicit.details.get(key) == implicit.details.get(key)


@pytest.mark.parametrize("options", [
    {"fixed_strings": True}, {"ignore_case": True}, {"context": 1}, {"max_matches": 1},
])
def test_read_output_still_requires_pattern_for_search_options(saved_queries, options):
    result, = saved_queries("row\n", extensions=False, refresh_models=False)(options)
    assert result.is_error and "pattern" in result.text()


@pytest.mark.parametrize("options", [{}, {"pattern": "^last$"}])
def test_saved_output_past_last_line_names_usable_parameter(saved_queries, options):
    query = saved_queries("first\nlast", extensions=False, refresh_models=False)
    past, last = query({**options, "line_offset": 3}, {**options, "line_offset": 2})
    assert past.is_error
    assert "line_offset" in past.text() and "3" in past.text() and "(2 lines)" in past.text()
    assert not last.is_error and "last" in last.text()
