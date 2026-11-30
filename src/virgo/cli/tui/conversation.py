"""Typed state owned by one live conversation in the fullscreen client.

A :class:`ConversationState` is the only stored copy of the per-conversation
UI state. Each ``RunController`` owns exactly one state and is the
conversation's binding to its ``AgentSession`` and ``FullscreenUI``; switching
panes therefore only selects another controller instead of copying attributes
between the application and the pane.

Only the UI thread mutates this state. Workers keep communicating through the
thread-safe :class:`~virgo.cli.tui.bridge.FullscreenUI` queues as before.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .activity import RunActivity
    from .bridge import Confirmation, FullscreenUI, InputRequest
    from .editor import InputHistory
    from .path_completion import PathCompletion


@dataclass
class ConversationState:
    """Mutable presentation and scheduling state of one conversation.

    ``activity`` carries the animation clock and run summary; ``history`` is
    the user-level input history shared by every live pane. The request queues
    hold what the bridge has not answered yet. The active confirmation or input request
    owns the dock.
    """

    activity: RunActivity
    history: InputHistory
    confirmations: OrderedDict[int, Confirmation] = field(default_factory=OrderedDict)
    input_requests: OrderedDict[int, InputRequest] = field(default_factory=OrderedDict)
    active_request: Confirmation | InputRequest | None = None
    completion_names: list[str] = field(default_factory=list)
    completion_query: str | None = None
    completion_cursor: tuple[tuple[int, int], bool] | None = None
    path_completion: PathCompletion | None = None
    completion_suppressed: str | None = None
    last_interrupt: float = 0.0
    browsing: bool = False
    deferred: deque[str] = field(default_factory=deque)
    steering: list[str] = field(default_factory=list)

    @property
    def has_requests(self) -> bool:
        return self.active_request is not None or bool(self.confirmations or self.input_requests)

    def next_request(self, bridge: FullscreenUI) -> Confirmation | InputRequest | None:
        """Take the oldest pending approval first, then the oldest pending input."""
        for queue, pending in ((self.confirmations, bridge.is_confirmation_pending),
                               (self.input_requests, bridge.is_input_pending)):
            while queue:
                request_id, request = queue.popitem(last=False)
                if pending(request_id):
                    return request
        return None
