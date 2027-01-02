"""Steps that stopped for a tool approval, kept so a "yes" carries on from the same point.

A step that pauses ends its ``ExecutorAgent``, and the resume builds a new one. Without the
conversation the new one started the step from the beginning: the model wrote a slightly
different call, the single-use grant (bound to the exact call, ADR-013) did not match it, and
the person was asked again. The approved call itself never ran.

The store is one per process and in memory, like the grants in ``tool_approval``: after a
restart both are gone and the step starts over, which asks again and never runs a call
nobody approved. It holds no approval of its own: the held call goes through every guard
again and runs only if the grant is there.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from weebot.domain.models.event import AgentEvent
from weebot.domain.models.plan import Step
from weebot.domain.models.tool_result import ToolResult

MAX_PAUSED_STEPS = 64
"""Paused steps kept before the oldest is dropped; a dropped one starts over on resume."""


@dataclass
class PausedStep:
    """What a step needs to go on after the approval it stopped for."""

    step_id: str
    description: str
    conversation: list[dict[str, Any]]
    # The calls of the interrupted batch that the model has no answer for yet, the one that
    # asked first. The others already ran, so their results are kept and not run again.
    waiting: list[tuple[dict[str, Any], ToolResult]]
    notes: list[str]
    guard: Any  # IterationGuard: the loop limits count over the whole step
    batch: Any  # ToolBatchRunner: its error streaks and seen results, likewise
    turns_used: int
    thoughts: int
    step_result: str = ""
    events: list[AgentEvent] = field(default_factory=list)  # tool results before the pause
    held_at: float = field(default_factory=time.monotonic)


class PausedSteps:
    """At most one paused step per session: a flow stops at its first approval."""

    def __init__(self, limit: int = MAX_PAUSED_STEPS) -> None:
        self._limit = limit
        self._held: OrderedDict[str, PausedStep] = OrderedDict()

    def hold(self, session_id: str, paused: PausedStep) -> None:
        if not session_id:
            return
        self._held[session_id] = paused
        self._held.move_to_end(session_id)
        while len(self._held) > self._limit:
            self._held.popitem(last=False)

    def take(self, session_id: str, step: Step) -> PausedStep | None:
        """The paused run of *step*, once. Any other step means the plan moved on: drop it.

        Step ids are positional, so a re-planned step can carry an old id; the description
        has to match too.
        """
        paused = self._held.pop(session_id, None)
        if paused is None or (paused.step_id, paused.description) != (step.id, step.description):
            return None
        return paused

    def forget_session(self, session_id: str) -> None:
        self._held.pop(session_id, None)


_PAUSED = PausedSteps()


def paused_steps() -> PausedSteps:
    return _PAUSED
