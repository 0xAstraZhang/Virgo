import threading

from virgo.ai.providers import faux

from tests.support.harness import tool_results


def test_file_batch_orders_conflicts_and_runs_unrelated_read(make_session, monkeypatch):
    session = make_session()
    (session.cwd / "other").write_text("independent")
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
    faux.script("test", faux.reply(tools=[
        ("write", {"path": "target", "content": "before"}),
        ("edit", {"path": "./target", "edits": [{"old_text": "before", "new_text": "after"}]}),
        ("read", {"path": "target"}),
        ("read", {"path": "other"}),
    ]), faux.reply("done"))
    runner = threading.Thread(target=session.prompt, args=("run the batch",))
    runner.start()
    try:
        assert unrelated_done.wait(4)
    finally:
        release.set()
        runner.join(6)
    results = tool_results(session)
    assert len(results) == 4
    assert all(not result.is_error for result in results), [result.text() for result in results]
    assert "after" in results[2].text()
