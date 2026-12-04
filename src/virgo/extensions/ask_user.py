"""ask_user: the lead agent asks the user a question when it is unsure.

The model may offer up to three options; the first is its recommendation and a final
"type my own answer" option is always added. Without options the user gets a plain input box.

Runs that the user did not start (woken by a schedule, a finished background job or a teammate)
may have nobody watching. There the question is withdrawn after ``askUser.unattendedTimeout``
seconds (default 300) and reported as unanswered. Runs with no interactive client never show
the question at all.
"""

from __future__ import annotations

from ..agent.types import AgentTool, ToolContext, ToolResult
from ..harness.extensions import ExtensionAPI
from ..harness.ui import TIMED_OUT
from ..i18n import english

LETTERS = "ABCD"
MAX_OPTIONS = 3
DEFAULT_UNATTENDED_TIMEOUT = 300.0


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
    unattended = set()

    def run_started(rt, prompts) -> None:
        if rt.role != "main" or not prompts:
            return
        if all(getattr(p, "kind", None) == "notification" for p in prompts):
            with api.selected_runtime():
                if not rt.agent.has_pending_user_input():
                    unattended.add(rt)

    def mark_attended(runtime) -> None:
        with api.selected_runtime():
            unattended.discard(runtime)

    def user_present(_text, _session) -> None:
        # Steering is delivered only after the current tool batch, so react when it is queued:
        # a question in that batch must not time out on a user who is typing.
        with api.selected_runtime() as runtime:
            unattended.discard(runtime)
        api.ui.cancel_input_timeouts()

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
        labels = []
        for i, option in enumerate(options):
            label = f"{LETTERS[i]}. {option['label']}" + (api.t("features.ask_user.recommended") if i == 0 else "")
            labels.append(label + (f" — {option['description']}" if option["description"] else ""))
        with api.selected_runtime() as runtime:
            if ctx.origin is not None and ctx.origin is not runtime.origin:
                return ToolResult.error("The question's originating conversation is no longer active.")
            timeout = _timeout(api) if runtime in unattended else None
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
            custom = api.t("features.ask_user.custom", letter=LETTERS[len(options)])
            picked = ui.select(question, [*labels, custom], timeout=timeout)
            if picked is TIMED_OUT:
                return timed_out()
            mark_attended(runtime)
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
        mark_attended(runtime)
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
            execution_scope="broker",
            side_effect="read",
            sequential=True,
            requires_interactive_ui=True,
        ),
        roles=("main",),
    )
    api.on("before_agent_start", run_started)
    api.on("agent_end", mark_attended)
    api.on("user_steer", user_present)
