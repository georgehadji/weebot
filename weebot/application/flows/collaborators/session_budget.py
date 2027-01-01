"""The flow's hard cost limit: ask, pause, or stop (plan 2.4, decision D6).

Extracted from ``PlanActFlow`` so the flow keeps one line per concern. The pure part
(allow, ask or stop?) is ``domain.models.session_budget``; this module is the effectful
shell around it: it asks through the ADR-013 channel and tells the flow what to do.
"""

from __future__ import annotations

from typing import Any

from weebot.application.ports.approval_port import ApprovalOutcome, ToolCallApproval
from weebot.application.services.session_cost import (
    BUDGET_EXCEEDED,
    ask_to_continue,
    budget_prompt,
)
from weebot.application.termination.base import TerminationContext
from weebot.domain.models.event import ToolApprovalEvent, WaitForUserEvent
from weebot.domain.models.session_budget import (
    BudgetDecision,
    budget_state,
    decide_budget,
    with_grant,
)


async def budget_gate(flow: Any) -> tuple[str, str]:
    """``("ok" | "wait" | "stop", reason)`` for *flow* (needs ``_cost_meter`` set).

    At the limit a yes grants one more increment; a pending answer pauses the flow
    (resumable, the request is left on ``flow._pending_budget_request``); a no, now or
    earlier, or no one to ask, ends it as ``BUDGET_EXCEEDED``.
    """
    meter = flow._cost_meter
    hard = meter.hard_usd if flow._cost_hard_override is None else flow._cost_hard_override
    session_id = flow._session.id
    state = budget_state(flow._session.context.extra)
    allowance = state.allowance(hard)
    meter.set_allowance(session_id, allowance)  # the cascade stops at this number mid-step
    total = meter.total(session_id) if hard > 0 else 0.0
    decision = decide_budget(total, hard, state)
    if decision is BudgetDecision.ALLOW:
        return "ok", ""
    if decision is BudgetDecision.STOP:
        return "stop", f"{BUDGET_EXCEEDED}: refused by the user"
    outcome, request = await ask_to_continue(session_id, total, allowance)
    if outcome is ApprovalOutcome.APPROVED:
        # Kept with the session: a resume builds a new flow.
        context = flow._session.context
        granted = context.model_copy(update={"extra": with_grant(context.extra)})
        flow._session = flow._session.model_copy(update={"context": granted})
        flow._log.info("cost limit $%.2f approved for one more increment", allowance)
        return "ok", ""
    if outcome is ApprovalOutcome.PENDING:
        flow._pending_budget_request = request
        return "wait", budget_prompt(session_id, total, allowance)
    return "stop", f"{BUDGET_EXCEEDED}: refused at ${total:.2f} (limit ${allowance:.2f})"


def pause_events(
    request: ToolCallApproval, prompt: str
) -> tuple[ToolApprovalEvent, WaitForUserEvent]:
    """The two events a paused flow emits: the approval card, then the question."""
    return (
        ToolApprovalEvent(
            tool_name=request.tool_name,
            arguments=request.arguments,
            risk_level=request.guard,
            reason=request.reason,
            prompt=prompt,
            fingerprint=request.fingerprint,
        ),
        WaitForUserEvent(question=prompt),
    )


async def enforce_budget(flow: Any) -> list[Any] | None:
    """Apply the gate to *flow*: events to yield and stop on a pause, else None.

    ``stop`` moves the flow to ``CompletedState`` with the BUDGET_EXCEEDED reason;
    ``wait`` marks the session WAITING (resumable) and returns the approval card and
    question for the flow to yield.
    """
    from weebot.application.services.tool_approval import mark_tool_approval_pending
    from weebot.domain.models.session import SessionStatus

    gate, why = await budget_gate(flow)
    if gate == "wait":
        approval, question = pause_events(flow._pending_budget_request, why)
        # Record what a "yes" approves, or the reply grants nothing and the gate asks forever.
        flow._session = mark_tool_approval_pending(flow._session, approval)
        flow._session = flow._session.set_status(SessionStatus.WAITING)
        await flow._emit(approval)
        return [approval, question]
    if gate == "stop":
        from weebot.application.flows.states.completed import CompletedState

        flow._log.info("Termination condition met: %s", why)
        flow._end_run_span()
        flow.set_state(CompletedState(termination_reason=why))
    return None


def enforce_termination(flow: Any, iteration: int) -> None:
    """Run the flow's composable termination conditions; on a hit, finish via CompletedState.

    Moved out of ``PlanActFlow.run`` unchanged (it is the same family as the cost
    gate above: decide to stop, then hand the flow to its terminal state).
    """
    import time as _term_time

    ctx = TerminationContext(
        iteration=iteration,
        total_tokens=flow.token_usage.get("total_tokens", 0),
        elapsed_seconds=_term_time.monotonic() - flow._flow_started_at,
    )
    for condition in flow._termination_conditions:
        result = condition.check(ctx)
        if result.should_terminate:
            from weebot.application.flows.states.completed import CompletedState

            flow._log.info("Termination condition met: %s", result.reason)
            flow._end_run_span()
            # Run CompletedState this pass; it sets the terminal status, so the loop
            # ends after it.
            flow.set_state(
                CompletedState(termination_reason=result.reason, goal_met=result.goal_met)
            )
            break
