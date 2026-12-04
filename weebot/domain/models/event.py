"""Structured event model for agent observability."""

from __future__ import annotations

from datetime import datetime, UTC
from enum import Enum
from typing import Any, Literal, Union
import uuid

from pydantic import BaseModel, Field


class FailureSeverity(str, Enum):
    """3-tier failure severity for step execution outcomes.

    Based on the paper "Fundamentals of Building Autonomous LLM Agents"
    (arXiv:2510.09244v1), §4.4: feedback is classified into three tiers.
    """

    SUCCESS = "success"  # Action produced expected result → continue
    MINOR_FIX = "minor_fix"  # Close but not exact → adjust and re-attempt
    SUBPLAN_FAIL = "subplan_fail"  # Step cannot proceed → regenerate subplan
    FULL_REPLAN = "full_replan"  # Plan is invalid → restart from planning


from .plan import PlanStatus, StepStatus


class ToolStatus(str, Enum):
    CALLING = "calling"
    CALLED = "called"


class BaseEvent(BaseModel):
    type: Literal[""] = ""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    session_id: str = Field(
        default="",
        description=(
            "Correlation id for transport fan-out (WebSocket/SSE routing). "
            "Stamped by SessionScopedEventBus at publish time when empty — "
            "flows do not need to set this themselves."
        ),
    )


class ErrorEvent(BaseEvent):
    type: Literal["error"] = "error"
    error: str = Field(default="")
    error_code: str = Field(
        default="", description="Machine-readable cause, e.g. PLAN_STUCK, CANCELLED."
    )
    failure_severity: FailureSeverity = Field(default=FailureSeverity.SUBPLAN_FAIL)


class PlanEvent(BaseEvent):
    type: Literal["plan"] = "plan"
    status: PlanStatus = Field(default=PlanStatus.CREATED)
    plan: Any | None = Field(default=None)
    step: Any | None = Field(default=None)


class StepEvent(BaseEvent):
    type: Literal["step"] = "step"
    step_id: str = Field(default="")
    description: str = Field(default="")
    status: StepStatus = Field(default=StepStatus.STARTED)


class ToolEvent(BaseEvent):
    type: Literal["tool"] = "tool"
    tool_call_id: str = Field(default="")
    tool_name: str = Field(default="")
    function_name: str = Field(default="")
    function_args: dict[str, Any] = Field(default_factory=dict)
    status: ToolStatus = Field(default=ToolStatus.CALLING)
    result: str | None = Field(default=None)
    is_error: bool = Field(default=False)
    artifact: Any | None = Field(default=None)


class MessageEvent(BaseEvent):
    type: Literal["message"] = "message"
    role: Literal["user", "assistant"] = Field(default="assistant")
    message: str = Field(default="")


class TitleEvent(BaseEvent):
    type: Literal["title"] = "title"
    title: str = Field(default="")


class DoneEvent(BaseEvent):
    type: Literal["done"] = "done"
    # How the run ended, so a failed run is not shown as done. None on events stored
    # before this field existed, and from flows that do not judge success.
    status: Literal["completed", "failed"] | None = None


class WaitForUserEvent(BaseEvent):
    type: Literal["wait_for_user"] = "wait_for_user"
    question: str = Field(default="")


class PlanReviewEvent(BaseEvent):
    """Emitted when the flow pauses for the user to review a proposed plan.

    The UI renders this as a structured step list with an approve/modify input.
    plan_data mirrors PlanEvent.plan — a dict representation of the Plan model.
    """

    type: Literal["plan_review"] = "plan_review"
    plan_data: dict[str, Any] = Field(default_factory=dict)
    step_count: int = Field(default=0)


class ToolApprovalEvent(BaseEvent):
    """Emitted when a tool call requires user approval before execution.

    The UI renders this as an approval prompt. The flow pauses until the
    user responds (similar to WaitForUserEvent).
    """

    type: Literal["tool_approval"] = "tool_approval"
    tool_name: str = Field(default="")
    arguments: dict[str, Any] = Field(default_factory=dict)
    risk_level: str = Field(default="")
    reason: str = Field(default="")
    prompt: str = Field(default="Allow this command? (yes/no)")
    # ADR-013: the exact call a "yes" approves, and an egress host the human
    # may allowlist for good ("always"). Empty/None for older payloads.
    fingerprint: str = Field(default="")
    allow_always: str | None = Field(default=None)
    # H18b: the command pattern "session" or "always" would cover; None when none can.
    pattern: str | None = Field(default=None)
    # An approval floor (H18): AUTO mode pauses for it instead of granting it.
    human_only: bool = Field(default=False)


class NotificationEvent(BaseEvent):
    type: Literal["notification"] = "notification"
    text: str = Field(default="")


class ThoughtEvent(BaseEvent):
    """Emitted when the agent explains its reasoning before acting."""

    type: Literal["thought"] = "thought"
    step_id: str = Field(default="")
    thought: str = Field(default="")
    iteration: int = Field(default=0)
    code_review_result: dict | None = Field(
        default=None,
        description="Structured CodeReviewResult dict, set by ReviewingState when verdict is present",
    )


class SteeringEvent(BaseEvent):
    """User-injected mid-execution feedback (Phase 5 — Steering).

    Unlike WaitForUserEvent (which pauses the flow), SteeringEvent is
    non-blocking — the flow continues but adapts its next step based
    on the message.  Sent via SteeringPort from CLI stdin or WebSocket.
    """

    type: Literal["steering"] = "steering"
    message: str = Field(default="")


class CanonicalizationEvent(BaseEvent):
    """Emitted when the Action Canonicalizer validates a tool call (Tier 1.1).

    Records what was corrected or blocked for audit and harness evolution.
    """

    type: Literal["canonicalization"] = "canonicalization"
    tool_name: str = Field(default="")
    verdict: str = Field(default="")
    changes: list[str] = Field(default_factory=list)
    block_reason: str = Field(default="")


class TodoEvent(BaseEvent):
    """Self-reported progress checklist item (Enhancement 4)."""

    type: Literal["todo"] = "todo"
    step_id: str = Field(default="")
    action: str = Field(default="")  # "add" | "update" | "complete"
    description: str = Field(default="")
    status: str = Field(default="pending")  # "pending" | "in_progress" | "completed" | "failed"
    progress: float = Field(default=0.0, ge=0.0, le=1.0)


class VerificationEvent(BaseEvent):
    """Emitted during Chain-of-Verification (CoVe) fact-checking.

    Each event represents one verification question + answer pair.
    ``consistent`` is True when the answer matches the original claim,
    False when it contradicts.
    """

    type: Literal["verification"] = "verification"
    step_id: str = Field(default="")
    question: str = Field(default="")
    answer: str = Field(default="")
    consistent: bool = Field(default=True)


class TrajectoryDiagnosisEvent(BaseEvent):
    """Emitted when TrajectoryMonitor detects a degenerate pattern (Tier 1.3)."""

    type: Literal["trajectory_diagnosis"] = "trajectory_diagnosis"
    step_id: str = Field(default="")
    health: str = Field(default="")
    detail: str = Field(default="")
    recovery_message: str | None = Field(default=None)


# ── Product-mode events ──────────────────────────────────────────────


class ProductGateReviewEvent(BaseEvent):
    """Emitted when ProductGateState needs user clarification on problem framing.

    The user sees the low-confidence fields and clarification questions,
    then responds with clarifications. The flow resumes and re-runs the
    product gate with the enriched context.
    """

    type: Literal["product_gate_review"] = "product_gate_review"
    product_context: dict = Field(
        default_factory=dict, description="Partial ProductContext dict with fields filled so far."
    )
    low_confidence_fields: list[str] = Field(
        default_factory=list, description="Field names that scored below the confidence threshold."
    )
    clarification_questions: list[str] = Field(
        default_factory=list, description="Up to 3 questions to help the user clarify the problem."
    )


class ProductDecisionEvent(BaseEvent):
    """Emitted on session completion — captures the product decision made.

    Follows the product-mode ADR-lite format (Principle 7):
        - Context: Problem, constraints, why now
        - Options considered (if enriched by background LLM)
        - Choice and rationale
        - Reversibility: one-way or two-way door
        - Revisit trigger: metric/date/condition that reopens the decision
    """

    type: Literal["product_decision"] = "product_decision"
    title: str = Field(
        default="", description="Short decision title (e.g. 'Session abc123: user login flow')."
    )
    problem: str = Field(default="")
    why_now: str = Field(default="")
    options_considered: list[str] = Field(
        default_factory=list, description="[A, B, C] — filled by background LLM if non-trivial."
    )
    choice: str = Field(default="", description="What was done (plan title + summary).")
    rationale: str = Field(default="", description="Why this choice was made.")
    reversibility: Literal["one-way", "two-way"] = Field(
        default="two-way",
        description="'one-way' (costly to undo) or 'two-way' (easily reversible).",
    )
    revisit_trigger: str = Field(
        default="", description="Metric threshold / date / condition that reopens this decision."
    )
    success_metric: str = Field(
        default="", description="The one number or observable we expect to move."
    )


# ── Phase 2+6: Cron & Heartbeat domain events ────────────────────


class SessionStalenessEvent(BaseEvent):
    """Emitted when a RUNNING session has had no update for > threshold minutes."""

    type: Literal["session_staleness"] = "session_staleness"
    staleness_minutes: float = 0.0
    status: str = ""  # SessionStatus value as string


class MemoryPressureEvent(BaseEvent):
    """Emitted when process memory crosses warning or critical threshold."""

    type: Literal["memory_pressure"] = "memory_pressure"
    level: str = ""  # "warning" | "critical"
    rss_mb: float = 0.0
    percent: float = 0.0


class ScheduledJobEvent(BaseEvent):
    """Emitted on scheduled job completion (success or failure)."""

    type: Literal["scheduled_job"] = "scheduled_job"
    job_id: str = ""
    job_name: str = ""
    outcome: str = ""  # "success" | "failure"
    duration_seconds: float = 0.0
    error: str | None = None


class LLMHealthEvent(BaseEvent):
    """Emitted when LLM provider health transitions between states."""

    type: Literal["llm_health"] = "llm_health"
    state: str = ""  # "healthy" | "degraded" | "critical"
    affected_providers: list[str] = []
    message: str = ""


class SessionPresenceEvent(BaseEvent):
    """Emitted on a session status transition — feeds the WS-driven session rail.

    Deliberately does NOT use ``BaseEvent.session_id`` to name the session
    that changed: that field is the transport correlation id
    (``SessionScopedEventBus`` stamps it, the broadcaster routes on it —
    empty means "global", non-empty means "this session's socket only").
    A rail watching *every* session needs this on the global channel, so
    the subject session lives in ``about_session_id`` instead and
    ``session_id`` is left empty.
    """

    type: Literal["session_presence"] = "session_presence"
    about_session_id: str = Field(default="")
    status: str = Field(default="")
    title: str = Field(default="")
    step_count: int = Field(default=0)
    steps_completed: int = Field(default=0)
    # What the new status allows (SessionStatus.allowed_actions), so a rail or open session view
    # updates its controls with the status instead of keeping the ones the REST load listed.
    allowed_actions: list[str] = Field(default_factory=list)
    # The session's owner: the global channel sends the frame only to their rails.
    owner_user_id: str = Field(default="")


class DomainEvent(BaseModel):
    """Base class for all internal domain events."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    type: str = ""


class FactDiscovered(DomainEvent):
    """Event emitted when a new fact is learned."""

    type: str = "fact_discovered"
    session_id: str
    key: str
    value: Any


class MemoryCompacted(DomainEvent):
    """Event emitted when session memory is compacted."""

    type: str = "memory_compacted"
    session_id: str
    events_removed: int


class PlanStepCompleted(DomainEvent):
    """Event emitted when a plan step reaches completion."""

    type: str = "plan_step_completed"
    session_id: str
    step_id: str


# ---------------------------------------------------------------------------
# SkillOpt — trajectory evidence and skill-edit events
# ---------------------------------------------------------------------------


class TrajectoryScored(DomainEvent):
    """Emitted when a task execution completes with a benchmark score."""

    type: str = "trajectory_scored"
    session_id: str
    task_id: str
    score: float
    failure_modes: list[str]
    success_patterns: list[str]
    trajectory_summary: str
    harness: str = "direct_chat"


class SkillEditProposed(DomainEvent):
    """Emitted when the optimizer proposes an edit to a skill."""

    type: str = "skill_edit_proposed"
    skill_name: str
    skill_version: int
    edit: Any = None
    support_count: int = 1
    source_type: str = "failure"


class SkillEditAccepted(DomainEvent):
    """Emitted when a proposed edit passes the validation gate."""

    type: str = "skill_edit_accepted"
    skill_name: str
    old_version: int
    new_version: int
    validation_score_delta: float
    edit: Any = None


class SkillEditRejected(DomainEvent):
    """Emitted when a proposed edit fails the validation gate."""

    type: str = "skill_edit_rejected"
    skill_name: str
    skill_version: int
    score_drop: float
    edit: Any = None
    failure_analysis: str = ""


class EpochCompleted(DomainEvent):
    """Emitted at the end of an optimization epoch."""

    type: str = "epoch_completed"
    skill_name: str
    epoch: int
    best_validation_score: float
    edits_accepted: int
    edits_rejected: int
    slow_update_applied: bool = False


# ---------------------------------------------------------------------------
# Deployment-time learning (Memento-Skills plan, Phases 1+)
# ---------------------------------------------------------------------------


class SkillGapDetected(DomainEvent):
    """Emitted when a retrieval step finds no skill above the creation threshold.

    Signals that the agent encountered a task type for which no useful skill
    exists yet.  These signals are batched at session completion and submitted
    as IdeaContracts for gate-reviewed skill creation (Phase 2).
    """

    type: str = "skill_gap_detected"
    session_id: str
    step_description: str
    best_score: float = 0.0  # highest match score returned by retriever


class LLMCallCompleted(DomainEvent):
    """One successful LLM call: the fact the cost read model sums (F23).

    DurableEventBus writes ``cost``, ``model`` and the token total into the
    event store's cost columns, so the store is the one home for cost.
    """

    type: str = "llm_call_completed"
    session_id: str = ""
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost: float = 0.0  # estimate_cost(); USD
    estimated: bool = False  # no usage came back (a cancelled or timed-out call): prompt only


class InjectionSuspected(DomainEvent):
    """The injection scanner flagged a fenced tool result (plan 1.1b, D2).

    A signal, never the control: the content was fenced and passed through
    unchanged. ``pattern`` is the scanner's description of the rule that fired,
    never the matched text.
    """

    type: str = "injection_suspected"
    session_id: str = ""
    step_id: str = ""
    tool_name: str = ""
    pattern: str = ""
    severity: str = ""
    scanner_unavailable: bool = False  # the scan could not run; treated as a detection


class SessionBudgetSoftLimit(DomainEvent):
    """A session's spend crossed the soft limit (D6): PREMIUM models are skipped from here."""

    type: str = "session_budget_soft_limit"
    session_id: str = ""
    total_usd: float = 0.0
    soft_limit_usd: float = 0.0


class SkillDistilled(DomainEvent):
    """Emitted when a new skill candidate is distilled from a completed task.

    The skill is created at trust=quarantined and must pass validation
    before being promoted.  Subscribers may index it for dedup checks.
    """

    type: str = "skill_distilled"
    session_id: str
    skill_name: str
    origin: str = "distilled"  # "distilled" | "imported"
    content_preview: str = ""  # first 200 chars of content, for logging


class SkillPromoted(DomainEvent):
    """Emitted when a skill transitions between trust tiers.

    Covers both quarantined→candidate (after first validation) and
    candidate→trusted (after CANDIDATE_PROMOTION_USES positive uses).
    """

    type: str = "skill_promoted"
    skill_name: str
    from_tier: str  # "quarantined" | "candidate"
    to_tier: str  # "candidate" | "trusted"
    positive_uses: int = 0  # uses accumulated at promotion time


class CorrectionPatternDetected(DomainEvent):
    """Emitted when CorrectionTracker sees a recurring same-category correction.

    ICM edit-source principle: a recurring output edit points to a fixable
    source-level problem rather than a one-off. PlanActFlow subscribes to
    this and feeds it to BehavioralLearner so the pattern becomes a rule
    injected into future executor prompts — closing the loop that would
    otherwise require a human to notice the repetition manually.
    """

    type: str = "correction_pattern_detected"
    session_id: str
    category: str
    count: int
    sample_step_description: str
    suggested_fix: str = ""


class SessionConstraintRecorded(DomainEvent):
    """Emitted when a SessionConstraint is added to a session's registry.

    See weebot.domain.models.session_constraint and
    tasks/specs/side_constraint_integrity_plan.md.
    """

    type: str = "session_constraint_recorded"
    session_id: str
    text: str
    kind: str
    direction: str


class SessionConstraintRevoked(DomainEvent):
    """Emitted when a SessionConstraint is revoked or superseded."""

    type: str = "session_constraint_revoked"
    session_id: str
    text: str


# ── AgentEvent union ───────────────────────────────────────────────

AgentEvent = Union[
    ErrorEvent,
    PlanEvent,
    StepEvent,
    ToolEvent,
    MessageEvent,
    TitleEvent,
    DoneEvent,
    WaitForUserEvent,
    NotificationEvent,
    ThoughtEvent,
    SteeringEvent,
    CanonicalizationEvent,
    TrajectoryDiagnosisEvent,
    VerificationEvent,
    TodoEvent,
    PlanReviewEvent,
    ToolApprovalEvent,
    ProductGateReviewEvent,
    ProductDecisionEvent,
    SessionPresenceEvent,
    # Published on the bus by scheduled jobs and health checks; without them here
    # a journaled or bridged copy could not be rebuilt (D4).
    SessionStalenessEvent,
    MemoryPressureEvent,
    ScheduledJobEvent,
    LLMHealthEvent,
    # Domain events a flow yields instead of publishing: `Flow.emit` appends every
    # yielded event to `Session.events`, and that list is this union, so a stored
    # copy of one of these could never be reloaded without a member here — one
    # correction-pattern event made its whole session unopenable.
    CorrectionPatternDetected,
    SkillEditAccepted,
    SkillEditRejected,
]
