"""Notifications in the live timeline and saved history."""


import pytest

from virgo.agent.types import AgentEvent
from virgo.ai.providers import faux
from virgo.ai.types import ImageContent, TextContent, UserMessage
from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.transcript import EventView, ToolView
from virgo.harness.store import SessionStore

from tests.support.harness import tool_results
from tests.support.shell import selected
from tests.support.tui import commit_message, deliver, has_reply, mounted_transcript, saved_entry, wait_for

OPEN = '<notification source="diagnostics">'
CLOSE = "</notification>"


async def test_compacted_permission_failures_in_live_and_reopened_transcript(ui, broker_session, tmp_path):
    session = broker_session(ui=ui, persist=True, refresh_models=False,
                             settings={"compaction": {"keepRecentTokens": 1}, "language": "en"})
    shell = selected(session).tool_name
    outside = tmp_path / "outside.txt"
    outside.write_text("outside the workspace")
    faux.push("test", faux.reply(tools=[
        ("read", {"path": str(outside)}), (shell, {"command": "git push --dry-run --force origin feature"}),
    ]), faux.reply("Both operations were blocked."))
    app = VirgoApp(session, ui, initial="Check the file and the command")
    async with app.run_test(size=(100, 32)) as pilot:
        for _ in range(2):
            await wait_for(pilot, lambda: app.active_confirmation is not None)
            await pilot.press("n")
        await wait_for(pilot, lambda: has_reply(app, "Both operations were blocked.") and not app.controller.busy)
        ids = {result.tool_name: result.details["error"]["error_id"] for result in tool_results(session)}
        assert ids.keys() == {"read", shell} and len(set(ids.values())) == 2
        faux.push("test", faux.reply("Two operations were blocked."))
        app.controller.submit("/compact")
        await wait_for(pilot, lambda: session.store.last_compaction() is not None and not app.controller.busy)

        def check_transcript():
            rows = [row for row in app.transcript.query(ToolView) if row.status == "blocked"]
            assert len(rows) == 2 and {row.tool_name for row in rows} == set(ids)
            for row in rows:
                boundary = row.details["boundary"]
                assert boundary["kind"] == ("resource_denied" if row.tool_name == "read" else "high_risk_denied")
                assert boundary["payload_started"] is False and boundary["side_effects"] == "none"
                assert row.details["error"]["error_id"] == ids[row.tool_name]

        check_transcript()
        restored = SessionStore.load(session.store.path)
        await app.transcript.load_history(restored.branch())
        check_transcript()


async def test_user_authored_diagnostic_xml_stays_literal():
    literal = f"{OPEN}\nhello\n{CLOSE}"
    message = UserMessage([TextContent(literal), ImageContent("", "image/png")])
    expected = literal + "\n[image: image/png]"
    async with mounted_transcript() as (view, pilot):
        await deliver(view, "agent_start")
        await deliver(view, "turn_start")
        for agent in ("main", "main", "explorer"):
            await view.consume(AgentEvent("message_end", agent, message=message))
        assert view.query_one(".user-message").content.plain == "> " + expected
        rows = list(view.query(EventView))
        assert [(row.kind, row.agent) for row in rows] == [("user", "main")]
        for row in rows:
            row.action_toggle()
            assert row.output.content == expected


@pytest.mark.parametrize("delivery", ["live", "history"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("opening", ['<notification source="jobs">', '<notification source="calendar">', "<notification>"])
async def test_notification_envelope_unwraps_in_transcript(opening, newline, delivery):
    body = f"Job finished{newline}  Details follow.  {newline}"
    message = UserMessage([TextContent(f"{opening}{newline}{body}{newline}{CLOSE}")], kind="notification")
    async with mounted_transcript() as (view, pilot):
        if delivery == "live":
            await commit_message(view, message)
        else:
            await view.load_history([saved_entry(message)])
        row = view.query_one(EventView)
        assert row.kind == "notification" and not row.output.display
        header = row.header.content.plain
        assert header.startswith("▸ Notification · Job finished")
        assert "<notification" not in header and CLOSE not in header
        row.action_toggle()
        assert row.output.display and row.output.content == body


@pytest.mark.parametrize("text", [
    "Background news", f'<notification source=jobs>\nJob finished\n{CLOSE}',
    f"before {OPEN}\nhello\n{CLOSE}", f"{OPEN}\nhello\n{CLOSE}\nafter", f"{OPEN}\nunterminated",
])
async def test_unframed_and_malformed_notifications_stay_literal(text):
    async with mounted_transcript() as (view, pilot):
        await commit_message(view, UserMessage(text, kind="notification"))
        row = view.query_one(EventView)
        assert row.kind == "notification" and row.header.content.plain.startswith("▸ Notification · ")
        row.action_toggle()
        assert row.output.content == text


@pytest.mark.parametrize("body", ["", "  \t", "\n  unexpected </notification> in input\r\n  next line\n"])
async def test_diagnostic_content_blocks_preserve_body_and_images(body):
    async with mounted_transcript() as (view, pilot):
        message = UserMessage([TextContent(f"{OPEN}\r\n{body}\r\n{CLOSE}"), ImageContent("", "image/png")],
                              kind="notification")
        await view.load_history([saved_entry(message)])
        row = view.query_one(EventView)
        assert row.kind == "diagnostics"
        row.action_toggle()
        assert row.output.content == body + "\n[image: image/png]"
