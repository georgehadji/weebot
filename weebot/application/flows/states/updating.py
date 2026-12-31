"""Updating state for Plan-Act flow."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from collections.abc import AsyncGenerator

if TYPE_CHECKING:
    from weebot.application.flows.plan_act_flow import PlanActFlow
from weebot.application.flows.states._dead_end import fail_run
from weebot.application.flows.states._execution_gates import clear_constraint_acks
from weebot.application.flows.states.base import (
    AgentStatus,
    FlowState,
    StateId,
    new_state,
    register_state,
    task_text,
)
from weebot.domain.models.event import AgentEvent, ErrorEvent, PlanEvent
from weebot.domain.models.plan import REPLACED_BY_PLAN_UPDATE, Plan, PlanStatus, StepStatus

logger = logging.getLogger(__name__)


def _leave_unhandled(plan: Plan, step, reason: str) -> Plan:
    """Mark a step FAILED when its plan update produced no revision.

    Both failure paths in this state need this and neither had it. Returning to
    ExecutingState with the plan untouched meant `Plan.get_next_step()` — which
    skips only COMPLETED and FAILED steps — handed back the very same step, so
    the flow re-ran it, failed the update again, and spun until
    `_max_step_repetitions` (3) tripped, paying for a plan-update model call on
    every pass. Measured: a step left RUNNING, UNVERIFIED or PENDING was
    re-selected; a step already FAILED was not.
    """
    if step is None or step.is_done():
        return plan
    return _settle(plan, step, StepStatus.FAILED, reason)


def _settle(plan: Plan, step, status: StepStatus, result: str) -> Plan:
    """Give *step* its final *status* in *plan*, putting it back if the revision dropped it.

    `Plan.merge` keeps only done and unverified steps from the old plan, so a step that was
    RUNNING is gone when the revision does not list it again. `update_step_status` does nothing
    for a missing id, which left that step out of the plan and the run free to report success.
    """
    same_id = [s for s in plan.steps if s.id == step.id]
    if any(s.description == step.description for s in same_id):
        return plan.update_step_status(step.id, status, result=result)
    # Gone, or the planner reused its id for a rewritten step that still has to run: settle a
    # copy of the original, under a fresh id when the id is taken so a later update by id cannot
    # reach both.
    settled = step.model_copy(update={"status": status, "result": result})
    if same_id:
        settled = settled.model_copy(update={"id": f"{step.id}~replaced"})
    steps = list(plan.steps)
    first_open = next((i for i, s in enumerate(steps) if not s.is_done()), len(steps))
    steps.insert(first_open, settled)
    return plan.model_copy(update={"steps": steps})


def _open_steps(plan: Plan, step) -> set[tuple[str, str]]:
    """(id, description) of the steps still to run, apart from *step* as it is now.

    A revision replaces a step only if it brings work that was not already queued. The
    planner takes ids from the LLM's JSON, which often reuses the ids of the steps it
    rewrites, so a new id is not the test; a new (id, description) pair is, and *step* is
    left out by that pair, so a rewrite that keeps its id still counts.
    """
    return {
        (s.id, s.description)
        for s in plan.steps
        if not s.is_done() and (s.id, s.description) != (step.id, step.description)
    }


@register_state(StateId.UPDATING)
class UpdatingState(FlowState):
    """Handles the updating of the execution plan after a step completes."""

    status = AgentStatus.UPDATING

    async def execute(self, context: PlanActFlow, prompt: str) -> AsyncGenerator[AgentEvent, None]:

        if context._plan is None:
            yield await fail_run(context, "No plan available during update", "NO_PLAN")
            return

        # Find the most recently completed, failed, running or unverified step. UNVERIFIED is
        # what the evidence gate leaves behind before it sends the flow here, so skipping it
        # aimed the update at an earlier, unrelated step (T16).
        last_step = next(
            (
                s
                for s in reversed(context._plan.steps)
                if s.status
                in (
                    StepStatus.COMPLETED,
                    StepStatus.FAILED,
                    StepStatus.RUNNING,
                    StepStatus.UNVERIFIED,
                )
            ),
            None,
        )

        if last_step is None:
            # If no steps have even started, we might be here due to an immediate failure
            # Try using the first step as context if available
            if context._plan.steps:
                last_step = context._plan.steps[0]
            else:
                yield await fail_run(context, "No steps found in plan for update", "NO_STEPS")
                return

        update_success = False
        open_before = _open_steps(context._plan, last_step)
        # --- Build failure context for planner ---
        failure_msg = ""
        if last_step.status == StepStatus.FAILED and last_step.result:
            failure_msg = f" | Failure: {str(last_step.result)[:500]}"
        # The step's own reason (failure, or why it was unverified) rides along when the step is
        # settled FAILED, so the report still says what went wrong.
        prior_msg = f" | Was: {str(last_step.result)[:500]}" if last_step.result else ""

        # ── Phase 7: Tree-of-Thoughts — generate best alternative approach ──
        _tot_alternative = ""
        if last_step.status == StepStatus.FAILED:
            try:
                from weebot.application.services.tree_of_thoughts_scorer import TreeOfThoughtsScorer

                tot = TreeOfThoughtsScorer(llm=context._llm)
                _tot_alternative = await tot.best_candidate(
                    step_description=last_step.description,
                    failure_context=str(last_step.result or ""),
                )
                if _tot_alternative and len(_tot_alternative) > 20:
                    logger.info("ToT generated alternative approach for step %s", last_step.id)
            except Exception as exc:
                logger.debug("ToT generation skipped: %s", exc)

        # --- CQRS: execute plan update through mediator ---
        if context._mediator:
            import time as _time

            _update_t0 = _time.monotonic()
            from weebot.application.cqrs.commands import UpdatePlanCommand
            from weebot.config.model_refs import MODEL_BUDGET

            # Inject ToT alternative into failure context if available
            _fc = str(last_step.result or "")
            if _tot_alternative:
                _fc = f"{_fc}\n\n[Suggested alternative approach: {_tot_alternative}]"

            _completed_steps = context._plan.get_completed_steps()
            _completed_summary = (
                (
                    "Already completed (DO NOT repeat): "
                    + "; ".join(f"[{s.id}] {s.description[:60]}" for s in _completed_steps)
                )
                if _completed_steps
                else ""
            )

            cmd_result = await context._mediator.send(
                UpdatePlanCommand(
                    session_id=context._session.id,
                    last_step_id=last_step.id,
                    failure_context=_fc,
                    reason=(
                        f"{_completed_summary}\n"
                        f"Step {last_step.id} {last_step.status.value}{failure_msg}. "
                        "Generate a NEW approach for the remaining work only. "
                        "Do NOT re-scaffold or re-install what is already done."
                    ),
                    model=context._model or MODEL_BUDGET,
                )
            )
            _update_elapsed = _time.monotonic() - _update_t0
            if not cmd_result.success:
                yield ErrorEvent(
                    error=f"Plan update rejected: {cmd_result.error}",
                    error_code="PLAN_UPDATE_REJECTED",
                )
                context._plan = _leave_unhandled(
                    context._plan,
                    last_step,
                    f"Plan update rejected: {cmd_result.error}",
                )
                context.set_state(new_state(StateId.EXECUTING))
                return

            logger.info("Plan updated in %.1fs", _update_elapsed)
            # Consume events from the mediator result.
            # Consume events via shared reconstructor.
            from weebot.application.cqrs.event_reconstructor import reconstruct_events

            for event in reconstruct_events(cmd_result.data.get("events", [])):
                await context._emit(event)
                yield event
                if isinstance(event, PlanEvent) and event.status == PlanStatus.UPDATED:
                    context._plan = Plan.model_validate(event.plan)
                    update_success = True
                    # Hook: post_plan_updated
                    if getattr(context, "_hooks", None) is not None:
                        await context._hooks.execute_hooks(
                            "post_plan_updated",
                            {
                                "session_id": context._session.id,
                                "plan": context._plan,
                                "step_count": len(context._plan.steps),
                                "elapsed_ms": _update_elapsed * 1000,
                                "reason": f"Step {last_step.id} {last_step.status.value}",
                            },
                        )

            # Also check for plan in result top-level
            if not update_success and cmd_result.data.get("plan"):
                context._plan = Plan.model_validate(cmd_result.data["plan"])
                update_success = True
        else:
            # Fallback: direct agent call
            import warnings

            warnings.warn(
                "UpdatingState: no mediator, using direct planner call. "
                "Pipeline behaviors (logging, validation, telemetry) will NOT fire.",
                DeprecationWarning,
                stacklevel=2,
            )
            # ── HyperAgents Enhancement 3: inject avoidance prompt ──
            from weebot.domain.services.plan_novelty import PlanNoveltyTracker

            tracker = PlanNoveltyTracker()
            plans = context._plan_history.get_all()  # snapshot history
            avoidance = tracker.avoidance_prompt(plans) if plans else ""

            fc = str(last_step.result or "")
            if avoidance:
                fc = f"{fc}\n{avoidance}"

            async for event in context._planner.update_plan(
                context._plan, last_step, failure_context=fc
            ):
                await context._emit(event)
                yield event
                if isinstance(event, PlanEvent) and event.status == PlanStatus.UPDATED:
                    context._plan = Plan.model_validate(event.plan)
                    update_success = True
                elif isinstance(event, ErrorEvent):
                    # NOT update_success. This branch used to set it True, so a
                    # planner that yielded nothing but an ErrorEvent left the
                    # failing step COMPLETED with result "Handled by plan
                    # update" and the plan byte-identical — a failed update
                    # laundered into a completed step, which every downstream
                    # verification then took at face value.
                    logger.warning(
                        "Plan update failed (%s); the step stays unhandled", event.error
                    )

        # A step is "handled" only if the update actually produced a revised
        # plan. Marking it COMPLETED regardless is what turned a failed update
        # into a completed step.
        if update_success:
            context._session = clear_constraint_acks(context._session)
            # UNVERIFIED too: left alone, a step that stays first in line is re-run, fails the
            # evidence gate again and brings the flow back here until the repetition cap.
            if last_step and last_step.status in (
                StepStatus.FAILED,
                StepStatus.RUNNING,
                StepStatus.UNVERIFIED,
            ):
                if _open_steps(context._plan, last_step) - open_before:
                    context._plan = _settle(
                        context._plan, last_step, StepStatus.COMPLETED, REPLACED_BY_PLAN_UPDATE
                    )
                else:
                    # A revision that adds no step replaced nothing. Calling the step
                    # "handled" let the run end SUCCEEDED with the failure papered over (T16).
                    logger.warning(
                        "Plan update added no step to replace %s (%s); marking it failed",
                        last_step.id,
                        last_step.status.value,
                    )
                    context._plan = _leave_unhandled(
                        context._plan,
                        last_step,
                        f"Plan update added no step to replace it{prior_msg}",
                    )
        else:
            logger.warning("Plan update did not produce a revised plan; step stays failed")
            context._plan = _leave_unhandled(
                context._plan,
                last_step,
                f"Plan update produced no revision{prior_msg}",
            )

        # ── Phase 2: Post-revision critique (reuses CritiquingState logic) ──
        if context._plan_critic is not None and context._plan is not None:
            try:
                from weebot.application.flows.states.base import ConfidentThresholds

                critique_context = {
                    "task": task_text(context, prompt),
                    "tools": (
                        [t.name for t in context._tools]
                        if hasattr(context._tools, "__iter__")
                        else []
                    ),
                }
                critique = await context._plan_critic.critique(context._plan, critique_context)
                if critique.overall_confidence < ConfidentThresholds.WARN_THRESHOLD:
                    context._plan_critique = critique
                    logger.info(
                        "Revised plan scored %.2f — critique injected as executor hint",
                        critique.overall_confidence,
                    )
                else:
                    context._plan_critique = None
            except Exception:
                # Timeout or critic failure — never block plan execution
                context._plan_critique = None

        context._snapshot_plan()
        context.set_state(new_state(StateId.EXECUTING))
