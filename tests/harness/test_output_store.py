"""Tests for session-persisted Broker OutputStore and piped shell capture."""
from __future__ import annotations

import os
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

import pytest

from virgo.ai.providers import faux
from virgo.execution import FileAccessDenied, HostContext
from virgo.execution_types import ExecutionFailed
from virgo.i18n import english
from virgo.output_store import OutputStore
from virgo.tools import output
from virgo.tools.output import MAX_BYTES, MAX_LINES, CommandOutput, budget, display_output, save_output

from tests.support.harness import run_turn, tool_results
from tests.support.sandbox import python_command, run


def read_saved(session, *queries):
    calls = [("read", arguments) for arguments in queries]
    run_turn(session, "inspect saved output", faux.reply(tools=calls), "done", reset=True)
    return tool_results(session)[-len(calls):]


def test_display_output_reports_custom_byte_and_line_budgets():
    output = CommandOutput("界" * 3000, truncated=True, total_bytes=9000)
    preview = display_output(output, max_bytes=4096)
    heading, tail = preview.split("\n", 1)
    assert "Output truncated" in heading and "4KB" in heading
    assert len(preview.encode()) <= 4096 and tail and output.text.endswith(tail)

    lines = CommandOutput("first\n" + "x\n" * (MAX_LINES - 3) + "last", path=Path("command.log"))
    heading, tail = display_output(lines, reserved_lines=4).split("\n", 1)
    assert f"{MAX_LINES - 5} lines" in heading and len(tail.splitlines()) == MAX_LINES - 5
    assert tail.endswith("last") and "first" not in tail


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
                        total=len(original.splitlines()), path=str(path))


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


def test_saved_output_survives_session_resume(make_session, project):
    """Output spilled in a persisted session remains readable after session resume."""
    payload = "line-content-" + ("你好世界🚀" * 100)
    first = make_session(session="new", extensions=False, refresh_models=False)
    try:
        record = save_output(payload, project, "shell", execution_context=first.main.execution_context)
        output_path = str(record)
        session_path = first.store.path
        assert session_path is not None
        # Ensure the session file is non-empty so shutdown retains it.
        run_turn(first, "keep session", "saved", reset=True)
    finally:
        first.shutdown()

    resumed = make_session(session=session_path, extensions=False, refresh_models=False)
    res, = read_saved(resumed, {"path": output_path})
    assert not res.is_error and res.text() == "1|" + payload + "\n[End of file (1 lines).]"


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
    assert not result.details.get("output_path")
    assert len(targets) == (0 if failure == "detach" else 1)
    assert all(target.closed for target in targets)
    assert not list(store.directory.glob("*.log")) and not store._records


def test_untruncated_command_leaves_no_log_files(make_session):
    """Short foreground commands leave the broker output directory uncreated."""
    session = make_session(
        session="new", settings={"execution": {"mode": "no-limit"}},
        extensions=False, refresh_models=False,
    )
    store = session.main.execution_context.outputs
    result = run(session, python_command(session, "print('hello-short-output')"))
    assert not result.is_error and "hello-short-output" in result.text()
    assert result.details["output_path"] is None
    assert not store.directory.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX output directory symlink")
def test_dangling_output_symlink_does_not_start_command(make_session, project):
    session = make_session()
    directory = session.main.execution_context.outputs.directory
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.symlink_to(project / "missing", target_is_directory=True)
    result = run(session, python_command(session, "from pathlib import Path; Path('started').touch()"))
    assert result.is_error and result.details["boundary"]["reason"] == "invalid_output_dir"
    assert not (project / "started").exists()


@pytest.mark.parametrize("existing", [False, True])
def test_deferred_capture_requires_writable_destination(tmp_path, monkeypatch, existing):
    store = OutputStore(tmp_path / "outputs")
    destination = store.directory if existing else store.directory.parent
    destination.mkdir(exist_ok=True)
    access = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: False if path == destination else access(path, mode))
    with pytest.raises(PermissionError), store.create_deferred():
        pass
    assert store.directory.exists() is existing


def test_truncated_command_persists_record_and_trash_cleans_up(make_session, project, trash):
    """Truncated command persists an output_id; trashing the session deletes its outputs."""
    session = make_session(
        session="new", settings={"execution": {"mode": "no-limit"}},
        extensions=False, refresh_models=False,
    )
    session_path = session.store.path
    assert session_path is not None
    out_dir = session.main.execution_context.outputs.directory
    assert not out_dir.exists()
    result = run(session, python_command(session, f"print('x' * {MAX_BYTES + 4096})"))
    assert not result.is_error and result.details["truncated"] is True
    output_path = result.details["output_path"]
    assert output_path and Path(output_path).is_file()
    assert list(out_dir.glob("*.log"))

    page, = read_saved(session, {"path": output_path, "limit": 1})
    assert not page.is_error and page.text().startswith("1|" + "x" * 4000 + " ... [+")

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
    assert store.read(record, offset=1, limit=4) == ("界B".encode(), 6, 1)
    assert store.read(record, offset=2, limit=3) == ("A界BC".encode()[2:5], 6, 2)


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
        assert store.read(record) == (b"first", 5, 0)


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
        data, total, start = store_a.read(rec, offset=offset, limit=7)
        chunks.append(data)
        end = start + len(data)
        if end >= total:
            break
        offset = end
    assert b"".join(chunks) == sample.encode()

    # Cross-session isolation.
    with pytest.raises(FileAccessDenied):
        store_b.lookup(rec.id)

def test_file_tool_schemas_keep_english_descriptions_in_chinese_ui(broker_session):
    session = broker_session(preset="read-only", settings={"language": "zh-CN"})
    specs = {tool.name: tool for tool in session.main.request_context([]).tools}
    for name in ("read", "glob", "grep"):
        assert specs[name] == session.tool(name).spec()
        assert specs[name].description == english(f"tools.{name}.description")
        for prop, schema in specs[name].parameters["properties"].items():
            if "description" in schema:
                assert schema["description"] == english(f"tools.{name}.parameters.properties.{prop}.description")
