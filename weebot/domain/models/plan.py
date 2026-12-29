"""Plan domain model — immutable task breakdown with rich behavior."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


# The result UpdatingState gives a failed step that a plan update replaced. The step is
# COMPLETED so the run moves on past it, but it did no work: see Step.did_work().
REPLACED_BY_PLAN_UPDATE = "Handled by plan update"


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"
    UNVERIFIED = "unverified"  # executed, but evidence did not support completion


# How a StepEvent's status folds back into a stored plan on resume. One table, because the
# indexed lookup (`SessionMemory.find_last_plan`) and the scan fallback (`Session.get_last_plan`)
# each kept their own copy. `unverified` has no emitter yet: the evidence gate records it in a
# PlanEvent, which resume reads directly. The entry keeps the table complete for the day a
# StepEvent carries it, instead of dropping the step back to its planned status.
STEP_EVENT_STATUS: dict[str, StepStatus] = {
    "started": StepStatus.RUNNING,
    "running": StepStatus.RUNNING,
    "completed": StepStatus.COMPLETED,
    "failed": StepStatus.FAILED,
    "unverified": StepStatus.UNVERIFIED,
}


class PlanStatus(str, Enum):
    CREATED = "created"
    UPDATED = "updated"
    RUNNING = "running"
    COMPLETED = "completed"
    # Added because there was no way to say a plan did not work. `CompletedState`
    # stamped COMPLETED unconditionally — not from carelessness, but because
    # this enum offered nothing else, so a plan in which every step failed
    # ended up indistinguishable from one that succeeded.
    #
    # BACKEND ONLY, deliberately: `weebot-ui/src/types/events.ts` declares
    # `PlanStatus = 'created' | 'updated' | 'completed'`, which is already out
    # of sync (it omits `running`). Widening it is a separate, decided-later
    # change; until then the UI sees `failed` as an unknown value, and
    # `SessionStatus.FAILED` — which both stacks do understand — carries the
    # outcome for anything user-facing.
    FAILED = "failed"


class PlanOutcome(Enum):
    """How a finished run went, judged from its steps (audit R06)."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"  # a step failed
    INCOMPLETE = "incomplete"  # nothing failed, but a step is unverified or never ran


class ContextScope(str, Enum):
    """What context sources a step needs in its executor prompt.

    Set by the planner at plan-creation time. The prompt builder uses this
    to select which sources to assemble, following the ICM principle of
    stage-scoped context loading — a step that runs a shell command doesn't
    need the same context as one drafting user-facing copy.
    """

    FULL = "full"  # all sources (default — backward compatible)
    MINIMAL = "minimal"  # base prompt + harness only (shell/file/mechanical steps)
    SKILL = "skill"  # + matched skills (technical/code steps)
    CREATIVE = "creative"  # + user profile + personality (user-facing content)


class Step(BaseModel):
    """A single step in a plan."""

    id: str = Field(default="", description="Step identifier")
    description: str = Field(default="", description="What this step does")
    status: StepStatus = Field(default=StepStatus.PENDING)
    result: str | None = Field(default=None, description="Summary of execution result")
    retry_count: int = 0  # Phase 3: tracks retries for step validation (cap at 1)
    acceptance_criteria: list[str] = Field(
        default_factory=list,
        description="Planner-authored conditions the executed step must satisfy "
        "before it can be marked COMPLETED (LH-Harness subtask contract cᵢ).",
    )
    evidence_refs: list[str] = Field(
        default_factory=list,
        description="References (file paths, tool-event ids) to the evidence "
        "that supported this step's status.",
    )
    context_scope: ContextScope = Field(
        default=ContextScope.FULL,
        description="Which context sources the executor prompt builder loads "
        "for this step. Planner-assigned; FULL preserves prior behavior.",
    )

    def is_done(self) -> bool:
        return self.status in (StepStatus.COMPLETED, StepStatus.FAILED)

    def did_work(self) -> bool:
        """COMPLETED by its own work, not a failure a plan update stood in for."""
        return self.status == StepStatus.COMPLETED and self.result != REPLACED_BY_PLAN_UPDATE

    def mark_running(self) -> Step:
        return self.model_copy(update={"status": StepStatus.RUNNING})

    def mark_completed(
        self, result: str | None = None, evidence_refs: list[str] | None = None
    ) -> Step:
        updates: dict = {"status": StepStatus.COMPLETED}
        if result is not None:
            updates["result"] = result
        if evidence_refs is not None:
            updates["evidence_refs"] = evidence_refs
        return self.model_copy(update=updates)

    def mark_failed(self, result: str | None = None) -> Step:
        updates: dict = {"status": StepStatus.FAILED}
        if result is not None:
            updates["result"] = result
        return self.model_copy(update=updates)

    def mark_unverified(self, reason: str, evidence_refs: list[str] | None = None) -> Step:
        """Step executed, but evidence did not support completion.

        Distinct from FAILED: the executor did not error, but the
        environment-grounded check found no supporting evidence
        (or contradicting evidence). Not done — eligible for retry,
        bounded by retry_count.
        """
        updates: dict = {"status": StepStatus.UNVERIFIED, "result": reason}
        if evidence_refs is not None:
            updates["evidence_refs"] = evidence_refs
        return self.model_copy(update=updates)

    def is_blocked(self, predecessor_sibling: Step | None = None) -> bool:
        """Return True if this step is blocked by an incomplete predecessor.

        Args:
            predecessor_sibling: The step that must complete before this
                one runs.  ``None`` means no dependency (first step).
        """
        if predecessor_sibling is None:
            return False
        return not predecessor_sibling.is_done()


class PlanCritique(BaseModel):
    """LLM-generated critique of a plan before execution.

    Evaluates step-by-step viability, tool choice, and scope before
    the plan reaches the executor.
    """

    plan_id: str = Field(default="", description="The plan being critiqued")
    step_scores: dict[str, float] = Field(
        default_factory=dict, description="step_id -> 0.0-1.0 confidence score"
    )
    degraded: bool = Field(
        default=False,
        description=(
            "True when the critic did not actually run — an LLM failure, a timeout, "
            "or unparseable output. The verdict fields then carry a default, not a "
            "judgement, and a consumer that cannot tell the two apart is reading a "
            "fabricated approval."
        ),
    )
    flaws: list[str] = Field(default_factory=list, description="Specific concerns about the plan")
    suggestions: list[str] = Field(
        default_factory=list, description="Concrete fixes for identified flaws"
    )
    overall_confidence: float = Field(
        default=0.0, ge=0.0, le=1.0, description="Overall confidence that the plan will succeed"
    )
    verdict: str = Field(default="approved", description="'approved' | 'revise' | 'reject'")


class Plan(BaseModel):
    """A structured plan with steps."""

    title: str = Field(default="", description="Plan title")
    message: str = Field(default="", description="Initial message/plan summary")
    steps: list[Step] = Field(default_factory=list)
    status: PlanStatus = Field(default=PlanStatus.CREATED)
    # Enhancement 4: tracks how many times the planner's step-splitting heuristics
    # fired during plan parsing (proxy for decomposition granularity problems).
    # A field, not a private attribute: the plan crosses model_dump/model_validate
    # between planner and flow, which reset a private one to 0 (F70).
    heuristic_splits: int = Field(default=0)

    def get_next_step(self) -> Step | None:
        """Return the first step that is not done."""
        for step in self.steps:
            if not step.is_done():
                return step
        return None

    def get_pending_steps(self) -> list[Step]:
        return [s for s in self.steps if s.status == StepStatus.PENDING]

    def get_completed_steps(self) -> list[Step]:
        return [s for s in self.steps if s.status == StepStatus.COMPLETED]

    def replace_step(self, step_id: str, new_step: Step) -> Plan:
        """Replace a step by id, returning a new Plan."""
        new_steps = [new_step if s.id == step_id else s for s in self.steps]
        return self.model_copy(update={"steps": new_steps})

    def update_step_status(
        self, step_id: str, status: StepStatus, result: str | None = None
    ) -> Plan:
        """Update a step's status by id, returning a new Plan."""
        new_steps: list[Step] = []
        for s in self.steps:
            if s.id == step_id:
                kwargs: dict = {"status": status}
                if result is not None:
                    kwargs["result"] = result
                new_steps.append(s.model_copy(update=kwargs))
            else:
                new_steps.append(s)
        return self.model_copy(update={"steps": new_steps})

    def merge(self, updated: Plan) -> Plan:
        """Merge an updated plan with this one.

        Keeps completed (and unverified — awaiting retry, not yet resolved)
        steps from the original and appends new pending steps from the
        updated plan. Deduplicates by description prefix (first 80 chars) to
        prevent the LLM from re-adding already-done or already-attempted work
        under fresh IDs. A step whose text differs but whose ID a retained
        step already holds is a rewrite: it is kept under a new ID.
        """
        retained = [s for s in self.steps if s.is_done() or s.status is StepStatus.UNVERIFIED]
        taken = {s.id for s in retained}
        retained_descs = {s.description.strip().lower()[:80] for s in retained}
        fresh: list[Step] = []
        for s in updated.steps:
            if (
                s.is_done()
                or s.status is StepStatus.UNVERIFIED
                or s.description.strip().lower()[:80] in retained_descs
            ):
                continue
            new_id = s.id
            while new_id in taken:  # a rewrite that kept a done step's id: keep it, under its own
                new_id += "~r"
            if new_id != s.id:
                taken.add(new_id)
                s = s.model_copy(update={"id": new_id})
            fresh.append(s)
        return self.model_copy(update={"steps": retained + fresh, "status": PlanStatus.UPDATED})

    def is_complete(self) -> bool:
        """Every step has reached a terminal status — succeeded OR failed.

        This is the right predicate for "stop running", and `get_next_step()`
        agrees with it. It is the WRONG predicate for "it worked", because
        `Step.is_done()` counts FAILED as done — so a plan in which every
        single step failed returns True here. Use `is_successful()` when the
        question is whether the goal was achieved.
        """
        return len(self.steps) > 0 and all(s.is_done() for s in self.steps)

    def is_successful(self) -> bool:
        """Every step actually COMPLETED. Nothing failed.

        The predicate that was missing. Without it, three places read
        `is_complete()` as success: the auto-terminate gate, the plan status
        stamped by `CompletedState`, and the template cache's success score —
        which scored an all-failed plan **1.0** and stored it for reuse, so a
        failure was not merely reported as a success, it was learned from as
        one.
        """
        return len(self.steps) > 0 and all(s.did_work() for s in self.steps)

    def failed_steps(self) -> list[Step]:
        """Steps that reached FAILED. Empty when the plan succeeded."""
        return [s for s in self.steps if s.status == StepStatus.FAILED]

    def unfinished_steps(self) -> list[Step]:
        """Steps neither COMPLETED nor FAILED: unverified, or never run to the end."""
        return [s for s in self.steps if not s.is_done()]

    def outcome(self) -> PlanOutcome:
        """FAILED if a step failed, INCOMPLETE if one is unverified or unrun, else SUCCEEDED."""
        if self.failed_steps():
            return PlanOutcome.FAILED
        if self.unfinished_steps():
            return PlanOutcome.INCOMPLETE
        return PlanOutcome.SUCCEEDED

    # ── Domain validation methods (migrated from application layer) ──

    def is_valid(self) -> tuple[bool, list[str]]:
        """Validate plan consistency and completeness.

        Returns:
            (is_valid, errors) where errors is a list of human-readable
            validation messages.  An empty errors list means valid.
        """
        errors: list[str] = []
        if not self.title.strip():
            errors.append("Plan must have a non-empty title")
        if not self.steps:
            errors.append("Plan must have at least one step")
        for i, step in enumerate(self.steps):
            if not step.description.strip():
                errors.append(f"Step {i+1} has no description")
        return (len(errors) == 0, errors)

    def remaining_budget(self, max_iterations: int) -> int:
        """Return how many iterations remain before hitting *max_iterations*."""
        consumed = len(self.get_completed_steps())
        return max(0, max_iterations - consumed)

    def validate_step_descriptions(self) -> list[str]:
        """Return warnings for anomalous step descriptions.
        Checks for empty descriptions and near-duplicates (first 80 chars)."""
        warnings: list[str] = []
        seen_prefixes: set[str] = set()
        for i, step in enumerate(self.steps):
            if not step.description.strip():
                warnings.append(f"Step {i+1} has empty description")
                continue
            prefix = step.description.strip().lower()[:80]
            if prefix in seen_prefixes:
                warnings.append(f"Step {i+1} is near-duplicate of a previous step")
            seen_prefixes.add(prefix)
        return warnings
