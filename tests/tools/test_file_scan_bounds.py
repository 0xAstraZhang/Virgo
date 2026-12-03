"""Resource bounds through the Broker file tools on real workspace files."""

import marshal
import subprocess
import sys
import threading
import time
import tracemalloc
from contextlib import contextmanager

import pytest

from virgo.agent.types import ToolContext
from virgo.execution import HostContext
from virgo.tools import EDIT, GREP, READ


def test_default_edit_counts_overlapping_matches_with_bounded_memory(project):
    source = b"a" * 1_000_000
    path = project / "rows"
    path.write_bytes(source)
    ctx = ToolContext("edit", project, threading.Event())
    tracemalloc.start()
    try:
        result = EDIT.execute({"path": "rows", "edits": [{"old_text": "aa", "new_text": "b"}]}, ctx)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.is_error and "999999 places" in result.as_text()
    assert "lines: 1, 1, 1, 1, 1, …" in result.as_text()
    assert path.read_bytes() == source
    assert peak < 10 * 1024**2, f"peak {peak / 1024**2:.2f} MiB"


@pytest.mark.parametrize("tool,options", [(READ, {"offset": 50_000}), (GREP, {"pattern": r"\w+"})],
                         ids=["read", "grep"])
def test_cancelled_before_open(project, tool, options):
    ctx = ToolContext("early", project, threading.Event())
    ctx.signal.set()
    result = tool.execute({"path": "unopened", **options}, ctx)
    assert result.is_error and (result.details or {}).get("cancelled"), result.as_text()


@pytest.mark.parametrize("options", [{"offset": 50_000}, {"tail": True}], ids=["forward", "tail-count"])
def test_cancelled_during_line_scan(project, options):
    source = b"row contents\n" * 50_000
    (project / "rows").write_bytes(source)
    ctx = ToolContext("reading", project, threading.Event())
    bytes_read = 0
    abort_at = 96 * 1024

    class ObservedAccess(HostContext):
        @contextmanager
        def open_read(self, *args, **kwargs):
            with super().open_read(*args, **kwargs) as (stream, size):
                original = stream.read

                def read(amount=-1):
                    nonlocal bytes_read
                    data = original(amount)
                    bytes_read += len(data)
                    if bytes_read >= abort_at:
                        ctx.signal.set()
                    return data

                stream.read = read
                yield stream, size

    result = READ.execute({"path": "rows", "limit": 1, **options}, ctx, access=ObservedAccess(project))
    assert ctx.signal.is_set()
    assert result.is_error and (result.details or {}).get("cancelled"), (result.as_text(), bytes_read)
    assert bytes_read < abort_at + 64 * 1024


@pytest.fixture
def child_processes(monkeypatch):
    children = []
    popen = subprocess.Popen

    def launch(*args, **kwargs):
        process = popen(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", launch)
    yield children
    for child in children:
        assert child.returncode is not None and child.stdin.closed and child.stdout.closed


@pytest.mark.parametrize("multiline", [False, True], ids=["one-line", "multiline"])
@pytest.mark.parametrize("cancel", [False, True], ids=["budget", "cancel"])
def test_grep_interrupts_one_match(project, monkeypatch, multiline, cancel, child_processes):
    # Each record checks a fixed-width window, then advances two characters.
    # This is a finite, linear, successful match on a single local line.
    from virgo.tools import _regex_scan

    pattern = r"^(?:(?=[A-Z0-9]{256})[A-Z]\d)*[A-Z0-9]{0,255}$"
    (project / "records").write_bytes(b"A2" * 2_000_000)
    ctx = ToolContext("grep", project, threading.Event())
    monkeypatch.setattr(_regex_scan, "MATCH_TIMEOUT", 2.0 if cancel else 0.04)
    timer = threading.Timer(0.025, ctx.signal.set)
    started = None

    def arm():
        nonlocal started
        if started is None:
            started = time.monotonic()
            if cancel:
                timer.start()

    # Arm after the worker has accepted the subject. On the original in-process
    # path, observe entry into the same native re operation instead.
    load = marshal.load

    def observe_ack(stream):
        reply = load(stream)
        if reply == "matching":
            arm()
        return reply

    def observe_match(frame, event, fn):
        if event == "c_call" and fn.__name__ in ("search", "finditer"):
            if getattr(getattr(fn, "__self__", None), "pattern", None) == pattern:
                arm()

    monkeypatch.setattr(marshal, "load", observe_ack)
    old_profile = sys.getprofile()
    sys.setprofile(observe_match)
    try:
        result = GREP.execute({"pattern": pattern, "path": "records", "multiline": multiline}, ctx)
    finally:
        sys.setprofile(old_profile)
        timer.cancel()
        if timer.ident:
            timer.join()
    assert started is not None
    assert time.monotonic() - started < 0.5, "search continued inside the match"
    assert result.is_error, result.as_text()
    assert len(child_processes) == 1
    if cancel:
        assert ctx.signal.is_set() and result.details.get("cancelled")
    else:
        assert "time" in result.as_text().lower() and "fixed_strings" in result.as_text()


@pytest.mark.parametrize("pattern,options,expected", [
    (r"\b(\w+)\s+\1\b", {}, ["words:1:東京 東京"]),
    (r"^\w+$", {}, ["words:5:²", "words:7:ı"]),
    (r"(?i)^i$", {}, ["words:7:ı"]),
    (r"^café\s+\d+$", {"ignore_case": True}, ["words:2:CAFÉ ٤٢"]),
    ("k.[i]", {"ignore_case": True, "fixed_strings": True}, ["words:3:K.[ı]"]),
])
def test_grep_regular_and_literal_unicode_matches(project, pattern, options, expected):
    (project / "words").write_text("東京 東京\nCAFÉ ٤٢\nK.[ı]\nKxI!\n²\ne\u0301\nı\n", encoding="utf-8")
    ctx = ToolContext("grep", project, threading.Event())
    result = GREP.execute({"path": "words", "pattern": pattern, **options}, ctx)
    assert not result.is_error and result.as_text().splitlines() == expected


def test_plain_search_stays_local_and_regex_worker_is_reused_per_call(project, child_processes):
    for name in ("one", "two"):
        (project / name).write_bytes(b"ordinary row\n" * 16_384 + "a.* match²".encode())
    ctx = ToolContext("grep", project, threading.Event())
    for args in ({"pattern": "match"}, {"pattern": "a.*", "fixed_strings": True}):
        result = GREP.execute(args, ctx)
        assert not result.is_error and result.details["matches"] == 2
        assert not child_processes
    result = GREP.execute({"pattern": r"^a.*\w$"}, ctx)
    assert not result.is_error and result.details["matches"] == 2
    assert len(child_processes) == 1


def test_grep_worker_exit_is_visible_and_not_replayed(project, monkeypatch, child_processes):
    (project / "rows").write_bytes(b"match 123")
    load = marshal.load

    def stop_after_startup(stream):
        reply = load(stream)
        if reply is True:
            child_processes[0].kill()
            child_processes[0].wait()
        return reply

    monkeypatch.setattr(marshal, "load", stop_after_startup)
    result = GREP.execute({"pattern": r"match \d+"}, ToolContext("grep", project, threading.Event()))
    assert result.is_error and "worker stopped" in result.as_text().lower()
    assert len(child_processes) == 1


@pytest.mark.parametrize("pattern,text", [("ab?c", "ac"), ("abc|def", "def"), (r"\bcat{0}", "ca")])
def test_regex_prefilter_keeps_optional_prefixes_and_alternatives(project, pattern, text):
    (project / "rows").write_text(text)
    result = GREP.execute({"pattern": pattern}, ToolContext("grep", project, threading.Event()))
    assert result.as_text() == f"rows:1:{text}"


@pytest.mark.parametrize("source,needle", [("“x”\n", '"x"'), ("row  \n", "row\n")],
                         ids=["normalized", "trailing-whitespace"])
def test_tolerant_edit_reports_count_and_five_locations(project, source, needle):
    path = project / "rows"
    data = (source * 7).encode()
    path.write_bytes(data)
    edit = {"old_text": needle, "new_text": "changed\n"}
    ctx = ToolContext("edit", project, threading.Event())
    result = EDIT.execute({"path": "rows", "edits": [edit]}, ctx)
    assert result.is_error and "7 places" in result.as_text()
    assert "lines: 1, 2, 3, 4, 5, …" in result.as_text() and path.read_bytes() == data
    replaced = EDIT.execute({"path": "rows", "edits": [{**edit, "replace_all": True}]}, ctx)
    assert not replaced.is_error and path.read_bytes().count(b"changed") == 7


def test_multiline_budget_allows_progress_through_already_reported_line(project, monkeypatch):
    from virgo.tools import _regex_scan

    (project / "rows").write_bytes(b"x" * 2_000_000 + b"\nlast")
    monkeypatch.setattr(_regex_scan, "MATCH_TIMEOUT", 0.08)
    result = GREP.execute({"path": "rows", "pattern": ".", "multiline": True},
                          ToolContext("grep", project, threading.Event()))
    assert not result.is_error and result.details["matches"] == 2, result.as_text()
    assert result.as_text().endswith("rows:2:last")


@pytest.fixture
def saved_search(project):
    from virgo.output_store import OutputStore
    from virgo.tools.output import make_read_output_tool, save_output

    access = HostContext.unrestricted(project, outputs=OutputStore(project / "records"))
    reader = make_read_output_tool(lambda _: access)
    ctx = ToolContext("read", project, threading.Event())

    def arrange(payload):
        record = save_output(payload, project, "fixture", execution_context=access)
        return lambda **args: reader.execute({"output_id": record.id, **args}, ctx)

    return arrange, ctx.signal


@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
def test_saved_regex_interrupts_stalled_worker(saved_search, child_processes, monkeypatch, cancel):
    # The stub acknowledges its input, then idles without performing any regex operation.
    stub = """
import marshal, sys, time
reader, writer = sys.stdin.buffer, sys.stdout.buffer
for response in (True, 'matching'):
    marshal.load(reader)
    marshal.dump(response, writer)
    writer.flush()
time.sleep(3)
"""
    arrange, signal = saved_search
    query = arrange("before\nitem 42\nafter\n")
    popen, load = subprocess.Popen, marshal.load
    existing_threads = set(threading.enumerate())
    guards = set()
    acknowledged_at = None

    def slow_worker(argv, **kwargs):
        assert argv[-1].endswith("_regex_worker.py")
        return popen([*argv[:-1], "-c", stub], **kwargs)

    def on_ack(stream):
        nonlocal acknowledged_at
        reply = load(stream)
        if reply == "matching":
            acknowledged_at = time.perf_counter()
            guards.update(set(threading.enumerate()) - existing_threads)
            if cancel:
                # Freeze the match clock after acknowledgement. Only cancellation can interrupt this wait.
                now = time.monotonic()
                monkeypatch.setattr(time, "monotonic", lambda: now)
                signal.set()
        return reply

    monkeypatch.setattr(subprocess, "Popen", slow_worker)
    monkeypatch.setattr(marshal, "load", on_ack)
    result = query(pattern=r"item \d+", context=1)
    assert result.is_error, result.as_text()
    assert acknowledged_at is not None and time.perf_counter() - acknowledged_at < 2
    assert len(child_processes) == 1 and "item 42" not in result.as_text()
    if cancel:
        assert result.details["cancelled"] and "cancel" in result.as_text().lower()
    else:
        assert "timed out" in result.as_text() and "fixed_strings" in result.as_text()
    assert child_processes[0].returncode not in (None, 0)
    assert guards and not any(thread.is_alive() for thread in guards)


def test_saved_regex_reuses_worker_and_preserves_log_lines(saved_search, child_processes):
    arrange, _ = saved_search
    query = arrange("skip\n" + "miss\n" * 4096 + "東京\r2\u2028ok\nafter\n東京\r3\u2028ok")
    args = {"pattern": r"^東京\r\d\u2028ok$", "context": 1, "line_offset": 2, "max_matches": 1}
    literal = query(pattern="東京", fixed_strings=True)
    assert literal.details["matches"] == 2 and not child_processes
    page = query(**args)
    assert page.details["matches"] == 1 and page.details["next_line_offset"] == 4100
    assert "4097-miss\n4098:東京\r2\u2028ok\n4099-after" in page.as_text()
    assert len(child_processes) == 1
    resumed = query(**{**args, "line_offset": page.details["next_line_offset"]})
    assert resumed.as_text() == "4100:東京\r3\u2028ok"
    assert len(child_processes) == 2


def test_saved_regex_stops_before_reading_a_wide_trailing_row(saved_search, monkeypatch):
    from virgo.output_store import OutputStore

    arrange, _ = saved_search
    query = arrange("hit 1\nhit 2\n" + "trailing text " * 100_000)
    positions = []
    open_read = OutputStore.open_read

    @contextmanager
    def observe(store, record):
        with open_read(store, record) as (stream, size):
            yield stream, size
            positions.append(stream.tell())

    monkeypatch.setattr(OutputStore, "open_read", observe)
    page = query(pattern=r"hit \d", max_matches=1)
    assert page.details["next_line_offset"] == 2 and "1:hit 1" in page.as_text()
    assert max(positions) <= 64 * 1024
