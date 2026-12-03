import errno
import threading
from pathlib import Path

import pytest

from virgo.ai.providers import faux

from tests.support.harness import tool_results
from tests.support.shell import selected


@pytest.mark.parametrize("exit_code", [0, 1])
def test_eight_reads_on_each_side_of_a_foreground_shell(make_session, monkeypatch, exit_code):
    session = make_session()
    read = session.tool("read")
    shell = session.tool(selected(session).tool_name)
    read_file, run_shell = read.execute, shell.execute
    readers = threading.Barrier(8, timeout=3)
    trace = []

    def observed_read(args, ctx):
        group = args["path"].split("-")[0]
        trace.append((group, "start"))
        readers.wait()
        result = read_file(args, ctx)
        trace.append((group, "end"))
        return result

    def observed_shell(args, ctx):
        trace.append(("shell", "start"))
        result = run_shell(args, ctx)
        trace.append(("shell", "end"))
        return result

    monkeypatch.setattr(read, "execute", observed_read)
    monkeypatch.setattr(shell, "execute", observed_shell)
    calls = []
    for group in ("before", "after"):
        if group == "after":
            calls.append((shell.name, {"command": f"exit {exit_code}"}, "shell"))
        for i in range(8):
            path = f"{group}-{i}"
            (session.cwd / path).write_text(path)
            calls.append(("read", {"path": path}, path))
    faux.script("test", faux.reply(tools=calls), faux.reply("done"))
    session.prompt("read both groups around the command")

    results = tool_results(session)
    assert [r.tool_call_id for r in results if r.is_error] == (["shell"] if exit_code else [])
    assert trace == ([("before", "start")] * 8 + [("before", "end")] * 8
                     + [("shell", "start"), ("shell", "end")]
                     + [("after", "start")] * 8 + [("after", "end")] * 8)
    first, second = faux.CALLS["test"]
    assert not any("tool_call_id" in m for m in first["messages"])
    assert [m["tool_call_id"] for m in second["messages"] if "tool_call_id" in m] == [c[2] for c in calls]


def _symlink(alias, target):
    try:
        alias.symlink_to(target)
    except OSError as error:
        if error.errno in (errno.ENOSYS, errno.ENOTSUP) or getattr(error, "winerror", None) in (50, 1314):
            pytest.skip(f"Creating file symlinks is unavailable: {error}")
        raise


def _run_with_held_write(session, monkeypatch, calls):
    # One worker holds the write. The other completes ready calls in submission order.
    session.main.agent.cfg.max_parallel = 2
    unrelated_done = threading.Event()
    release = threading.Event()
    write = session.tool("write")
    execute = write.execute

    def held_write(args, ctx):
        assert release.wait(5)
        return execute(args, ctx)

    monkeypatch.setattr(write, "execute", held_write)

    def on_result(result, event, _session):
        if event.args.get("path") == "other":
            unrelated_done.set()
        return result

    session.bus.on("tool_result", on_result)
    create = ("file_changes", {"changes": [{"op": "create", "path": "other", "content": "independent"}]})
    faux.script("test", faux.reply(tools=[create, *calls, ("read", {"path": "other"})]), faux.reply("done"))
    runner = threading.Thread(target=session.prompt, args=("run the batch",))
    runner.start()
    try:
        assert unrelated_done.wait(4)
    finally:
        release.set()
        runner.join(6)
    results = tool_results(session)
    assert len(results) == len(calls) + 2
    assert all(not result.is_error for result in results), [result.text() for result in results]
    return results[1:]


@pytest.mark.parametrize(("write_path", "edit_path", "read_path"), [
    ("target", "./target", "target"),
    ("alias", "target", "target"),
    ("target", "alias", "target"),
    ("target", "target", "alias"),
])
def test_file_batch_orders_conflicts_and_runs_unrelated_read(make_session, monkeypatch, write_path, edit_path, read_path):
    session = make_session()
    if "alias" in (write_path, edit_path, read_path):
        (session.cwd / "target").write_text("old")
        _symlink(session.cwd / "alias", "target")
    results = _run_with_held_write(session, monkeypatch, [
        ("write", {"path": write_path, "content": "before"}),
        ("edit", {"path": edit_path, "edits": [{"old_text": "before", "new_text": "after"}]}),
        ("read", {"path": read_path}),
    ])
    assert "after" in results[2].text()
    assert (session.cwd / "target").read_text() == "after"


def test_alias_write_orders_searches_of_both_directories(make_session, monkeypatch):
    session = make_session()
    for directory in ("views", "store"):
        (session.cwd / directory).mkdir()
    (session.cwd / "store" / "target").write_text("old")
    _symlink(session.cwd / "views" / "alias", Path("..") / "store" / "target")
    results = _run_with_held_write(session, monkeypatch, [
        ("write", {"path": "views/alias", "content": "updated"}),
        ("grep", {"path": "views", "pattern": "updated"}),
        ("grep", {"path": "store", "pattern": "updated"}),
    ])
    assert "views/alias:1:updated" in results[1].text().replace("\\", "/")
    assert "store/target:1:updated" in results[2].text().replace("\\", "/")


def test_restricted_write_batch_keeps_final_alias_unresolved(broker_session, monkeypatch):
    session = broker_session(approval="never")
    target = session.cwd / "target"
    alias = session.cwd / "alias"
    target.write_text("old")
    _symlink(alias, "target")
    resolved_aliases = []
    resolve = Path.resolve

    def record_resolve(path, *args, **kwargs):
        if path == alias:
            resolved_aliases.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", record_resolve)
    faux.script("test", faux.reply(tools=[
        ("write", {"path": "alias", "content": "new"}),
        ("read", {"path": "target"}),
    ]), faux.reply("done"))
    session.prompt("run the batch")
    write, read = tool_results(session)
    assert write.is_error and "symbolic link" in write.text()
    assert not read.is_error and "old" in read.text()
    assert not resolved_aliases


def test_exclusive_create_preserves_an_existing_alias(make_session):
    session = make_session()
    (session.cwd / "target").write_text("old")
    alias = session.cwd / "alias"
    _symlink(alias, "target")
    faux.script("test", faux.reply(tools=[
        ("file_changes", {"changes": [{"op": "create", "path": "alias", "content": "new"}]}),
        ("read", {"path": "target"}),
    ]), faux.reply("done"))
    session.prompt("run the batch")
    create, read = tool_results(session)
    assert create.is_error and alias.is_symlink()
    assert not read.is_error and "old" in read.text()
