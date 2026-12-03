"""Messages between a reusable child conversation and its originating parent."""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass, replace
from weakref import WeakKeyDictionary

from ...agent.types import AgentTool, ToolResult
from ...ai.types import UserMessage


def _receipt(status, *, error=False, **fields):
    data = {"status": status, **fields}
    return (ToolResult.error if error else ToolResult.text)(json.dumps(data, ensure_ascii=False), details=data)


@dataclass
class _Question:
    owner: object
    child_id: str
    job_id: str
    message_id: str
    text: str
    from_child: bool
    signal: object
    answer: str | None = None
    announced: bool = False

    def notice(self):
        return {"agent_id": self.child_id, "job_id": self.job_id,
                "message_id": self.message_id, "message": self.text}


class AgentMessages:
    def __init__(self, api, send_to_child):
        self.api = api
        self.send_to_child = send_to_child
        self._changed = threading.Condition()
        self._questions = {}
        self._inbox_lock = threading.Lock()
        self._inboxes = WeakKeyDictionary()

    def install(self):
        tool = AgentTool.builtin(
            "agent_send", self.send, {
                "agent_id": {"type": "string", "minLength": 1},
                "message": {"type": "string", "minLength": 1},
                "kind": {"type": "string", "enum": ["inform", "question", "reply"]},
                "reply_to": {"type": "string", "minLength": 1},
            }, required=["agent_id", "message"], additional_properties=False,
            execution_scope="delegate", side_effect="read")
        child_parameters = tool.spec().parameters
        child_parameters["properties"]["agent_id"] = {"type": "string", "const": "parent",
                                                      "description": "Send to your originating parent."}
        child = replace(tool, parameters=child_parameters, sequential=True,
                        description="Send progress to your parent, ask a question and wait for the answer, "
                                    "or reply to its open question using reply_to.")
        self.api.replace_tools("agent_send", [(tool, ("main",)), (child, ("subagent",))])
        self.api.on("agent_event", self._on_event)

    def questions(self, owner, job_ids=None, *, announced_only=False):
        with self._changed:
            return [item.notice() for item in self._questions.values()
                    if item.from_child and item.owner is owner and item.answer is None
                    and not item.signal.is_set() and (item.announced or not announced_only)
                    and (job_ids is None or item.job_id in job_ids)]

    def close_child_run(self, owner, job_id):
        """Close unanswered questions even if setup failed before the child's first event."""
        if job_id is None:
            return
        with self._changed:
            for mid, question in list(self._questions.items()):
                if question.owner is owner and question.job_id == job_id:
                    del self._questions[mid]
            self._changed.notify_all()

    def send(self, args, ctx):
        runtime = self.api.runtime_for_context(ctx)
        if runtime is None or runtime.role not in ("main", "subagent"):
            return _receipt("not_delivered", error=True, reason="Missing originating conversation.")
        child_sender = runtime.role == "subagent"
        target = args["agent_id"]
        if (target == "parent") != child_sender:
            return _receipt("not_delivered", error=True,
                            reason="A child can target only parent. A parent must target its own child by agent_id.")
        reply_to = args.get("reply_to")
        kind = args.get("kind", "reply" if reply_to else "inform")
        if kind == "reply":
            if not reply_to:
                return _receipt("not_delivered", error=True,
                                reason="A reply requires reply_to with the question's message_id.")
            return self._reply(runtime, target, reply_to, args["message"])
        if reply_to:
            return _receipt("not_delivered", error=True,
                            reason=f"Omit reply_to for kind={kind!r}. To answer the question, "
                                   "keep reply_to and omit kind or set kind='reply'.")
        if not child_sender and kind == "inform":
            return self.send_to_child(args, ctx)
        owner = runtime.origin.root
        message_id = "msg_" + uuid.uuid4().hex
        if child_sender:
            if kind == "inform":
                self._queue(owner, {"message_id": message_id, "agent_id": runtime.name,
                                    "job_id": runtime.job_id, "message": args["message"]})
                return _receipt("queued", message_id=message_id, recipient="parent",
                                delivery="On the parent's next model turn. No response requested.")
            return self._ask_parent(runtime, message_id, args["message"], ctx.signal)
        return self._ask_child(runtime, target, message_id, args["message"], ctx)

    def _ask_parent(self, runtime, message_id, text, signal):
        if not runtime.job_id:
            return _receipt("not_delivered", error=True, reason="This execution has no job to resume; send an update instead.")
        question = _Question(runtime.origin.root, runtime.name, runtime.job_id, message_id, text, True, signal)
        with self._changed:
            self._questions[message_id] = question

        def publish():
            with self._changed:
                question.announced = True

        try:
            jobs = self.api.services["jobs"]
            if jobs.notify_child_question(question.job_id, publish):
                notice = {"status": "needs_reply", **question.notice()}
                self.api.notify(json.dumps(notice, ensure_ascii=False), source="agent_send", store=question.owner)
                publish()
                jobs.wake_agent_waiters()
            with self._changed:
                while question.answer is None and message_id in self._questions and not signal.is_set():
                    # Cancellation signals are also set by providers and process supervisors.
                    self._changed.wait(0.1)
                if question.answer is None:
                    return _receipt("not_delivered", error=True, message_id=message_id,
                                    reason="Question closed when this execution stopped.")
                return _receipt("answered", reply_to=message_id, agent_id="parent", message=question.answer)
        finally:
            with self._changed:
                self._questions.pop(message_id, None)

    def _ask_child(self, runtime, child_id, message_id, text, ctx):
        owner = runtime.origin.root
        summary = self.api.subagent_store_for(owner).summary(child_id)
        if not summary or not summary["active"] or not summary["job_id"]:
            return _receipt("not_delivered", error=True, reason="Child is idle or unavailable. Use agent to continue its conversation.")
        question = _Question(owner, child_id, summary["job_id"], message_id, text, False, ctx.signal)
        notice = {"status": "needs_reply", **question.notice(), "sender": "parent",
                  "next": "Use agent_send targeting parent with reply_to set to this message_id."}
        with self._changed:
            self._questions[message_id] = question
        sent = None
        try:
            sent = self.send_to_child({"agent_id": child_id, "_job_id": question.job_id,
                                       "message": json.dumps(notice, ensure_ascii=False)}, ctx)
            if sent.is_error:
                return sent
            return _receipt("queued", message_id=message_id, agent_id=child_id, job_id=question.job_id,
                            delivery="The reply arrives on your next regular model turn. Job waits observe execution completion.")
        finally:
            # A question not enqueued cannot be answered by a future run.
            if sent is None or sent.is_error:
                with self._changed:
                    self._questions.pop(message_id, None)

    def _reply(self, runtime, target, message_id, text):
        owner = runtime.origin.root
        child_sender = runtime.role == "subagent"
        child_id = runtime.name if child_sender else target
        with self._changed:
            question = self._questions.get(message_id)
            if (question is None or question.owner is not owner or question.from_child == child_sender
                    or question.child_id != child_id or question.answer is not None
                    or question.signal.is_set() or runtime.agent.signal.is_set()
                    or (child_sender and runtime.job_id != question.job_id)):
                return _receipt("not_delivered", error=True, reply_to=message_id,
                                reason="No open question for this recipient in this execution.")
            if child_sender:
                del self._questions[message_id]
            question.answer = text
            self._changed.notify_all()
        if child_sender:
            self._queue(owner, {"reply_to": message_id, "message_id": "msg_" + uuid.uuid4().hex,
                                "agent_id": child_id, "job_id": question.job_id, "message": text})
        return _receipt("answered", reply_to=message_id, agent_id=child_id, job_id=question.job_id,
                        delivery="Answer accepted for the original question. Recipient processing is unconfirmed.")

    def _inbox(self, owner):
        """Load undelivered passive messages once on resume. Compaction retains the source entries."""
        inbox = self._inboxes.get(owner)
        if inbox is None:
            inbox = {}

            def is_mail(entry):
                if entry["type"] == "custom":
                    return entry.get("kind") == "agent_inbox"
                message = entry.get("message")
                return (entry["type"] == "message" and isinstance(message, dict)
                        and message.get("kind") == "agent_message")

            for entry in owner.entries(matching=is_mail):
                if entry["type"] == "custom":
                    data = entry.get("data")
                    if isinstance(data, dict) and isinstance(data.get("message_id"), str):
                        inbox[data["message_id"]] = data
                elif entry["type"] == "message":
                    # Other versions and extensions can use the same internal
                    # message kind. Only our identified receipt consumes a record.
                    try:
                        data = json.loads(entry["message"]["content"])
                    except (ValueError, TypeError):
                        continue
                    if isinstance(data, dict) and isinstance(data.get("message_id"), str):
                        inbox.pop(data["message_id"], None)
            self._inboxes[owner] = inbox
        return inbox

    def _queue(self, owner, message):
        with self._inbox_lock:
            inbox = self._inbox(owner)
            owner.append("custom", kind="agent_inbox", data=message)
            inbox[message["message_id"]] = message

    def _on_event(self, event, runtime):
        if event.type != "turn_start" or runtime.role != "main":
            return
        with self._inbox_lock:
            owner = runtime.origin.root
            inbox = self._inbox(owner)
            if not inbox:
                return
            owner.capture()
            if owner.anchor != runtime.store.leaf:
                return
            pending = list(inbox.items())
        # A parent has a single active model loop. Run its recorder and extension
        # callbacks outside the mailbox lock so a concurrent sender can proceed.
        for mid, data in pending:
            runtime.agent.append_message(UserMessage(json.dumps(data, ensure_ascii=False), kind="agent_message"))
            with self._inbox_lock:
                del inbox[mid]
