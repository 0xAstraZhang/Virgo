"""ask_user: the lead agent asks the user a question when it is unsure.

The model may offer up to three options; the first is its recommendation and a final
"type my own answer" option is always added. Without options the user gets a plain input box.

Runs that the user did not start (woken by a schedule, a finished background job or a teammate)
may have nobody watching. There the question is withdrawn after ``askUser.unattendedTimeout``
seconds (default 300) and reported as unanswered. Runs with no interactive client never show
the question at all.
"""

from __future__ import annotations

from uuid import uuid4

from ..agent.types import AgentTool, ToolContext, ToolResult
from ..harness.extensions import ExtensionAPI
from ..harness.ui import TIMED_OUT
from ..i18n import english
from ..i18n.locales.en.tools import MESSAGES

LETTERS = "ABCD"
MAX_OPTIONS = 3
DEFAULT_UNATTENDED_TIMEOUT = 300.0
DESCRIPTION = MESSAGES["tools.ask_user.description"]


def _timeout(api: ExtensionAPI) -> float:
    value = api.settings.get("askUser.unattendedTimeout", DEFAULT_UNATTENDED_TIMEOUT)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return DEFAULT_UNATTENDED_TIMEOUT
    return max(0.0, float(value))


def _wait_text(seconds: float) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        n = int(seconds // 60)
        return english("features.ask_user.minute" if n == 1 else "features.ask_user.minutes", count=n)
    return english("features.ask_user.seconds", seconds=seconds)


def setup(api: ExtensionAPI) -> None:
    state = {"unattended": False}

    pending = {}

    def answer(session, args):
        question_id, _, reply = args.strip().partition(" ")
        with api.selected_runtime() as runtime:
            origin = runtime.origin
            entry = pending.get(origin)
            if entry is None or entry[0] != question_id or not reply.strip():
                session.ui.print(api.t("features.ask_user.reply_usage"), "error")
                return
            _, question, options = pending.pop(origin)
            reply = reply.strip()
            if reply.upper() in list(LETTERS[:len(options)]):
                reply = options[LETTERS.index(reply.upper())]["label"]
            api.notify(f"User answered question {question_id} ({question}): {reply}", store=origin.root)

    def clear_for(runtime):
        with api.selected_runtime():
            pending.pop(runtime.origin, None)

    def run_started(rt, prompts) -> None:
        if rt.role == "main":
            state["unattended"] = bool(prompts) and all(
                getattr(p, "kind", None) == "notification" for p in prompts
            )

    def user_present(_text, _session) -> None:
        # Steering is delivered only after the current tool batch, so react when it is queued:
        # a question in that batch must not time out on a user who is typing.
        state["unattended"] = False
        api.ui.cancel_input_timeouts()

    def clarification_guidance(runtime):
        if (runtime.role == "main" and getattr(api.ui, "interactive", False)
                and any(tool.name == "ask_user" for tool in runtime.tools)):
            return ("When requirements are genuinely ambiguous or a decision carries high cost, "
                    "clarify with the user instead of making silent assumptions.")

    def execute(args: dict, ctx: ToolContext) -> ToolResult:
        question = args["question"].strip()
        options = [
            {"label": str(o["label"]).strip(), "description": str(o.get("description") or "").strip()}
            for o in args.get("options") or []
        ]
        if not question:
            return ToolResult.error(english("features.ask_user.empty"))
        if any(not o["label"] for o in options):
            return ToolResult.error(english("features.ask_user.empty_option"))
        ui = api.ui
        if not getattr(ui, "interactive", False):
            return ToolResult.text(
                english("features.ask_user.no_user"), details={"question": question, "answered": False}
            )
        if args.get("async"):
            with api.selected_runtime() as runtime:
                if ctx.origin is None or ctx.origin is not runtime.origin or ctx.signal.is_set():
                    return ToolResult.error("The question's originating conversation is no longer active.")
                if ctx.origin in pending:
                    return ToolResult.error(f"Question {pending[ctx.origin][0]} is still pending.")
                question_id = uuid4().hex[:12]
                choices = "\n".join(
                    f"{LETTERS[i]}. {option['label']}" + (f" — {option['description']}" if option["description"] else "")
                    for i, option in enumerate(options)
                )
                pending[ctx.origin] = (question_id, question, options)
                try:
                    ui.print("\n".join(filter(None, [question, choices, api.t("features.ask_user.reply_hint", id=question_id)])))
                except BaseException:
                    pending.pop(ctx.origin, None)
                    raise
            return ToolResult.text(f"Question {question_id} pending. Continue independent work; wait for the answer "
                                   "before taking dependent actions.", details={"question_id": question_id, "answered": False})
        timeout = _timeout(api) if state["unattended"] else None
        details: dict = {"question": question, "options": [o["label"] for o in options]}

        def declined() -> ToolResult:
            if ctx.signal.is_set():
                return ToolResult.text(
                    english("features.ask_user.cancelled"),
                    is_error=True,
                    details={**details, "answered": False, "cancelled": True},
                )
            return ToolResult.text(
                english("features.ask_user.declined"), details={**details, "answered": False}
            )

        def timed_out() -> ToolResult:
            return ToolResult.text(
                english("features.ask_user.timed_out", duration=_wait_text(timeout)),
                details={**details, "answered": False, "timed_out": True},
            )

        if options:
            labels = []
            for i, o in enumerate(options):
                label = f"{LETTERS[i]}. {o['label']}" + (
                    api.t("features.ask_user.recommended") if i == 0 else ""
                )
                labels.append(label + (f" — {o['description']}" if o["description"] else ""))
            custom = api.t("features.ask_user.custom", letter=LETTERS[len(options)])
            picked = ui.select(question, [*labels, custom], timeout=timeout)
            if picked is TIMED_OUT:
                return timed_out()
            state["unattended"] = False
            if picked is None:
                return declined()
            if picked != custom:
                i = labels.index(picked)
                return ToolResult.text(
                    english("features.ask_user.chose", letter=LETTERS[i], answer=options[i]["label"]),
                    details={
                        **details,
                        "answered": True,
                        "choice": LETTERS[i],
                        "answer": options[i]["label"],
                    },
                )
            # The user is present once they picked the custom option: wait for them to type.
            timeout = None
        answer = ui.input(question, timeout=timeout)
        if answer is TIMED_OUT:
            return timed_out()
        state["unattended"] = False
        if answer is None or not answer.strip():
            return declined()
        answer = answer.strip()
        return ToolResult.text(
            english("features.ask_user.answered", answer=answer),
            details={**details, "answered": True, "answer": answer},
        )

    api.register_tool(
        AgentTool.builtin(
            "ask_user", execute,
            {
                "async": {"type": "boolean", "description": "Post without blocking. An explicit reply arrives later. "
                          "At most one pending question per conversation."},
                "question": {"type": "string", "minLength": 1},
                "options": {
                    "type": "array",
                    "maxItems": MAX_OPTIONS,
                    "description": None,
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string", "minLength": 1},
                            "description": {"type": "string"},
                        },
                        "required": ["label"],
                        "additionalProperties": False,
                    },
                },
            },
            required=["question"],
            additional_properties=False,
            description=DESCRIPTION,
            execution_scope="broker",
            side_effect="read",
            sequential=True,
            requires_interactive_ui=True,
        ),
        roles=("main",),
    )
    api.add_request_system_section("ask_user", clarification_guidance)
    api.on("before_agent_start", run_started)
    api.on("user_steer", user_present)
    api.register_command("answer", answer, concurrent=True, description_key="features.ask_user.reply_command",
                         argument_hint="<id> <answer>")
    api.on("runtime_abort", clear_for)
    api.on("session_start", lambda _session: pending.clear())
