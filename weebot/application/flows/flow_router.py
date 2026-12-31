"""FlowRouter — resolves initial flow state from session context.

Extracted from PlanActFlow.run() to reduce coupling and make state
routing testable in isolation.  Determines whether a session should
resume, re-plan, enter product-gate clarification, or plan-review
approval.

Returns both the resolved FlowState and a (possibly mutated) Session,
so callers can apply context mutations alongside the transition.
"""

from __future__ import annotations

import logging
from typing import Any

from weebot.domain.services.session_lessons import project_key
from weebot.application.flows.states.base import FlowState, StateId, new_state
from weebot.application.flows.states.executing import ExecutingState
from weebot.application.flows.states.planning import PlanningState
from weebot.domain.models.pending_gate import (
    INBOUND_MAIL,
    PLAN_APPROVAL,
    PRODUCT_CLARIFICATION,
    TOOL_APPROVAL,
    pending_gate,
    without_gate,
)
from weebot.domain.models.session import Session, SessionStatus
from weebot.domain.models.session_budget import with_refusal

logger = logging.getLogger(__name__)


def _apply_plan_file(session: Session) -> Session:
    """If the user edited Output/<session>/01_plan.md, the edited steps are the
    plan (ICM B2). Unchanged steps keep their ids; an untouched file changes nothing."""
    from weebot.core import plan_file
    from weebot.domain.models.event import PlanEvent
    from weebot.domain.models.plan import PlanStatus, Step

    plan = session.get_last_plan()
    edited = plan_file.read_steps(session.id) if plan is not None else None
    if not edited or edited == [s.description for s in plan.steps]:
        return session
    by_text = {s.description: s for s in plan.steps}
    steps = [by_text.get(d) or Step(id=f"edited-{i}", description=d) for i, d in enumerate(edited, 1)]
    logger.info("Plan file edited by the user: %d -> %d steps", len(plan.steps), len(steps))
    new_plan = plan.model_copy(update={"steps": steps})
    return session.add_event(
        PlanEvent(status=PlanStatus.UPDATED, plan=new_plan.model_dump(mode="json"))
    )


def _with_extra(session: Session, extra: dict) -> Session:
    context = session.context.model_copy(update={"extra": extra})
    return session.model_copy(update={"context": context})


def _resume_product_gate(session: Session, prompt: str) -> tuple[FlowState, Session]:
    """The answer to the product gate's clarifying questions: back into that state with it."""
    from weebot.application.flows.states.product_gate import ProductGateState

    logger.info("Resuming product gate with user clarification")
    return ProductGateState(resume_with=prompt), session.without_pending_gate()


def _resume_plan_review(session: Session, prompt: str) -> tuple[FlowState, Session]:
    """The reply to a plan awaiting approval: approve it, change it, or be asked again."""
    from weebot.application.flows.states.plan_review import _APPROVE_TOKENS

    response = prompt.strip().lower()
    # The gate is cleared whatever the reply: a decline or a re-ask sets its own state up below.
    updated = session.without_pending_gate()

    if not response:
        # Silence is not consent, here as in the user gates below: a resume with no text (a
        # recovery, an empty /resume body) must not start the plan. Show it and ask again,
        # with the user's edits to the plan file applied: the review rewrites that file.
        logger.info("Empty reply at plan review — presenting the plan again")
        return new_state(StateId.PLAN_REVIEW), _apply_plan_file(updated)

    if response in _APPROVE_TOKENS:
        logger.info("Plan approved by user — proceeding to execution")
        updated = _apply_plan_file(updated)
        # Transition from WAITING → RUNNING so the main loop
        # doesn't break prematurely (it breaks on WAITING).
        return ExecutingState(), updated.set_status(SessionStatus.RUNNING)

    logger.info("User requested plan modification: %r", prompt[:80])
    # Set modification context so PlanningState re-runs
    updated = _with_extra(
        updated,
        {
            **updated.context.extra,
            "_intent_reviewed": False,
            "_plan_modification_request": prompt,
        },
    )
    # RUNNING for the same reason the approve branch above states: the
    # run loop breaks on WAITING (plan_act_flow.py), and PlanReviewState
    # leaves the session WAITING before it pauses. Without this, asking
    # for a plan change re-planned once and then halted -- the user saw
    # a new plan and nothing after it.
    return PlanningState(), updated.set_status(SessionStatus.RUNNING)


def _answer_user_gate(
    session: Session, gate: str, prompt: str, extra: dict | None
) -> tuple[FlowState | None, Session]:
    """The reply to a gate that asked the human a question (mail, constraint, tool approval).

    Without this, the resume fell through to the ordinary resume, which returns ExecutingState
    without reading `prompt` at all. These gates ask the user to approve *or* to say how they
    want the content handled, and neither half was honoured: for the inbound-mail gate untrusted
    email was acted on identically whatever the human typed, which is the one thing ADR 006
    exists to prevent.

    Returns ``(None, session)`` for an approval, so the caller carries on with the ordinary
    resume of "as before"; otherwise the state to re-plan in.
    """
    from weebot.application.flows.states.plan_review import _APPROVE_TOKENS

    response = prompt.strip().lower()
    # Merge onto the session's own extra rather than replacing it with the caller's: a caller
    # that omits the kwarg must not erase every other key.
    extra_out = without_gate({**session.context.extra, **(extra or {})})

    # An empty answer is deliberately NOT approval: these gates guard untrusted input and
    # stated constraints, and silence is not consent.
    approved = response in _APPROVE_TOKENS
    if gate == TOOL_APPROVAL:
        # ADR-013: "yes" becomes a single-use grant for the exact call the step paused on,
        # which the re-run step then consumes; "always" also allowlists a first-time egress host.
        from weebot.application.services.session_cost import BUDGET_TOOL_NAME
        from weebot.application.services.tool_approval import record_flow_reply

        pending = session.context.get("_tool_approval_pending") or {}
        approved = record_flow_reply(session.id, pending, prompt, approve_tokens=_APPROVE_TOKENS)
        extra_out["_tool_approval_pending"] = None
        if not approved and pending.get("tool_name") == BUDGET_TOOL_NAME:
            extra_out = with_refusal(extra_out)
    if approved:
        logger.info("User approved the %s gate — resuming execution", gate)
        # Clear the marker and fall through to the ordinary resume logic rather than returning
        # ExecutingState here. Approval means "carry on as before", and the branches there
        # already know what "as before" is -- they check that a plan exists and is incomplete
        # first. Short-circuiting would resume execution for a session with no plan to execute.
        return None, _with_extra(session, extra_out)

    logger.info(
        "User did not approve the %s gate (%r) — re-planning with their instruction",
        gate,
        prompt[:80],
    )
    extra_out["_intent_reviewed"] = False
    extra_out["_plan_modification_request"] = prompt
    updated = _with_extra(session, extra_out)
    # The plan that tripped the gate is being discarded, so the per-step acks recorded against
    # it must not survive into its replacement. Step ids are positional (`step-N`, planner.py),
    # so a re-planned step-3 would inherit the old step-3's ack and skip the very gate the user
    # just refused.
    from weebot.application.flows.states._execution_gates import clear_constraint_acks

    updated = clear_constraint_acks(updated)
    # Declining must not disarm the mail gate either. The fetched message is still in the
    # transcript and is about to be handed to the planner, so whatever the new plan does with
    # it has to be gated again. The gate cleared this flag before pausing, which is right for
    # approval and wrong for a refusal.
    if gate == INBOUND_MAIL:
        updated = updated.set_fact("atomic_mail_inbound_pending", True)
    # RUNNING: the run loop breaks on WAITING, so PlanningState while still WAITING would
    # re-plan once and then halt, and the user would get a new plan and silence.
    return PlanningState(), updated.set_status(SessionStatus.RUNNING)


def _resume_with_plan_state(session: Session, prompt: str) -> tuple[FlowState, Session]:
    """No gate is pending: resume the plan as it stands, or plan (answering a pre-plan question)."""
    last_plan = session.get_last_plan()

    if last_plan is not None and not last_plan.is_complete():
        logger.info("Resuming session %s with existing plan", session.id)
        if session.status == SessionStatus.WAITING:
            session = session.set_status(SessionStatus.RUNNING)
        return ExecutingState(), session

    if session.status == SessionStatus.WAITING and last_plan is not None:
        logger.info("Session %s was waiting, resuming execution", session.id)
        session = session.set_status(SessionStatus.RUNNING)
        return ExecutingState(), session

    # WAITING with no plan: the answer to a pre-plan question (intent
    # review). Still WAITING, the run loop breaks right after planning.
    # The answer alone is not the task, so it is kept for PlanningState to
    # plan together with the original task (with_clarification). TaskRunner sets
    # RUNNING before the flow starts, so the asked question is read from the
    # events, not from the status.
    if session.status == SessionStatus.WAITING:
        session = session.set_status(SessionStatus.RUNNING)
    asked = any(getattr(e, "type", "") == "wait_for_user" for e in session.events)
    if prompt.strip() and asked and prompt.strip() != (session.context.original_task or ""):
        session = _with_extra(
            session, {**session.context.extra, "_clarification_answer": prompt}
        )
    return PlanningState(), session


class FlowRouter:
    """Resolves the initial flow state based on session context and plan status."""

    @staticmethod
    def resolve_initial_state(
        session: Session, prompt: str, extra: dict | None = None
    ) -> tuple[FlowState, Session]:
        """Determine the initial flow state for a session.

        The session's pending gate (``pending_gate``; legacy flags are read too) decides how the
        reply is routed:

        - product clarification: back into ProductGateState with the user's clarification;
        - plan approval: approve, change the plan, or (an empty reply) ask again;
        - a user gate (mail, constraint, tool approval): approve and carry on, or re-plan;
        - no gate: resume an incomplete plan, or a WAITING session with a plan, else plan.

        Returns:
            (FlowState, Session) — the state to transition to, and the
            (possibly mutated) session with the pending gate cleared.
        """
        gate = pending_gate(session.context.extra)
        if gate == PRODUCT_CLARIFICATION:
            return _resume_product_gate(session, prompt)
        if gate == PLAN_APPROVAL:
            return _resume_plan_review(session, prompt)
        if gate:
            routed, session = _answer_user_gate(session, gate, prompt, extra)
            if routed is not None:
                return routed, session
        return _resume_with_plan_state(session, prompt)

    @staticmethod
    async def record_misalignment(session: Session, prompt: str, journal: Any = None) -> None:
        """Record a user correction in the misalignment journal (best-effort)."""
        if journal is None:
            return
        try:
            from weebot.core.background_tasks import get_background_tasks
            from weebot.domain.models.misalignment_entry import MisalignmentEntry

            get_background_tasks().spawn(
                journal.record(
                    MisalignmentEntry(
                        session_id=session.id,
                        project_path=project_key(session.context.get("working_dir")),
                        symptom="user_correction",
                        correction_text=prompt[:500],
                    )
                ),
                name="misalignment-journal",
            )
        except ImportError:
            pass
