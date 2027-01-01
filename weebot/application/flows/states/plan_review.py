"""PlanReviewState — pauses flow for the user to inspect and approve the plan.

Emits a PlanReviewEvent (renders as a structured plan card in the UI)
followed by a WaitForUserEvent.  The user types "approve" / "yes" to proceed
or describes changes; the response is handled by PlanActFlow.run() on resume.

Control flow:
  1. This state emits events and marks the session paused at the ``plan_approval`` gate
     (``pending_gate`` in session context).
  2. On resume, FlowRouter reads the gate and the user's response, then routes to
     ExecutingState (approve), PlanningState (modify) or, for an empty reply, back to this
     state, which shows the plan again: silence is not approval.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from collections.abc import AsyncGenerator


if TYPE_CHECKING:
    from weebot.application.flows.plan_act_flow import PlanActFlow

from weebot.application.flows.states.base import (  # noqa: F401
    AgentStatus,
    FlowState,
    StateId,
    new_state,
    next_state_after_plan,  # re-exported: the helper moved to base, older imports keep working
    register_state,
)
from weebot.domain.models.event import AgentEvent, ErrorEvent, PlanReviewEvent, WaitForUserEvent
from weebot.domain.models.pending_gate import PLAN_APPROVAL

_log = logging.getLogger(__name__)

_APPROVE_TOKENS = frozenset(
    {
        "approve",
        "approved",
        "yes",
        "ok",
        "proceed",
        "continue",
        "go",
        "go ahead",
        "run",
        "start",
        "lgtm",
        "y",
        "do it",
    }
)


@register_state(StateId.PLAN_REVIEW)
class PlanReviewState(FlowState):
    """Pauses execution for the user to review the proposed plan."""

    status = AgentStatus.PLAN_REVIEW

    def __init__(self, min_steps: int = 1) -> None:
        self._min_steps = min_steps

    async def execute(self, context: PlanActFlow, prompt: str) -> AsyncGenerator[AgentEvent, None]:

        if context._plan is None:
            yield ErrorEvent(error="PlanReviewState entered with no plan")
            context.set_state(new_state(StateId.EXECUTING))
            return

        plan = context._plan

        # AUTO execution mode promises no human pauses: present no gate, execute now.
        # Nobody can approve a cron job's plan either: it would wait forever.
        from weebot.application.flows.states._execution_gates import _is_auto_mode
        from weebot.core.cron_context import in_cron_job

        unattended = not getattr(context, "_plan_review", True) or in_cron_job()
        if _is_auto_mode(context) or unattended:
            _log.info(
                "Plan review skipped (AUTO mode, sub-agent or cron job) for %d-step plan '%s'",
                len(plan.steps),
                plan.title,
            )
            context.set_state(new_state(StateId.EXECUTING))
            return

        # Auto-approve tiny plans to avoid friction on trivial tasks
        if len(plan.steps) < self._min_steps:
            _log.debug(
                "Plan review: auto-approving %d-step plan (min_steps=%d)",
                len(plan.steps),
                self._min_steps,
            )
            context.set_state(new_state(StateId.EXECUTING))
            return

        _log.info("Plan review: presenting %d-step plan '%s' to user", len(plan.steps), plan.title)

        # Mark plan as pending approval in session context (extra dict), and the session
        # WAITING, BEFORE the review event goes out: a client that approves the moment it
        # sees the plan must find a waiting session, not a running one that takes the
        # "approve" for steering (audit X4). The publisher saves this event first.
        from weebot.domain.models.session import SessionStatus

        context._session = context._session.with_pending_gate(PLAN_APPROVAL).set_status(
            SessionStatus.WAITING
        )

        # Emitted, not only yielded, so it is stamped with the session id, saved
        # and published like the other plan events (F37).
        review_event = PlanReviewEvent(
            plan_data=plan.model_dump(mode="json"), step_count=len(plan.steps)
        )
        await context._emit(review_event)
        yield review_event

        # WAITING is already set above. The caller (CLI flow_run) breaks the async-for
        # loop on WaitForUserEvent and calls resume_session() which loads from DB, so the
        # status MUST be WAITING in the DB at that point; the save below makes sure of it.

        # The plan as a file the user can edit before approving (ICM B2);
        # FlowRouter reads it back on approve.
        file_hint = ""
        try:
            from weebot.core import plan_file

            path = plan_file.write(
                context._session.id, plan.title, [s.description for s in plan.steps]
            )
            file_hint = f"\nTo change steps, edit {path} and save, then approve."
        except Exception as exc:  # the file is a convenience; review must not fail on it
            _log.warning("Plan review: could not write the plan file: %s", exc)

        wait_event = WaitForUserEvent(
            question=(
                f"Plan ready ({len(plan.steps)} step{'s' if len(plan.steps) != 1 else ''}):\n"
                + "\n".join(f"  {i+1}. {s.description}" for i, s in enumerate(plan.steps[:8]))
                + ("\n  ..." if len(plan.steps) > 8 else "")
                + "\n\nType 'approve' to start execution, or describe changes / constraints to add."
                + file_hint
            )
        )

        # Persist WAITING directly first, so the status is in the DB even if
        # the emit below fails; the emit adds the event, publishes and saves.
        # (Adding the event here too stored it twice.)
        if context._state_repo:
            await context._state_repo.save_session(context._session)

        try:
            await context._emit(wait_event)
        except Exception:
            _log.warning("Plan review: emitting the wait event failed", exc_info=True)
            context._session = context._session.add_event(wait_event)
            if context._state_repo:
                await context._state_repo.save_session(context._session)

        yield wait_event
