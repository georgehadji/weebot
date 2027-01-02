"""Completed state for Plan-Act flow."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING
from collections.abc import AsyncGenerator

if TYPE_CHECKING:
    from weebot.application.flows.plan_act_flow import PlanActFlow
from weebot.application.agents.executor._session_scope import get_session_scope
from weebot.application.flows.states._dead_end import fail_run
from weebot.application.flows.states._step_outcome import set_replans
from weebot.application.flows.states.base import (
    AgentStatus,
    FlowState,
    StateId,
    register_state,
    task_text,
)
from weebot.domain.models.event import AgentEvent, DoneEvent, ErrorEvent, PlanEvent
from weebot.domain.models.plan import PlanOutcome, PlanStatus, StepStatus
from weebot.domain.models.session import SessionStatus
from weebot.domain.models.event import ProductDecisionEvent
from datetime import UTC

logger = logging.getLogger(__name__)


def _background():
    """The owner for this state's post-completion work.

    Imported lazily so `completed.py` keeps its current import cost and the
    services package is not pulled in by anything that merely imports the flow
    states.
    """
    from weebot.application.services.background_tasks import get_background_tasks

    return get_background_tasks()


async def _run_retention_review(
    agent, session_id, session_summary, trust_report, error_count, tool_count
) -> None:
    """Run RetentionAgent as a background task — never blocks completion."""
    review = await agent.review(session_id, session_summary, trust_report, error_count, tool_count)
    logger.info(
        "RetentionReview %s: %s — %s", session_id, review.verdict.value, review.reasoning[:120]
    )


async def _run_skill_gap_processing(gaps: list[dict], session_id: str, idea_gate=None) -> None:
    """Submit skill-gap signals as IdeaContracts through the IdeaGate (Phase 2).

    Background task — never blocks CompletedState.  Runs after the flow
    yields DoneEvent so the user sees an immediate response.
    """
    from weebot.config.feature_flags import SKILL_GAP_TRIGGER_ENABLED

    if not SKILL_GAP_TRIGGER_ENABLED or not gaps or idea_gate is None:
        return
    try:
        from weebot.domain.models.idea_contract import IdeaContract, IdeaSource

        contracts = [
            IdeaContract(
                title=f"Skill gap: {g['step'][:60]}",
                prompt=(
                    f"Create a reusable skill for tasks of type: {g['step']}\n"
                    f"(No useful skill was found; best retrieval score: {g['score']:.3f})"
                ),
                source=IdeaSource.OPPORTUNITY_PROPOSAL,
                source_ref=session_id,
                evidence=[f"retrieval_miss score={g['score']:.3f}"],
                heat_score=max(0.0, min(1.0, 1.0 - g["score"])),
                estimated_effort="low",
                dreamer_session_id=session_id,
            )
            for g in gaps
        ]

        # The container's "idea_gate", passed in through the flow (W5.3). It
        # gives each reviewer its intended role tier -- intent review on the
        # critic model, main review on the verifier model.
        approved = await idea_gate.process(contracts)
        if approved:
            logger.info(
                "Phase 2: %d/%d skill-gap contracts approved for session %s",
                len(approved),
                len(contracts),
                session_id[:8],
            )
        else:
            logger.debug(
                "Phase 2: %d skill-gap contracts processed, none approved (session %s)",
                len(contracts),
                session_id[:8],
            )
    except Exception:
        logger.debug("Phase 2 skill-gap background processing failed", exc_info=True)



_DREAM_SCAN_MARKER = Path.home() / ".weebot" / "dream_scan_last"
_DREAM_SCAN_INTERVAL_S = 6 * 3600


def _dream_scan_due(now: float | None = None) -> bool:
    """True at most once per interval, across processes (a marker file's mtime)."""
    now = time.time() if now is None else now
    try:
        if now - _DREAM_SCAN_MARKER.stat().st_mtime < _DREAM_SCAN_INTERVAL_S:
            return False
    except OSError:
        logger.debug("No dream-scan marker yet: the scan is due")
    try:
        _DREAM_SCAN_MARKER.parent.mkdir(parents=True, exist_ok=True)
        _DREAM_SCAN_MARKER.touch()
        os.utime(_DREAM_SCAN_MARKER, (now, now))
    except OSError:
        logger.debug("Could not write the dream-scan marker", exc_info=True)
    return True

async def _run_dream_scan(dreamer=None, event_store=None, idea_gate=None) -> None:
    """Run DreamerAgent + IdeaGate as background task after completion.

    The collaborators come from the flow. Each used to be fetched from a new
    Container() built on every completion (W5.3, F28).
    """
    if dreamer is None or event_store is None:
        return
    try:

        failed_events = await event_store.query_recent_events(event_type="error", limit=30)
        contracts = await dreamer.dream(
            opportunity_proposals=[],
            failed_step_events=failed_events,
            audit_violations=[],
            session_id="post_completion_scan",
        )
        if contracts and idea_gate is not None:
            # The container's gate, with the critic and verifier role tiers --
            # see _run_skill_gap_processing above.
            approved = await idea_gate.process(contracts)

            high_heat = [a for a in approved if a.heat_score >= 0.8]
            if high_heat:
                logger.info(
                    "Dream scan found %d approved ideas (%d high-heat) — run 'dream build <id>' to execute",
                    len(approved),
                    len(high_heat),
                )
            else:
                logger.debug(
                    "Dream scan: %d contracts, %d approved, none auto-executable",
                    len(contracts),
                    len(approved),
                )
    except Exception:
        logger.debug("Dream scan background task failed", exc_info=True)


@register_state(StateId.COMPLETED)
class CompletedState(FlowState):
    """Final state marking the end of the Plan-Act flow."""

    status = AgentStatus.COMPLETED

    def __init__(self, termination_reason: str = "", goal_met: bool = False) -> None:
        self._termination_reason = termination_reason
        # The stop meant the goal was reached (a text match), not that a limit was hit.
        self._goal_met = goal_met

    async def execute(self, context: PlanActFlow, prompt: str) -> AsyncGenerator[AgentEvent, None]:

        if self._termination_reason:
            logger.info("Flow terminated: %s", self._termination_reason)

        # Computed before the plan is stamped, because the stamp depends on it.
        # `Plan.is_complete()` is `all(is_done())` and `is_done()` counts
        # FAILED, so "we stopped" and "it worked" were the same predicate here.
        failed_steps = context._plan.failed_steps() if context._plan else []
        # An unverified or never-run step is not success either (R06, owner decision D-R1).
        outcome = context._plan.outcome() if context._plan else PlanOutcome.SUCCEEDED
        # A stop (budget, termination condition) before any plan existed is not a success
        # either: nothing ran. Without a stop reason, no plan is a run that needed none.
        stopped = bool(self._termination_reason) and not self._goal_met
        stopped_early = context._plan is None and stopped
        if stopped_early:
            outcome = PlanOutcome.FAILED
        match outcome:
            case PlanOutcome.SUCCEEDED:
                terminal_plan_status, terminal, done_status = (
                    PlanStatus.COMPLETED, SessionStatus.COMPLETED, "completed"
                )
            case PlanOutcome.FAILED | PlanOutcome.INCOMPLETE:
                terminal_plan_status, terminal, done_status = (
                    PlanStatus.FAILED, SessionStatus.FAILED, "failed"
                )

        if context._plan:
            context._plan = context._plan.model_copy(update={"status": terminal_plan_status})

            # ── AWM: induce workflow template from completed session ────
            if context._llm is not None and context._session is not None:
                try:
                    awm = context._get_awm()
                    if awm is not None:
                        template = await awm.induce(context._session, plan=context._plan)
                        if template is not None:
                            await awm.store(template)
                            logger.info(
                                "AWM: induced and stored workflow '%s' (%d steps) from session %s",
                                template.task_summary,
                                len(template.generalized_steps),
                                context._session.id[:8],
                            )
                except Exception as exc:
                    logger.debug("AWM: workflow induction skipped: %s", exc)
            plan_dump = context._plan.model_dump()
            # Emit and yield the SAME event object so event bus consumers
            # and flow callers see identical event IDs / timestamps.
            completed = PlanEvent(status=terminal_plan_status, plan=plan_dump)
            await context._emit(completed)
            yield completed

            # ── Save completed plan as template for reuse ────
            # Gated: see PLAN_TEMPLATE_CACHE_ENABLED in config/feature_flags.py.
            # `is_enabled` reads the flags module at call time, so a test can
            # set the attribute rather than reload the module.
            from weebot.config.feature_flags import is_enabled as _flag_enabled

            if (
                _flag_enabled("PLAN_TEMPLATE_CACHE_ENABLED")
                and context._plan
                # Only a plan that worked is worth copying: a template with a failed
                # step would steer the next similar task into the same failure.
                and context._plan.is_successful()
                and getattr(context, "_state_repo", None) is not None
            ):
                try:
                    from weebot.domain.services.plan_template_cache import compute_task_hash
                    from weebot.domain.models.plan_template import PlanTemplate
                    import json as _json

                    # Compute success score from step completion ratio.
                    #
                    # This counted `s.is_done()`, and `Step.is_done()` is
                    # `COMPLETED or FAILED` — so a plan in which every step
                    # failed scored **1.0** and was stored as a template for
                    # reuse. The failure was not merely reported as a success,
                    # it was learned from as one and would be preferentially
                    # retrieved for the next similar task.
                    total_steps = len(context._plan.steps)
                    succeeded_steps = sum(
                        1 for s in context._plan.steps if s.status == StepStatus.COMPLETED
                    )
                    score = round(succeeded_steps / total_steps, 2) if total_steps > 0 else 0.5

                    # `prompt` is "" here — CompletedState is never a run's
                    # first state — so this keyed every template it ever tried
                    # to write on `compute_task_hash("")`, with an empty
                    # description for the Jaccard fallback to match on. (D74.)
                    _task = task_text(context, prompt)
                    _hash = compute_task_hash(_task)
                    template = PlanTemplate(
                        # One template per task: the id is the task hash, so a re-run
                        # updates the row instead of adding a duplicate.
                        template_id=_hash,
                        task_hash=_hash,
                        task_description=_task[:500],
                        plan_json=_json.dumps(context._plan.model_dump(), default=str),
                        success_score=score,
                    )
                    # One positional argument where the repository declares
                    # four. Every call raised TypeError into the handler below,
                    # which logged it at DEBUG — so the plan_templates table has
                    # never held a row. (D75.)
                    from weebot.application.ports.state_roles_port import (
                        PlanTemplateWriter,
                        as_role,
                    )

                    writer = as_role(context._state_repo, PlanTemplateWriter)
                    if writer is not None:  # a repository without the role keeps none
                        await writer.save_plan_template(
                            template.template_id,
                            template.task_hash,
                            template.task_description,
                            template.plan_json,
                            template.success_score,
                        )
                        logger.info(
                            "Saved plan template (hash=%s, score=%.2f) for session %s",
                            template.task_hash,
                            score,
                            context._session.id[:8],
                        )
                except Exception as exc:
                    # WARNING, not DEBUG. A save that cannot happen is worth
                    # one line in a normal log; at DEBUG this hid a TypeError
                    # on every completed run for the life of the feature.
                    logger.warning("Plan template save failed: %s", exc, exc_info=True)

        # A plan that ran out of runnable steps is not the same as one that
        # worked. `Plan.is_complete()` is `all(is_done())` and `is_done()`
        # counts FAILED, so every terminal plan reached here reporting success
        # — including one where nothing succeeded at all.
        #
        # `PlanStatus` has no failure member (created/updated/running/
        # completed), so the plan object above cannot say this; `SessionStatus`
        # can, and both the API and the web UI already understand `failed`.
        failed = failed_steps
        if failed:
            logger.warning(
                "Session %s finished with %d failed step(s): %s",
                context._session.id,
                len(failed),
                ", ".join(s.id for s in failed[:5]),
            )
        # The run is over, however it ended: the next task in this session starts its
        # own count of replans without progress.
        set_replans(context, 0)
        if outcome is PlanOutcome.INCOMPLETE:
            reason = "The run ended with steps not done: " + "; ".join(
                f"{s.id} ({s.status.value}): {s.description[:80]}"
                for s in context._plan.unfinished_steps()[:5]
            )
            logger.warning("Session %s: %s", context._session.id, reason)
            if stopped:
                # The cap is the cause: name it, and keep it as the session's failure reason.
                yield await fail_run(
                    context, f"Stopped ({self._termination_reason}). {reason}", "TERMINATED"
                )
            else:
                yield ErrorEvent(error=reason)
        elif stopped_early:
            # Marks the session FAILED with the reason and emits the error.
            yield await fail_run(
                context, f"Stopped before a plan existed: {self._termination_reason}", "TERMINATED"
            )
        context._session = context._session.set_status(terminal)
        if context._state_repo:
            await context._state_repo.save_session(context._session)
        context._step_execution_counts.clear()  # Reset for next run
        # This session is finished, so its in-memory security caches can go (WB-03).
        # They used to be module-level and only ever grew. Safe because the flags are
        # rows in the event store and _hydrate_session_state replays them if the
        # session runs again; a TTL would not be safe, which is why there is none.
        get_session_scope().close(context._session.id)
        from weebot.application.services.tool_approval import denial_breaker

        denial_breaker().forget_session(context._session.id)
        from weebot.application.services.paused_steps import paused_steps

        paused_steps().forget_session(context._session.id)
        yield DoneEvent(status=done_status)
        if stopped_early:
            return  # nothing ran: no trajectory to score, no stamp, nothing to learn from

        # --- CQRS: score the trajectory if mediator is available ---
        if context._mediator:
            from weebot.application.cqrs.commands.trajectory_commands import ScoreTrajectoryCommand

            try:
                await context._mediator.send(
                    ScoreTrajectoryCommand(session_id=context._session.id, harness="direct_chat")
                )
            except Exception as exc:
                logger.warning(
                    "Trajectory scoring failed for session %s: %s", context._session.id, exc
                )

        # ── SessionStamp emission (Hallmark-inspired) ──────────────────
        try:
            from datetime import datetime
            from weebot.domain.models.stamp import SessionStamp, VerificationScores
            from weebot.application.services.plan_history import PlanHistory

            # Collect verification scores + gate failures from session context
            extra = getattr(context._session.context, "extra", {}) or {}
            scores_raw = extra.get("verification_scores", {})
            gate_failures = extra.get("gate_failures", [])
            # `verifying.py` has always computed this and written it here, and
            # nothing read it — `SessionStamp` forbids extra keys and had no
            # field for it, so a NOT_RUN marker could not reach the stamp even
            # if a consumer wanted it. An empty `gate_failures` means "no gate
            # failed", which is also what a gate that never ran produces.
            verification_status = str(extra.get("verification_status", "") or "")

            verif_scores = (
                VerificationScores(
                    correctness=scores_raw.get("correctness", 3),
                    completeness=scores_raw.get("completeness", 3),
                    specificity=scores_raw.get("specificity", 3),
                    restraint=scores_raw.get("restraint", 3),
                )
                if scores_raw
                else None
            )

            # Count tool calls and errors from session events
            from weebot.domain.models.event import ToolEvent

            tool_count = sum(1 for e in context._session.events if isinstance(e, ToolEvent))
            error_count = sum(1 for e in context._session.events if isinstance(e, ErrorEvent))

            # Build fingerprint from plan
            fingerprint = ""
            if context._plan:
                fingerprint = PlanHistory.plan_fingerprint(context._plan)

            stamp = SessionStamp(
                flow_type="PlanActFlow",
                model_used=context._model or getattr(context._summary_executor, "_model", "") or "",
                plan_fingerprint=fingerprint,
                verification=verif_scores,
                gate_failures=gate_failures,
                verification_status=verification_status,
                verification_commands=list(extra.get("verification_commands", [])),
                tool_calls=tool_count,
                errors=error_count,
                duration_ms=0,
                completed_at=datetime.now(UTC).isoformat(),
            )

            # Store stamp on session context
            context._session = context._session.model_copy(
                update={
                    "context": context._session.context.model_copy(
                        update={"stamp": stamp.model_dump()}
                    )
                }
            )
            logger.debug(
                "SessionStamp emitted for %s: %s", context._session.id, stamp.plan_fingerprint
            )
        except Exception:
            logger.debug("SessionStamp emission failed — non-blocking", exc_info=True)

        import time as _time

        _total_elapsed = _time.monotonic() - context._flow_started_at
        logger.info(
            "PlanActFlow completed for session %s in %.1fs", context._session.id, _total_elapsed
        )

        # ── Collect extra dict for RetentionReview + ProductContext ──
        _extra: dict = {}
        if hasattr(context._session.context, "extra"):
            _extra = context._session.context.extra.copy() or {}

        # A TrustReport block used to sit here, guarded on
        # context._trust_report_service -- a config field nothing ever
        # assigned, so it never ran. The service, its port and its domain
        # model were deleted with it in phase 2.3.

        # ── ProductDecisionEvent (product-mode Principle 7) ─────────────
        from weebot.config.feature_flags import PRODUCT_DECISION_LOG_ENABLED

        if PRODUCT_DECISION_LOG_ENABLED:
            _pc = _extra.get("product_context")
            if _pc:
                try:
                    _decision = ProductDecisionEvent(
                        title=f"Session {context._session.id[:8]}: {str(_pc.get('problem', 'unknown'))[:80]}",
                        problem=str(_pc.get("problem", "")),
                        why_now=str(_pc.get("why_now", "")),
                        choice=context._plan.title if context._plan else "unknown",
                        rationale=(
                            context._plan.message[:300]
                            if context._plan and context._plan.message
                            else ""
                        ),
                        reversibility=str(_pc.get("reversibility", "two-way")),
                        success_metric=str(_pc.get("success_metric", "")),
                        session_id=context._session.id,
                    )
                    await context._emit(_decision)
                    logger.info(
                        "ProductDecisionEvent emitted for session %s (reversibility: %s)",
                        context._session.id[:8],
                        _decision.reversibility,
                    )
                except Exception:
                    logger.debug(
                        "ProductDecisionEvent emission failed — non-blocking", exc_info=True
                    )

        # ── RetentionReview (Enhancement 5 — background, non-blocking) ──
        if getattr(context, "_retention_agent", None) is not None:
            _plan_for_retention = context._plan
            # Counts from events
            _tool_count_ret = sum(
                1 for e in context._session.events if getattr(e, "type", "") == "tool"
            )
            _error_count_ret = sum(
                1 for e in context._session.events if getattr(e, "type", "") == "error"
            )
            _session_summary = (
                f"{_plan_for_retention.title}: "
                + ", ".join(s.description for s in _plan_for_retention.steps[:5])
                if _plan_for_retention
                else "unknown"
            )
            # Owned, not orphaned. A bare `ensure_future` here is cancelled at
            # `asyncio.run()` teardown, so in the CLI this work never ran at
            # all — the Container and LLM adapters below were built and thrown
            # away — and any exception surfaced from the loop's default handler
            # instead of this module's logger. See BackgroundTasks.
            _background().spawn(
                _run_retention_review(
                    agent=context._retention_agent,
                    session_id=context._session.id,
                    session_summary=_session_summary,
                    # No trust report exists to pass: see the note above.
                    trust_report=None,
                    error_count=_error_count_ret,
                    tool_count=_tool_count_ret,
                ),
                name=f"retention-review:{context._session.id[:8]}",
            )

        # ── Episodic summary of a successful run (WEEBOT_EPISODIC_SUMMARIES) ──
        if getattr(context, "_summary_repo", None) is not None and context._plan is not None:
            from weebot.application.services.episodic_summaries import save_session_summary

            _background().spawn(
                save_session_summary(
                    context._summary_repo,
                    context._session.id,
                    task_text(context, prompt),
                    context._plan,
                ),
                name=f"episodic-summary:{context._session.id[:8]}",
            )

        # ── Strategy for other kinds of task (WEEBOT_STRATEGY_TRANSFER) ──
        if getattr(context, "_strategy_transfer", None) is not None:
            _background().spawn(
                context._strategy_transfer.record_success(
                    task_text(context, prompt), context._plan
                ),
                name=f"strategy:{context._session.id[:8]}",
            )

        # ── Phase 2: skill-gap processing (background, flag-gated) ────
        _gaps = list(getattr(context, "step_skill_gaps", []) or []) + list(
            getattr(getattr(context, "_summary_executor", None), "_skill_gaps", []) or []
        )
        if _gaps:
            _background().spawn(
                _run_skill_gap_processing(
                    list(_gaps), context._session.id, idea_gate=context._idea_gate
                ),
                name=f"skill-gaps:{context._session.id[:8]}",
            )

        # ── Dream scan background (Enhancement 8) ─────────────────────
        # It reads recent errors across all sessions, so once per interval is
        # enough; per completion it cost a one-shot `flow run` a 10 s drain.
        if _dream_scan_due():
            _background().spawn(
                _run_dream_scan(
                    dreamer=context._dreamer_agent,
                    event_store=context._event_store,
                    idea_gate=context._idea_gate,
                ),
                name="dream-scan",
            )

        # ── Hook: post_complete ────────────────────────────────────
        if getattr(context, "_hooks", None) is not None:
            from weebot.application.services.plan_history import PlanHistory

            _fp = PlanHistory.plan_fingerprint(context._plan) if context._plan else ""
            _tool_count = sum(
                1 for e in context._session.events if getattr(e, "type", "") == "tool"
            )
            _error_count = sum(
                1 for e in context._session.events if getattr(e, "type", "") == "error"
            )
            await context._hooks.execute_hooks(
                "post_complete",
                {
                    "session_id": context._session.id,
                    "plan": context._plan,
                    "tool_count": _tool_count,
                    "error_count": _error_count,
                    "total_elapsed_ms": _total_elapsed * 1000,
                    "plan_fingerprint": _fp,
                },
            )

        # Reset to IDLE for potential future runs in same session object
        # but the run loop in PlanActFlow will pick this up.
