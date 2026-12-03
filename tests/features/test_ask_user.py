"""ask_user: options with a recommendation, free text, dismissal, unattended timeouts, and the UIs."""

from __future__ import annotations

import asyncio
import sys
import threading

import pytest

from virgo.ai.providers import faux
from virgo.ai.types import ToolResultMessage
from virgo.cli.tui.app import VirgoApp
from virgo.cli.tui.bridge import FullscreenUI
from virgo.harness.compaction import estimate_tokens
from virgo.harness.ui import TIMED_OUT

from tests.support.harness import RecordingUI, calls, wait_until
from tests.support.terminal import PtyClient, plain
from tests.support.tui import form_is_ready, wait_for

ASK = {
    "question": "Which database should the service use?",
    "options": [
        {"label": "PostgreSQL", "description": "already used by the other services"},
        {"label": "SQLite"},
        {"label": "MySQL"},
    ],
}


class AskingUI(RecordingUI):
    interactive = True

    def __init__(self, picks=(), typed=()):
        super().__init__()
        self.picks, self.typed = list(picks), list(typed)
        self.asks: list[tuple] = []

    def select(self, question, options, *, timeout=None):
        self.asks.append(("select", question, list(options), timeout))
        pick = self.picks.pop(0)
        return options[pick] if isinstance(pick, int) else pick

    def input(self, question, *, password=False, default="", timeout=None):
        self.asks.append(("input", question, password, timeout))
        return self.typed.pop(0)


def ask_results(s) -> list[ToolResultMessage]:
    return [m for m in s.main.messages if isinstance(m, ToolResultMessage) and m.tool_name == "ask_user"]


def test_options_put_the_recommendation_first_and_add_a_custom_choice(make_session):
    ui = AskingUI(picks=[1])
    s = make_session(("ask_user", ASK), "ok", ui=ui)
    option_schema = s.tool("ask_user").parameters["properties"]["options"]["items"]
    assert option_schema["properties"]["description"]["type"] == "string"
    s.prompt("set up storage")
    (kind, question, options, timeout), = ui.asks
    assert kind == "select" and question == ASK["question"] and timeout is None
    assert options == [
        "A. PostgreSQL (recommended) — already used by the other services",
        "B. SQLite",
        "C. MySQL",
        "D. Type my own answer",
    ]
    (result,) = ask_results(s)
    assert not result.is_error and result.text() == "The user chose B: SQLite"
    assert result.details["choice"] == "B" and result.details["answered"] is True


@pytest.mark.parametrize("args, prompt, picks, typed, interactions, answer", [
    (ASK, "set up storage", [3], "  DuckDB  ", ["select", "input"], "DuckDB"),
    ({"question": "Which environment?"}, "deploy", [], "staging", ["input"], "staging"),
], ids=["custom-choice", "free-text"])
def test_typed_answers(make_session, args, prompt, picks, typed, interactions, answer):
    ui = AskingUI(picks=picks, typed=[typed])
    s = make_session(("ask_user", args), "ok", ui=ui, first_prompt=prompt)
    assert [ask[0] for ask in ui.asks] == interactions
    assert ui.asks[-1] == ("input", args["question"], False, None)
    assert ask_results(s)[0].text() == f"The user answered: {answer}"


def test_chinese_picker_and_english_model_receipt_preserve_user_text(make_session):
    ui = AskingUI(picks=[0])
    args = {"question": "选择文件", "options": [{"label": "报告"}]}
    make_session(("ask_user", args), "好", ui=ui, settings={"language": "zh-CN"}, first_prompt="继续")
    assert ui.asks[0][1:3] == ("选择文件", ["A. 报告（推荐）", "B. 自行填写答案"])
    receipt = calls()[-1]["messages"][-1]
    assert receipt["content"][0]["text"] == "The user chose A: 报告"


def test_fewer_options_move_the_custom_choice_up(make_session):
    ui = AskingUI(picks=[0])
    args = {"question": "Keep the old API?", "options": [{"label": "Yes"}]}
    make_session(("ask_user", args), "ok", ui=ui, first_prompt="refactor")
    assert ui.asks[0][2] == ["A. Yes (recommended)", "B. Type my own answer"]


def test_dismissed_questions_are_not_errors(make_session):
    ui = AskingUI(picks=[None, 3], typed=["   "])
    s = make_session(
        ("ask_user", ASK), ("ask_user", ASK), "ok", ui=ui
    )
    s.prompt("set up storage")
    first, second = ask_results(s)
    for r in (first, second):
        assert not r.is_error and "dismissed" in r.text() and r.details["answered"] is False
        assert "choice" not in r.details and "answer" not in r.details


def test_too_many_options_are_rejected_before_asking(make_session):
    ui = AskingUI()
    args = {"question": "Pick", "options": [{"label": x} for x in "abcd"]}
    s = make_session(("ask_user", args), "ok", ui=ui, first_prompt="go")
    assert ui.asks == [] and ask_results(s)[0].is_error


def test_noninteractive_sessions_reject_undeclared_question_without_a_prompt(make_session):
    ui = RecordingUI()
    s = make_session(("ask_user", ASK), "ok", ui=ui, first_prompt="set up storage")
    (result,) = ask_results(s)
    names = calls()[0]["tools"]
    assert "ask_user" not in names and not ui.questions
    assert result.is_error and not result.details["execution"]["started"]
    assert result.text() == "Unknown tool: ask_user. Available: " + ", ".join(sorted(names))
    assert "choice" not in result.details and "answer" not in result.details


def test_noninteractive_sessions_report_no_answer_without_a_prompt(make_session):
    ui = AskingUI()
    session = make_session(ui=ui)

    def detach(_ctx):
        session.detach_ui()
        return faux.reply(tools=[("ask_user", ASK)])

    faux.script("test", detach, faux.reply("done"))
    session.prompt("Set up storage")
    result, = ask_results(session)
    assert "ask_user" in calls()[0]["tools"] and ui.asks == []
    assert not result.is_error and "not interactive" in result.text()
    assert result.details["answered"] is False
    assert "choice" not in result.details and "answer" not in result.details


def test_clarification_availability_tracks_the_attached_ui(make_session):
    session = make_session("done", ("ask_user", ASK), "done", "done")
    session.prompt("Start unattended")
    headless = calls()[-1]
    session.attach_ui(AskingUI(picks=[0]))
    session.prompt("Continue interactively")
    attached = calls()[-1]
    session.detach_ui()
    session.prompt("Continue unattended")
    detached = calls()[-1]

    assert headless["system"] == attached["system"] == detached["system"]
    assert "ask_user" in attached["tools"]
    other_tools = [name for name in attached["tools"] if name != "ask_user"]
    assert headless["tools"] == other_tools == detached["tools"]
    assert ask_results(session)[0].details["answer"] == "PostgreSQL"


def test_clarification_criteria_are_in_the_model_visible_tool_description(make_session):
    request = make_session(ui=AskingUI()).main.request_context([])
    description = next(tool.description for tool in request.tools if tool.name == "ask_user")
    for condition in ("requirements are genuinely ambiguous", "a decision carries high cost"):
        assert condition in description
        assert condition not in request.system


def test_context_estimate_tracks_the_clarification_capability(make_session):
    session = make_session()

    def prefix_costs():
        sent = session.main.request_context([])
        return session.context_tokens(), estimate_tokens([], system=sent.system, tools=sent.tools)

    headless_estimate, headless_request = prefix_costs()
    session.attach_ui(AskingUI())
    active_estimate, active_request = prefix_costs()
    assert active_estimate - headless_estimate == active_request - headless_request > 0


def test_only_the_lead_agent_gets_the_tool(make_session):
    ui = AskingUI(picks=[0])
    s = make_session(("ask_user", ASK), "ok", ui=ui)
    assert s.tool("ask_user") is not None
    assert s.tool("ask_user", "subagent") is None and s.tool("ask_user", "teammate") is None
    s.prompt("plan storage")
    assert ask_results(s)[0].text() == "The user chose A: PostgreSQL"
    assert ui.questions == []  # no permission prompt
    assert "ask_user" in calls()[0]["tools"]
    assert "<asking>" not in calls()[0]["system"]


def test_runs_woken_by_notifications_time_out_without_an_answer(make_session):
    ui = AskingUI(picks=[TIMED_OUT, 0], typed=[TIMED_OUT])
    s = make_session(
        ("ask_user", ASK),
        ("ask_user", {"question": "Anything else?"}),
        "done",
        ("ask_user", ASK),
        "done",
        ui=ui,
        settings={"askUser": {"unattendedTimeout": 120}},
    )
    s.notify("check CI", mode="follow_up", source="schedule")
    assert s.run_pending()
    picked, typed = ask_results(s)
    assert ui.asks[0][3] == 120 and ui.asks[1][3] == 120
    assert "return answered=false" not in s.tool("ask_user").description
    assert "within 2 minutes" in picked.text()
    for result in (picked, typed):
        assert "did not answer" in result.text()
        assert result.details["timed_out"] is True
        assert result.details["answered"] is False
        assert "choice" not in result.details and "answer" not in result.details
    # A run the user started waits without a deadline.
    s.prompt("again")
    assert ui.asks[2][3] is None


def test_typing_into_an_unattended_run_removes_the_deadline(make_session):
    ui = AskingUI(picks=[0])
    steered = []

    def ask_while_user_steers(ctx):
        # The user types while the response that calls ask_user is still streaming: the message is
        # only queued, and is delivered to the model after the whole tool batch.
        steered.append(s.steer("I'm here"))
        return faux.reply(tools=[("ask_user", ASK)])

    s = make_session(ask_while_user_steers, "ok", ui=ui)
    s.notify("job finished", source="jobs")
    assert s.run_pending()
    assert steered == [True]
    assert ui.asks[0][3] is None


def test_fullscreen_questions_time_out_and_close_the_form():
    ui = FullscreenUI()
    got = []
    t = threading.Thread(target=lambda: got.append(ui.select("Pick", ["A", "B"], timeout=0.2)))
    t.start()
    t.join(3)
    assert got == [TIMED_OUT]
    kinds = [u.kind for u in ui.drain()]
    assert kinds == ["input", "input_cancelled"]


def test_fullscreen_answers_before_the_deadline_win():
    ui = FullscreenUI()
    got = []
    t = threading.Thread(target=lambda: got.append(ui.input("Name?", timeout=5)))
    t.start()
    requests = []
    wait_until(lambda: requests.extend(u.payload for u in ui.drain() if u.kind == "input") or requests)
    assert ui.resolve_input(requests[0].id, "Ada")
    t.join(3)
    assert got == ["Ada"]


REPL_SCRIPT = """
from virgo.ai.providers import faux
from virgo.cli.console import ConsoleBroker, TerminalUI
from virgo.cli.repl import run_repl
from virgo.harness.session import AgentSession

ask = {"question": "Which database?", "options": [{"label": "PostgreSQL"}, {"label": "SQLite"}]}

def answer(ctx):
    return faux.reply("model saw: " + ctx.messages[-1].text())

faux.script("t", faux.reply(tools=[("ask_user", ask)]), answer, faux.reply(tools=[("ask_user", ask)]), answer)
faux.handler("t", lambda ctx: faux.reply("echo: " + ctx.messages[-1].text()))
broker = ConsoleBroker()
ui = TerminalUI(broker)
session = AgentSession(ui=ui, model="faux/t", session=None, approval_policy="never")
run_repl(session, ui, broker)
"""


@pytest.mark.pty
def test_repl_answers_questions_mid_run_and_keeps_reading_afterwards(project, tmp_path):
    with PtyClient(project, tmp_path / "home", [sys.executable, "-c", REPL_SCRIPT]) as terminal:
        terminal.wait_for(lambda data: " /help for commands" in plain(data))
        start = len(terminal.output)
        terminal.send(b"pick storage\r")
        terminal.wait_for(lambda data: "C. Type my own answer" in plain(data), start=start)
        terminal.send(b"3\r")
        terminal.wait_for(lambda data: "Which database?\n> " in plain(data).replace("\r", ""), start=start)
        terminal.send(b"DuckDB\r")
        terminal.wait_for(lambda data: "model saw: The user answered: DuckDB" in plain(data), start=start)

        # The REPL still reads prompts, and a later question in another run, normally.
        start = len(terminal.output)
        terminal.send(b"again\r")
        terminal.wait_for(lambda data: "C. Type my own answer" in plain(data), start=start)
        terminal.send(b"1\r")
        terminal.wait_for(lambda data: "model saw: The user chose A: PostgreSQL" in plain(data), start=start)
        start = len(terminal.output)
        terminal.send(b"after\r")
        terminal.wait_for(lambda data: "echo: after" in plain(data), start=start)
        terminal.send(b"/exit\r")
        assert terminal.finish() == 0


def test_fullscreen_app_answers_mid_run_and_withdraws_unattended_questions(make_session):
    async def scenario():
        ui = FullscreenUI()
        s = make_session(
            ("ask_user", ASK),
            "stored",
            ("ask_user", ASK),
            "checked",
            ui=ui,
            settings={"askUser": {"unattendedTimeout": 0.3}},
        )
        app = VirgoApp(s, ui)
        try:
            async with app.run_test(size=(100, 30)) as pilot:
                app.controller.submit("set up storage")
                await wait_for(pilot, lambda: form_is_ready(app, ASK["question"]))
                assert app.input_request.options[0].startswith("A. PostgreSQL (recommended)")
                await pilot.press("down", "enter")
                await wait_for(pilot, lambda: s.main.agent.last_text == "stored")
                assert ask_results(s)[0].text() == "The user chose B: SQLite"
                await wait_for(pilot, lambda: app.input_request is None and app.focused is app.editor)

                s.notify("check CI", mode="follow_up", source="schedule")
                await wait_for(pilot, lambda: s.main.agent.last_text == "checked", timeout=10)
                assert ask_results(s)[1].details["timed_out"] is True
                await wait_for(pilot, lambda: app.input_request is None and app.focused is app.editor)
                assert not app.state.input_requests
        finally:
            ui.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("options", [True, False])
def test_aborted_question_has_no_answer(make_session, options):
    from virgo.agent.types import ToolContext

    signal = threading.Event()
    ui = AskingUI(picks=[None], typed=[None])
    session = make_session(ui=ui)
    signal.set()
    args = ASK if options else {"question": "Where?"}
    result = session.tool("ask_user").execute(args, ToolContext("ask", session.cwd, signal))
    assert result.is_error and result.details["answered"] is False
    assert "choice" not in result.details and "answer" not in result.details


def test_answering_an_unattended_question_removes_future_deadlines(make_session):
    ui = AskingUI(picks=[0], typed=["more context"])
    session = make_session(
        ("ask_user", ASK),
        ("ask_user", {"question": "What else?"}), "done", ui=ui,
    )
    session.notify("check", source="schedule")
    session.run_pending()
    assert ui.asks[0][3] == 300 and ui.asks[1][3] is None


def test_user_steering_keeps_an_already_displayed_question_open(make_session):
    ui = FullscreenUI()
    session = make_session(
        ("ask_user", ASK), "done", ui=ui,
        settings={"askUser": {"unattendedTimeout": 0.3}},
    )
    session.notify("check", source="schedule")
    worker = threading.Thread(target=session.run_pending)
    worker.start()
    requests = []
    try:
        wait_until(lambda: requests.extend(u.payload for u in ui.drain() if u.kind == "input") or requests)
        assert session.steer("I'm here, let me decide")
        worker.join(0.5)  # Beyond the original deadline, while the user is deciding.
        assert worker.is_alive() and ui.is_input_pending(requests[0].id)
        assert ui.resolve_input(requests[0].id, requests[0].options[1])
        worker.join(3)
        assert not worker.is_alive()
        assert ask_results(session)[0].details["answer"] == "SQLite"
    finally:
        ui.close()
        worker.join(3)


def test_async_question_allows_work_and_routes_one_explicit_answer(make_session):
    ui = AskingUI()
    s = make_session(("ask_user", {**ASK, "async": True}), ("current_time", {}), "waiting", ui=ui)
    s.prompt("investigate")
    result, = ask_results(s)
    question_id = result.details["question_id"]
    assert not ui.asks
    assert any(m.tool_name == "current_time" for m in s.main.messages if isinstance(m, ToolResultMessage))
    s.prompt(f"/answer {question_id} B")
    s.prompt(f"/answer {question_id} A")
    assert len(s.wakeups) == 1
    assert question_id in s.wakeups[0].text() and "SQLite" in s.wakeups[0].text()


def test_async_user_can_inspect_and_withdraw_the_recommended_choices(make_session):
    ui = AskingUI()
    session = make_session(("ask_user", {**ASK, "async": True}), "waiting", ui=ui)
    session.prompt("choose")
    question_id = ask_results(session)[0].details["question_id"]
    assert any("(recommended)" in line for line in ui.lines)
    session.prompt("/answer")
    assert question_id in ui.lines[-1]
    session.prompt(f"/answer cancel {question_id}")
    assert len(session.wakeups) == 1 and question_id in session.wakeups[0].text()


def test_second_question_preserves_the_pending_answer(make_session):
    ui = AskingUI(typed=[None])
    session = make_session(("ask_user", {**ASK, "async": True}),
                           ("ask_user", {"question": "Which region?"}), "waiting",
                           ui=ui, first_prompt="Choose storage")
    posted, follow_up = ask_results(session)
    question_id = posted.details["question_id"]
    session.prompt(f"/answer {question_id} B")
    answer, = session.wakeups
    assert question_id in answer.text() and "SQLite" in answer.text()
    assert follow_up.is_error and question_id in follow_up.text() and not ui.asks


@pytest.mark.parametrize("action", ["abort", "switch"])
def test_interrupt_or_switch_clears_only_that_sessions_question(make_session, action):
    def post():
        session = make_session(("ask_user", {**ASK, "async": True}), "waiting", ui=AskingUI(),
                               persist=True, first_prompt="Choose storage")
        return session, ask_results(session)[0].details["question_id"]

    first, first_id = post()
    second, second_id = post()
    if action == "abort":
        first.abort()
    else:
        path = first.store.path
        first.new_session()
        first.open_session(path)
    first.prompt(f"/answer {first_id} A")
    second.prompt(f"/answer {second_id} B")
    assert not first.wakeups
    answer, = second.wakeups
    assert second_id in answer.text() and "SQLite" in answer.text()


def test_async_question_clears_when_user_replies_in_normal_chat(make_session):
    ui = AskingUI(picks=[1])
    session = make_session(("ask_user", {**ASK, "async": True}), "waiting", ui=ui, first_prompt="Choose storage")
    other = make_session(("ask_user", {**ASK, "async": True}), "waiting", ui=AskingUI(), first_prompt="Choose storage")
    other_id = ask_results(other)[0].details["question_id"]

    # Notification-only wakeups keep the pending question open.
    faux.script("test", faux.reply(tools=[("ask_user", {"question": "Still pending?"})]), faux.reply("noted"))
    session.notify("background job finished", source="job")
    assert session.run_pending()
    assert ask_results(session)[-1].is_error and "still pending" in ask_results(session)[-1].text().lower()

    # A normal user chat turn supersedes the stale pending question so ask_user is not locked out.
    faux.script("test", faux.reply(tools=[("ask_user", ASK)]), faux.reply("confirmed"))
    session.prompt("Use SQLite")
    follow_up = ask_results(session)[-1]
    assert not follow_up.is_error and follow_up.details["answered"] is True
    assert follow_up.details["answer"] == "SQLite"

    # Another session's pending question remains unaffected.
    other.prompt(f"/answer {other_id} B")
    assert len(other.wakeups) == 1 and other_id in other.wakeups[0].text()


@pytest.mark.parametrize("same_session", [False, True], ids=["separate-sessions", "retained-runtime"])
def test_other_main_run_preserves_unattended_deadline(make_session, same_session):
    ui = AskingUI(picks=[0, 0])
    session = make_session(persist=True, ui=ui)
    other = session if same_session else make_session(ui=ui)
    original_path = session.store.path

    def run_other_conversation(_ctx):
        if same_session:
            session.new_session()
        other.prompt("Choose storage here.")
        if same_session:
            session.open_session(original_path)
        return faux.reply(tools=[("ask_user", ASK)])

    faux.push("test", run_other_conversation, faux.reply(tools=[("ask_user", ASK)]),
              faux.reply("chosen"), faux.reply("finished"))
    session.notify("Review storage", source="schedule")
    assert session.run_pending()
    assert [ask[-1] for ask in ui.asks] == [None, 300]
    assert ask_results(session)[0].details["answered"]


def test_steering_during_run_start_removes_question_deadline(make_session):
    ui = AskingUI(picks=[0])
    session = make_session(("ask_user", ASK), "done", ui=ui)
    session.bus.on("before_agent_start", lambda *_: session.steer("I'm here"), priority=10)
    session.notify("Review storage", source="schedule")
    assert session.run_pending()
    assert ui.asks[0][-1] is None


def test_old_runtime_cannot_show_a_question_in_the_new_conversation(make_session):
    ui = AskingUI(picks=[0])
    session = make_session(ui=ui)
    original = session.main

    def switch_before_tool_call(_ctx):
        session.new_session()
        return faux.reply(tools=[("ask_user", ASK)])

    faux.push("test", switch_before_tool_call, faux.reply("done"))
    session.prompt("Choose storage")
    result, = [m for m in original.messages if isinstance(m, ToolResultMessage)]
    assert result.is_error and not ui.asks
