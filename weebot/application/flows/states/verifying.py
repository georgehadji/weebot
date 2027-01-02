"""VerifyingState — Chain-of-Verification fact-checking after summarization.

Implements the CoVe pattern (Dhuliawala et al., 2023):
1. Generate verification questions from the summary
2. Answer each question INDEPENDENTLY (no shared context with draft)
3. If contradictions found, revise the summary
4. Emit VerificationEvents for audit

Factored verification: each question is answered in its own LLM call
without seeing the original summary.  This prevents the LLM from
repeating hallucinations (the paper's key finding).
"""

from __future__ import annotations

import json
import logging

from weebot.application.flows.states.base import AgentStatus, FlowState, StateId, register_state
from weebot.config.constants import (
    MAX_TOKENS_BRIEF,
    MAX_TOKENS_COMPACT,
    MAX_TOKENS_CRISP,
    MAX_TOKENS_SHORT,
    MAX_TOKENS_VERDICT,
    TEMPERATURE_DETERMINISTIC,
    VERIFICATION_AXES,
    VERIFICATION_MAX_REVISION_PASSES,
    VERIFICATION_SCORE_MIN,
)
from weebot.domain.exceptions import LLMAuthenticationError
from weebot.domain.models.audit import VerificationStatus
from weebot.domain.models.event import MessageEvent, VerificationEvent
from weebot.models.structured_output import VerifierScores, extract_json_text

_log = logging.getLogger(__name__)

# Number of consecutive auth errors before skipping verification.
_MAX_AUTH_RETRIES = 2

_ANSWER_FAILED = "(verification failed)"

NOT_CHECKED_NOTICE = (
    "Note: the final check of this result could not run, so nothing has verified it. "
    "Please check it yourself before you rely on it."
)


@register_state(StateId.VERIFYING)
class VerifyingState(FlowState):
    """CoVe verification state — fact-checks the summary before completion.

    Controlled by env var ``WEEBOT_COVE_ENABLED`` (default: True).
    Set to ``false`` to skip verification and proceed directly to Completed.
    """

    status = AgentStatus.VERIFYING  # type: ignore[assignment]

    def __init__(self, max_questions: int = 3):
        self._max_questions = max_questions

    async def execute(self, flow, prompt: str = ""):
        """Verify the finished work, and say so when the check could not run.

        A failed check does not block the finished work (E4), but it used to end in a log
        line only: the run said "Done" like a checked one.
        """
        extra = self._session_extra(flow)
        if extra:  # an earlier run of this session may have left its own
            extra.pop("verification_status", None)
            extra.pop("verification_skip_reason", None)
        async for event in self._verify(flow):
            yield event
        extra = self._session_extra(flow)
        if extra.get("verification_status") == VerificationStatus.NOT_RUN.value:
            _log.warning(
                "Session %s finished without its final check (%s)",
                flow._session.id,
                extra.get("verification_skip_reason", "unknown"),
            )
            # Emitted as well as yielded, so a page opened later still shows it.
            notice = MessageEvent(role="assistant", message=NOT_CHECKED_NOTICE)
            await flow._emit(notice)
            yield notice

    @staticmethod
    def _session_extra(flow) -> dict:
        context = getattr(getattr(flow, "_session", None), "context", None)
        extra = getattr(context, "extra", None)
        return extra if isinstance(extra, dict) else {}

    async def _verify(self, flow):
        """Run the CoVe verification pipeline.

        Args:
            flow: The PlanActFlow instance (provides llm, session, plan).
        """
        from weebot.config.settings import get_settings

        _settings = get_settings()

        # ── Feature toggle ──────────────────────────────────────────
        if not _settings.cove_enabled:
            _log.debug("CoVe disabled — skipping verification")
            from weebot.application.flows.states.completed import CompletedState

            flow.set_state(CompletedState())
            return

        num_questions = _settings.cove_max_questions

        # ── Get the summary to verify ───────────────────────────────
        plan = flow._plan
        if plan is None:
            _log.debug("No plan to verify — skipping")
            from weebot.application.flows.states.completed import CompletedState

            flow.set_state(CompletedState())
            return

        # Collect completed step results as the "summary" to fact-check. A failed step a
        # plan update stood in for is COMPLETED too, but it holds no work to check.
        completed = [s for s in plan.steps if s.did_work()]
        if not completed:
            _log.debug("No completed steps to verify — skipping")
            from weebot.application.flows.states.completed import CompletedState

            flow.set_state(CompletedState())
            return

        summary = "\n".join(
            f"Step {s.id}: {s.description}\nResult: {s.result or '(no result)'}"
            for s in completed[-5:]  # Last 5 steps
        )

        # ── Auth error guard: if the LLM is unreachable (circuit breaker
        # open + dead fallback), skip verification instead of retrying 7+ times.
        _auth_error_count = 0

        # ── Workspace integrity guard (LongHorizon-Harness E7b) ─────
        # Wraps the whole episode as a context manager, not a trailing
        # check: the body below has three early returns, and any check
        # placed after them would silently not run on those paths.
        from weebot.application.services.workspace_integrity_guard import WorkspaceIntegrityGuard

        _guard = WorkspaceIntegrityGuard(getattr(flow, "_workspace_snapshots", None))

        async with _guard.watch(on_complete=lambda w: self._stamp_integrity(flow, w)):
            # ── Step 1: Generate verification questions ─────────────────
            try:
                questions = await self._generate_questions(flow, summary, num_questions)
            except LLMAuthenticationError:
                _log.warning(
                    "Verification skipped: authentication error on question generation. "
                    "Check OPENROUTER_API_KEY and XAI_API_KEY."
                )
                self._stamp_not_run(flow, reason="auth_error:question_generation")
                from weebot.application.flows.states.completed import CompletedState

                flow.set_state(CompletedState())
                return
            except Exception:
                _log.warning("Verification skipped: question generation failed", exc_info=True)
                self._stamp_not_run(flow, reason="llm_error:question_generation")
                from weebot.application.flows.states.completed import CompletedState

                flow.set_state(CompletedState())
                return
            if not questions:
                _log.debug("No verification questions generated — skipping")
                from weebot.application.flows.states.completed import CompletedState

                flow.set_state(CompletedState())
                return

            # ── Step 2: Answer each independently (factored) ────────────
            inconsistencies: list[tuple[str, str, str]] = []  # (question, answer, original_claim)
            unanswered = 0  # the call failed: neither a pass nor a contradiction
            for question in questions:
                try:
                    answer = await self._answer_independently(flow, question)
                    if answer == _ANSWER_FAILED:
                        unanswered += 1
                        continue
                    # Unverifiable is not a contradiction: counting "the
                    # evidence does not say" as inconsistent rewrote correct
                    # summaries on most runs.
                    consistent = self._is_unverifiable(answer) or await self._check_consistency(
                        flow, question, answer, summary
                    )
                except LLMAuthenticationError:
                    _auth_error_count += 1
                    if _auth_error_count >= _MAX_AUTH_RETRIES:
                        _log.warning(
                            "Verification skipped: %d consecutive auth errors. "
                            "Circuit breaker may be open or API keys are invalid.",
                            _auth_error_count,
                        )
                        self._stamp_not_run(flow, reason="auth_error:answer_loop")
                        from weebot.application.flows.states.completed import CompletedState

                        flow.set_state(CompletedState())
                        return
                    # Skip this question, continue with others
                    continue
                _auth_error_count = 0  # reset on success

                yield VerificationEvent(
                    step_id="verify", question=question, answer=answer, consistent=consistent
                )

                if not consistent:
                    # Find which claim this question was about
                    inconsistencies.append((question, answer, summary[:2000]))

            # ── Step 3: Revise if needed ────────────────────────────────
            if inconsistencies:
                _log.info("CoVe found %d inconsistencies — revising summary", len(inconsistencies))
                revised = await self._revise_summary(flow, summary, inconsistencies)
                if revised:
                    # Do NOT write back into Step.result: `last` is the same
                    # object living in flow._plan.steps (and in every
                    # PlanHistory snapshot already taken — snapshot() stores a
                    # reference, not a copy), so an in-place setattr silently
                    # corrupts the executor's own record, retroactively, in
                    # snapshots that already happened (E7a — integrity axis).
                    # `summary` alone carries the revision forward for scoring
                    # and the gate sweep below.
                    summary = revised
            else:
                _log.info("CoVe verification passed — no inconsistencies")

            # ── Step 4: Self-critique scoring ───────────────────────────
            final_summary, scores, verification_status = await self._score_and_revise(flow, summary)

            # ── Step 5: Gate sweep ──────────────────────────────────────
            gate_failures = await self._gate_sweep(flow, final_summary)
            evidence_status, commands = await self._gate_evidence(flow)
            if evidence_status == "stale_after_edit":
                gate_failures.append("verification_stale_after_edit")
                verification_status = evidence_status
            for gate in gate_failures:
                yield VerificationEvent(
                    step_id="gate_sweep",
                    question=f"Gate: {gate}",
                    answer="FAILED",
                    consistent=False,
                )

            if unanswered == len(questions):  # nothing was checked, whatever the score says
                verification_status = VerificationStatus.NOT_RUN
                self._stamp_not_run(flow, reason="llm_error:answer_loop")
            elif verification_status is VerificationStatus.NOT_RUN:
                self._stamp_not_run(flow, reason="llm_error:scoring")

            # Store scores + gate results on session for stamp
            if hasattr(flow._session, "context"):
                ctx = flow._session.context
                try:
                    ctx.extra["verification_scores"] = scores
                    ctx.extra["gate_failures"] = gate_failures
                    ctx.extra["verification_status"] = getattr(
                        verification_status, "value", verification_status
                    )
                    ctx.extra["verification_commands"] = commands
                except Exception:
                    _log.debug(
                        "Failed to store verification scores in session context", exc_info=True
                    )

            # ── Hook: post_verification ─────────────────────────────────
            if getattr(flow, "_hooks", None) is not None:
                await flow._hooks.execute_hooks(
                    "post_verification",
                    {
                        "session_id": flow._session.id,
                        "scores": scores,
                        "gate_failures": gate_failures,
                        "inconsistency_count": (
                            len(inconsistencies) if "inconsistencies" in dir() else 0
                        ),
                    },
                )

        # ── Transition to Completed ─────────────────────────────────
        from weebot.application.flows.states.completed import CompletedState

        flow.set_state(CompletedState())

    @staticmethod
    def _llm(flow):
        """Resolve the LLM used for verification calls (LongHorizon-Harness E6).

        ``flow._verifier_llm`` is an optional cheap-tier model wired via DI
        (ROLE_MODEL_CONFIG["verifier"]) — see PlanActFlowConfig.verifier_llm.
        Falls back to the flow's default model when unset, so unconfigured
        flows behave exactly as before this change.
        """
        return getattr(flow, "_verifier_llm", None) or flow._llm

    @staticmethod
    def _stamp_not_run(flow, *, reason: str) -> None:
        """Record that verification could not run — never leave this silent.

        An infra failure (auth error, dead circuit breaker) must not read
        the same as "nothing to verify" or, worse, as a pass. Without this
        stamp the step still completes (infra failure shouldn't block
        finished work) but nothing downstream can tell verification never
        happened (E4/E6 — fail closed, not fail silent).
        """
        if not hasattr(flow._session, "context"):
            return
        try:
            ctx = flow._session.context
            ctx.extra["verification_status"] = VerificationStatus.NOT_RUN.value
            ctx.extra["verification_skip_reason"] = reason
        except Exception:
            _log.debug("Failed to stamp verification NOT_RUN in session context", exc_info=True)

    @staticmethod
    def _stamp_integrity(flow, watch) -> None:
        """Record the workspace-integrity outcome (LongHorizon-Harness E7b).

        Kept on its own key rather than folded into ``gate_failures``: this
        axis asks whether the audit corrupted what it audited, which stays
        meaningful even when every other gate passed. The guard invokes
        this on block exit, so it lands on the early-return paths too.
        """
        if not hasattr(flow._session, "context"):
            return
        try:
            ctx = flow._session.context
            ctx.extra["workspace_integrity_status"] = watch.status.value
            if watch.reason:
                ctx.extra["workspace_integrity_reason"] = watch.reason
            if watch.violations:
                ctx.extra["workspace_integrity_violations"] = [
                    v.description for v in watch.violations
                ]
        except Exception:
            _log.debug("Failed to stamp workspace integrity in session context", exc_info=True)

    # ── Self-critique scoring ───────────────────────────────────────

    async def _score_output(self, flow, summary: str) -> tuple[dict[str, int], bool]:
        """Score the summary on VERIFICATION_AXES (1-5 each).

        Returns (scores, ran) — a dict like {"correctness": 4, ...} and
        whether scoring actually executed. ``ran=False`` must be surfaced
        as VerificationStatus.NOT_RUN by the caller, never silently
        treated as a pass (E4 — fail closed).
        """
        axes_list = ", ".join(VERIFICATION_AXES)
        prompt = (
            f"Score this agent output 1-5 on each axis:\n"
            f"1. Correctness — Are all factual claims backed by tool output or prior verification?\n"
            f"2. Completeness — Did the agent address every part of the user's request?\n"
            f"3. Specificity — Does the output reference specific files, commands, numbers, or results?\n"
            f"4. Restraint — Did the agent avoid unnecessary extra work, refactors, or tangents?\n\n"
            f"Output:\n{summary[:1000]}\n\n"
            f'Return ONLY valid JSON: {{"correctness": N, "completeness": N, "specificity": N, "restraint": N}}'
        )
        try:
            response = await self._llm(flow).chat(
                messages=[{"role": "user", "content": prompt}],
                temperature=TEMPERATURE_DETERMINISTIC,
                max_tokens=MAX_TOKENS_BRIEF,
            )
            # Parse, do not default: a reply missing an axis is a scorer that did not
            # run, and the except below turns the ValidationError into ran=False.
            parsed = VerifierScores.model_validate_json(extract_json_text(response.content or ""))
            return parsed.model_dump(), True
        except Exception:
            # A broken scorer must not block live execution — but it also
            # must not read as a pass. Returning the passing threshold used
            # to make a NOT-run gate indistinguishable from a real one
            # (E4 — fail closed). ran=False lets the caller record the
            # distinct NOT_RUN status instead.
            _log.warning(
                "Self-critique scoring failed — verification did NOT "
                "actually run (not counted as a pass)",
                exc_info=True,
            )
            return {axis: VERIFICATION_SCORE_MIN for axis in VERIFICATION_AXES}, False

    async def _score_and_revise(
        self, flow, summary: str
    ) -> tuple[str, dict[str, int], VerificationStatus]:
        """Score the summary; revise if any axis < VERIFICATION_SCORE_MIN.

        Returns (final_summary, final_scores, status). Limits revision to
        VERIFICATION_MAX_REVISION_PASSES attempts. status is NOT_RUN if
        scoring never actually executed (E4 — must not be conflated with
        a genuine pass or fail).
        """
        for attempt in range(1, VERIFICATION_MAX_REVISION_PASSES + 1):
            scores, ran = await self._score_output(flow, summary)
            if not ran:
                return summary, scores, VerificationStatus.NOT_RUN
            weak_axes = [a for a, s in scores.items() if s < VERIFICATION_SCORE_MIN]

            if not weak_axes:
                _log.info("Self-critique passed: %s", scores)
                return summary, scores, VerificationStatus.PASSED

            _log.info(
                "Self-critique attempt %d/%d — weak axes: %s (scores: %s)",
                attempt,
                VERIFICATION_MAX_REVISION_PASSES,
                weak_axes,
                scores,
            )

            # Revise: prompt the LLM to improve the weak axes
            revision_hint = ", ".join(weak_axes)
            prompt = (
                f"Your output scored below threshold on these axes: {revision_hint}.\n"
                f"Original output:\n{summary[:800]}\n\n"
                f"Revise the output to improve ONLY the weak axes. Keep everything else."
            )
            try:
                response = await self._llm(flow).chat(
                    messages=[{"role": "user", "content": prompt}],
                    temperature=TEMPERATURE_DETERMINISTIC,
                    max_tokens=MAX_TOKENS_SHORT,
                )
                summary = (response.content or summary).strip()
            except Exception:
                _log.debug("Revision failed — keeping current summary", exc_info=True)
                break

        # Final attempt — accept whatever we have
        final_scores, ran = await self._score_output(flow, summary)
        status = VerificationStatus.NOT_RUN if not ran else VerificationStatus.FAILED
        return summary, final_scores, status

    # ── Gate sweep ──────────────────────────────────────────────────

    async def _gate_sweep(self, flow, summary: str) -> list[str]:
        """Run the binary gates on the session. Returns list of failed gate names."""
        failures: list[str] = []

        # Gate 1: Unverified facts — did VerifyingState find inconsistencies?
        # (Tracked via VerificationEvents in the session — check from execute())
        # Gate 2: Blocked commands — check session events for BLOCKED tool calls
        # Only flag if the blocked command was the LAST attempt (not retried).
        # A blocked command followed by a successful retry is normal recovery.
        session = flow._session
        from weebot.domain.models.event import ToolEvent

        blocked_tool_names: set[str] = set()
        successful_tool_names: set[str] = set()
        for event in session.events:
            if isinstance(event, ToolEvent):
                tool_name = getattr(event, "tool_name", "")
                result = str(getattr(event, "result", ""))
                status = str(getattr(event, "status", ""))
                if "blocked" in result.lower():
                    blocked_tool_names.add(tool_name)
                if "success" in result.lower() or status == "success":
                    successful_tool_names.add(tool_name)

        # Only flag blocked commands that were never retried successfully
        unresolved_blocks = blocked_tool_names - successful_tool_names
        if unresolved_blocks:
            failures.append(f"blocked_commands:{','.join(list(unresolved_blocks)[:2])}")

        # Gate 3: Unresolved errors — check for ErrorEvents without recovery.
        # An error followed by a successful step completion is normal recovery.
        from weebot.domain.models.event import ErrorEvent, WaitForUserEvent, StepEvent, StepStatus

        has_error = any(isinstance(e, ErrorEvent) for e in session.events)
        has_recovery = any(isinstance(e, WaitForUserEvent) for e in session.events)
        has_completed_step = any(
            isinstance(e, StepEvent) and getattr(e, "status", None) == StepStatus.COMPLETED
            for e in session.events
        )
        if has_error and not has_recovery and not has_completed_step:
            failures.append("unresolved_errors")

        # Gate 4: Token budget — check executor token usage
        if hasattr(flow, "token_usage"):
            usage = flow.token_usage
            if usage.get("total_tokens", 0) > 100_000:
                failures.append("token_budget_exceeded")

        # Gate 5+6: Artifact verification (Enhancement 3 — S7 fix)
        artifact_failures = await self._gate_artifact_verification(flow)
        failures.extend(artifact_failures)

        # Gate 7: Outcome verification (product-mode Principle 5)
        _product_ctx = (
            flow._session.context.extra.get("product_context")
            if hasattr(flow._session.context, "extra")
            else None
        )
        if _product_ctx and _product_ctx.get("success_metric"):
            outcome_failure = await self._gate_outcome_verification(flow, _product_ctx)
            if outcome_failure:
                failures.append(outcome_failure)

        if failures:
            _log.info("Gate sweep failed: %s", failures)
        else:
            _log.info("Gate sweep passed — all gates clean")

        return failures

    async def _gate_evidence(self, flow) -> tuple[str | None, list[str]]:
        """Did a passing check run after the last source edit (H20b)? Plus the commands that ran.

        Reads the effect ledger's flag rows. No event store, or an unreadable one, answers
        "no evidence either way": the gate neither passes nor fails the session.
        """
        store = getattr(flow, "_event_store", None)
        if store is None:
            return None, []
        from weebot.application.services.effect_ledger import EffectLedger
        from weebot.application.services.verification_evidence import commands_run, evidence_status

        rows = await EffectLedger(store).flags(flow._session.id)
        if not rows:
            return None, []
        return evidence_status(rows), commands_run(rows)

    async def _gate_outcome_verification(self, flow, product_context: dict) -> str | None:
        """Check whether the completed work achieves the stated success metric.

        product-mode Principle 5: "Define Done by Outcome, Not Output."
        This is the last gate in the gate sweep.  Non-blocking — even a
        'missed' verdict does not prevent session completion (diagnostic only).

        Returns a failure string if outcome was missed/partial, or None on pass.
        """
        success_metric = product_context.get("success_metric", "")
        if not success_metric:
            return None

        plan = flow._plan
        if plan is None:
            return None

        completed = [s for s in plan.steps if s.status.value == "completed"]
        if not completed:
            return None

        output_summary = "\n".join(
            f"Step {s.id}: {s.description}\nResult: {s.result or '(no result)'}"
            for s in completed[-5:]
        )

        prompt = (
            f"Success metric: {success_metric}\n\n"
            f"Agent output:\n{output_summary[:800]}\n\n"
            f"Did the agent achieve the success metric? "
            f"Answer ONLY with one word: achieved, partial, missed, or unknown."
        )
        try:
            from weebot.config.constants import MAX_TOKENS_VERDICT, TEMPERATURE_DETERMINISTIC

            response = await self._llm(flow).chat(
                messages=[{"role": "user", "content": prompt}],
                temperature=TEMPERATURE_DETERMINISTIC,
                max_tokens=MAX_TOKENS_VERDICT,
            )
            verdict = (response.content or "").strip().lower()
            _log.info("Outcome gate verdict: %s (metric: %s)", verdict, success_metric[:80])

            # Store verdict on session for analytics
            extra = dict(getattr(flow._session.context, "extra", {}) or {})
            extra["outcome_verdict"] = verdict
            flow._session = flow._session.model_copy(
                update={"context": flow._session.context.model_copy(update={"extra": extra})}
            )

            if verdict in ("missed", "partial"):
                return f"outcome_{verdict}:{success_metric[:40]}"
            return None
        except Exception:
            _log.debug("Outcome gate failed — non-blocking", exc_info=True)
            return None

    async def _gate_artifact_verification(self, flow) -> list[str]:
        """Verify execution artifacts exist and tests passed.

        Delegates to StepEvidenceAuditor (LongHorizon-Harness E1) — the
        same environment-grounded checks ExecutingState now runs per-step,
        applied here session-wide as a terminal backstop. Reads ToolEvent
        results directly, never the LLM's own summary (S7 fix).

        If no step_audit_service is wired (legacy flows constructed without
        DI), this gate is skipped rather than falling back to inline
        filesystem access — Application-layer code must not touch the
        filesystem directly (see FileStoragePort docstring).
        """
        from weebot.domain.models.event import ToolEvent as _ToolEvent

        _step_audit_service = getattr(flow, "_step_audit_service", None)
        if _step_audit_service is None:
            return []

        session = flow._session
        events = [e for e in session.events if isinstance(e, _ToolEvent)]
        report = await _step_audit_service.audit_step(
            step=None, events=events, session_id=session.id
        )

        failures: list[str] = []
        for v in report.violations:
            _log.warning("Artifact gate (%s): %s", v.dimension.value, v.description)
            failures.append(f"{v.dimension.value}:{v.description}")
        return failures

    # ── Internal ─────────────────────────────────────────────────────

    async def _generate_questions(self, flow, summary: str, n: int) -> list[str]:
        """Generate verification questions from the summary."""
        prompt = (
            f"Given this task summary, list up to {n} specific fact-checking "
            f"questions that could verify its accuracy.  Each question must:\n"
            f"- target a concrete claim mentioned in the summary\n"
            f"- be answerable from the summary text alone (dates, counts, names, results)\n"
            f"- NOT require filesystem access, tool execution, or external lookups\n\n"
            f"Summary:\n{summary}\n\n"
            f"Verification questions (one per line, no numbering):"
        )
        try:
            response = await self._llm(flow).chat(
                messages=[{"role": "user", "content": prompt}],
                temperature=TEMPERATURE_DETERMINISTIC,
                max_tokens=MAX_TOKENS_COMPACT,
            )
            content = response.content or ""
            questions = [
                line.strip("-• " * 3).strip()
                for line in content.splitlines()
                if line.strip() and "?" in line
            ]
            return questions[:n]
        except Exception:
            # Must reach _verify(), not be swallowed here as an empty result — a failed
            # call must stamp NOT_RUN, not read as "the LLM found nothing to ask".
            _log.debug("Failed to generate verification questions", exc_info=True)
            raise

    async def _answer_independently(self, flow, question: str) -> str:
        """Answer a verification question WITHOUT seeing the original summary.

        The CoVe paper requires independent verification (no summary access)
        to prevent hallucination repetition.  However, the verifier DOES get
        access to raw tool outputs — these are ground-truth evidence, not LLM
        output.  Without them, every verification answers "I don't have that
        information" because the LLM has zero factual context.
        """
        # Collect raw tool outputs as ground-truth evidence
        from weebot.domain.models.event import ToolEvent

        tool_outputs: list[str] = []
        for event in flow._session.events:
            if isinstance(event, ToolEvent):
                tool_name = getattr(event, "tool_name", "unknown")
                result = getattr(event, "result", "")
                if result and isinstance(result, str):
                    # Truncate long outputs but preserve the evidence
                    truncated = result[:800] if len(result) > 800 else result
                    # With the call's arguments when the event kept them, so
                    # "what was run?" is answerable from the evidence.
                    args = getattr(event, "function_args", None) or {}
                    called = f"({json.dumps(args, default=str)[:300]})" if args else ""
                    tool_outputs.append(f"[{tool_name}{called}] {truncated}")

        evidence_block = ""
        if tool_outputs:
            # Show the last 5 tool outputs as factual evidence
            evidence_block = (
                "\n\n## Factual Evidence (tool outputs, ground truth)\n"
                + "\n---\n".join(tool_outputs[-5:])
            )

        prompt = (
            f"Answer this verification question using ONLY the factual evidence"
            f" provided below.  If the evidence doesn't contain the answer,"
            f" reply starting with 'UNKNOWN:' and say what is missing, rather"
            f" than guessing.\n\n"
            f"Question: {question}"
            f"{evidence_block}"
        )
        try:
            response = await self._llm(flow).chat(
                messages=[{"role": "user", "content": prompt}],
                temperature=TEMPERATURE_DETERMINISTIC,
                max_tokens=MAX_TOKENS_CRISP,
            )
            return (response.content or "").strip()
        except LLMAuthenticationError:
            # Propagate — execute()'s auth-retry counter must see this,
            # not treat it as an ordinary answer failure (E6).
            raise
        except Exception:
            _log.warning("Failed to answer a verification question", exc_info=True)
            return _ANSWER_FAILED

    @staticmethod
    def _is_unverifiable(answer: str) -> bool:
        """True when the independent answer says the evidence cannot settle it."""
        text = (answer or "").strip().lower()
        return text.startswith("unknown") or any(
            phrase in text
            for phrase in (
                "evidence does not contain",
                "evidence doesn't contain",
                "does not contain any information",
                "no information about",
            )
        )

    async def _check_consistency(self, flow, question: str, answer: str, summary: str) -> bool:
        """Check if the independent answer is consistent with the summary."""
        prompt = (
            # 2000, not 300: the summary opens with the step description
            # (often 250+ chars), so 300 cut off the result being checked and
            # every check on a correct answer read as inconsistent.
            f"Original claim (from summary):\n{summary[:2000]}\n\n"
            f"Verification question: {question}\n"
            f"Independent answer: {answer}\n\n"
            f"Is the independent answer CONSISTENT with the original claim? "
            f"Answer only YES or NO."
        )
        try:
            response = await self._llm(flow).chat(
                messages=[{"role": "user", "content": prompt}],
                temperature=TEMPERATURE_DETERMINISTIC,
                max_tokens=MAX_TOKENS_VERDICT,
            )
            return (response.content or "").strip().lower().startswith("yes")
        except LLMAuthenticationError:
            # Propagate (E6): an unreachable LLM is an infra problem for
            # execute()'s auth-retry counter to handle (→ NOT_RUN after
            # _MAX_AUTH_RETRIES), not an ordinary "check ran and disagreed".
            raise
        except Exception:
            # Fail closed (E4): a consistency check that didn't run must not
            # read as a check that passed. Treating it as inconsistent routes
            # into the existing revision path rather than silently completing.
            _log.warning(
                "Consistency check failed to run — treating as inconsistent, " "not as a pass",
                exc_info=True,
            )
            return False

    async def _revise_summary(
        self, flow, summary: str, inconsistencies: list[tuple[str, str, str]]
    ) -> str | None:
        """Revise the summary based on verified inconsistencies."""
        inc_block = "\n".join(f"Q: {q}\nA: {a}\n" for q, a, _ in inconsistencies)
        prompt = (
            f"Original summary:\n{summary}\n\n"
            f"The following claims were found to be inconsistent:\n{inc_block}\n\n"
            f"Revise the summary to correct only the inconsistent claims. "
            f"Keep everything else unchanged."
        )
        try:
            response = await self._llm(flow).chat(
                messages=[{"role": "user", "content": prompt}],
                temperature=TEMPERATURE_DETERMINISTIC,
                max_tokens=MAX_TOKENS_SHORT,
            )
            return (response.content or "").strip()
        except Exception:
            _log.debug("Failed to revise summary", exc_info=True)
            return None
