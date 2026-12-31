"""No path reports success for unrecovered work (T16, audit M4-D2/D3).

Three gaps in how a step's status travels:

* `UpdatingState` looked for the last COMPLETED/FAILED/RUNNING step and skipped UNVERIFIED, so an
  update triggered by an unverified step was aimed at an earlier, unrelated one.
* A failed step was marked "Handled by plan update" even when the update added no step to take
  its place, so the run ended SUCCEEDED with the failure papered over.
* The two copies of the StepEvent -> StepStatus map were separate and both lacked `unverified`.
  No code emits that StepEvent yet; the shared table keeps the fold complete for when one does.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from weebot.application.flows.states.updating import UpdatingState
from weebot.domain.models.event import PlanEvent, StepEvent
from weebot.domain.models.plan import (
    REPLACED_BY_PLAN_UPDATE,
    Plan,
    PlanOutcome,
    PlanStatus,
    Step,
    StepStatus,
)
from weebot.domain.models.session import Session

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

COMPLETED, FAILED, UNVERIFIED, PENDING = (
    StepStatus.COMPLETED,
    StepStatus.FAILED,
    StepStatus.UNVERIFIED,
    StepStatus.PENDING,
)


def _step(step_id: str, status: StepStatus, result: str | None = None) -> Step:
    return Step(id=step_id, description=f"do {step_id}", status=status, result=result)


class _Planner:
    """An update that keeps the plan and appends *add* (what Plan.merge does with a revision)."""

    def __init__(
        self, add: list[Step] | None = None, rewrite: dict | None = None, drop: set | None = None
    ) -> None:
        self.add = add or []
        self.rewrite = rewrite or {}  # step id -> new description, keeping the id
        self.drop = drop or set()  # step ids the revision leaves out
        self.aimed_at: Step | None = None

    async def update_plan(self, plan, last_step, failure_context=""):
        self.aimed_at = last_step
        steps = [
            (
                s.model_copy(update={"description": self.rewrite[s.id], "status": PENDING})
                if s.id in self.rewrite
                else s
            )
            for s in plan.steps
            if s.id not in self.drop
        ]
        revised = plan.model_copy(update={"steps": steps + self.add})
        yield PlanEvent(status=PlanStatus.UPDATED, plan=plan.merge(revised).model_dump())


class _SilentPlanner(_Planner):
    async def update_plan(self, plan, last_step, failure_context=""):
        self.aimed_at = last_step
        return
        yield  # an update that yields no revision


class _Mediator:
    """What the production path sends UpdatePlanCommand to: the planner's events, as dicts."""

    def __init__(self, plan: Plan, planner: _Planner) -> None:
        self.plan, self.planner = plan, planner

    async def send(self, command):
        step = next(s for s in self.plan.steps if s.id == command.last_step_id)
        events = [e async for e in self.planner.update_plan(self.plan, step)]
        events = [e.model_dump() for e in events if isinstance(e, PlanEvent)]
        return SimpleNamespace(success=True, error=None, data={"events": events})


async def _update(steps: list[Step], planner: _Planner, via_mediator: bool = False) -> Plan:
    plan = Plan(title="t", steps=steps)
    context = SimpleNamespace(
        _plan=plan,
        _mediator=_Mediator(plan, planner) if via_mediator else None,
        _model="m",
        _planner=planner,
        _plan_history=SimpleNamespace(get_all=lambda: []),
        _plan_critic=None,
        _snapshot_plan=MagicMock(),
        set_state=MagicMock(),
        _emit=AsyncMock(),
        _llm=None,
        _session=Session(id="t16", user_id="u", agent_id="a"),
        _hooks=None,
        _tools=[],
    )
    _ = [event async for event in UpdatingState().execute(context, "")]
    return context._plan


def _finish(plan: Plan, *step_ids: str) -> Plan:
    for step_id in step_ids:
        plan = plan.update_step_status(step_id, COMPLETED, result="done")
    return plan


# ── Updating aims at the unverified step ───────────────────────────────────


@pytest.mark.asyncio
async def test_an_update_after_an_unverified_step_is_aimed_at_that_step():
    steps = [
        _step("s1", COMPLETED, "ok"),
        _step("s2", UNVERIFIED, "no evidence"),
        _step("s3", PENDING),
    ]
    planner = _Planner(add=[_step("s4", PENDING)])

    await _update(steps, planner)

    assert planner.aimed_at is not None and planner.aimed_at.id == "s2"


@pytest.mark.asyncio
async def test_a_failed_update_on_an_unverified_step_does_not_leave_it_to_loop():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", UNVERIFIED, "no evidence")]

    plan = await _update(steps, _SilentPlanner())

    assert plan.get_next_step() is None  # nothing left to re-select
    assert plan.outcome() is PlanOutcome.FAILED


# ── a failed step is "handled" only when something replaces it ─────────────


@pytest.mark.asyncio
async def test_an_update_that_adds_no_step_leaves_the_failed_step_failed():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", FAILED, "boom"), _step("s3", PENDING)]

    plan = await _update(steps, _Planner())  # the revision adds nothing

    assert plan.steps[1].status is FAILED
    assert plan.steps[1].result != REPLACED_BY_PLAN_UPDATE
    assert _finish(plan, "s3").outcome() is PlanOutcome.FAILED


@pytest.mark.asyncio
async def test_an_update_that_adds_a_step_covers_the_failed_one():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", FAILED, "boom"), _step("s3", PENDING)]

    plan = await _update(steps, _Planner(add=[_step("s4", PENDING)]))

    assert plan.steps[1].status is COMPLETED and plan.steps[1].result == REPLACED_BY_PLAN_UPDATE
    assert plan.outcome() is PlanOutcome.INCOMPLETE  # s3 and s4 have not run yet
    assert _finish(plan, "s3", "s4").outcome() is PlanOutcome.SUCCEEDED
    assert _finish(plan.update_step_status("s4", FAILED), "s3").outcome() is PlanOutcome.FAILED


@pytest.mark.asyncio
async def test_a_revision_that_reuses_the_ids_of_the_steps_it_rewrites_still_covers_the_failure():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", FAILED, "boom"), _step("s3", PENDING)]

    plan = await _update(steps, _Planner(rewrite={"s3": "take a different approach"}))

    assert plan.steps[1].status is COMPLETED and plan.steps[1].result == REPLACED_BY_PLAN_UPDATE
    assert plan.steps[2].description == "take a different approach"
    assert _finish(plan, "s3").outcome() is PlanOutcome.SUCCEEDED


# ── an unverified step is settled by its update, not re-run in a loop ──────


@pytest.mark.asyncio
async def test_a_successful_update_that_replaces_nothing_fails_the_unverified_step():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", UNVERIFIED, "no evidence")]

    plan = await _update(steps, _Planner())

    assert plan.steps[1].status is FAILED
    assert plan.get_next_step() is None  # Executing has nothing to re-run
    assert plan.outcome() is PlanOutcome.FAILED


@pytest.mark.asyncio
async def test_a_successful_update_that_replaces_it_settles_the_unverified_step():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", UNVERIFIED, "no evidence")]

    plan = await _update(steps, _Planner(add=[_step("s3", PENDING)]))

    assert plan.steps[1].status is COMPLETED and plan.steps[1].result == REPLACED_BY_PLAN_UPDATE
    assert [s.id for s in plan.steps if not s.is_done()] == ["s3"]


# ── a running step the revision leaves out is not lost ─────────────────────


@pytest.mark.asyncio
async def test_a_running_step_the_revision_omits_comes_back_failed():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", StepStatus.RUNNING), _step("s3", PENDING)]

    plan = await _update(steps, _Planner(drop={"s2"}))

    assert [(s.id, s.status) for s in plan.steps] == [
        ("s1", COMPLETED),
        ("s2", FAILED),
        ("s3", PENDING),
    ]
    assert _finish(plan, "s3").outcome() is PlanOutcome.FAILED


@pytest.mark.asyncio
async def test_a_running_step_the_revision_omits_but_replaces_comes_back_replaced():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", StepStatus.RUNNING), _step("s3", PENDING)]

    plan = await _update(steps, _Planner(drop={"s2"}, add=[_step("s4", PENDING)]))

    assert [s.id for s in plan.steps] == ["s1", "s2", "s3", "s4"]
    assert plan.steps[1].status is COMPLETED and plan.steps[1].result == REPLACED_BY_PLAN_UPDATE


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [[], [_step("s4", PENDING)]], ids=["rewrite-only", "plus-new"])
async def test_a_rewrite_that_reuses_the_running_steps_id_stays_to_run(extra):
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", StepStatus.RUNNING), _step("s3", PENDING)]

    plan = await _update(steps, _Planner(rewrite={"s2": "new approach"}, add=extra))

    rewritten = next(s for s in plan.steps if s.description == "new approach")
    assert rewritten.status is PENDING  # not settled in place of the original
    original = next(s for s in plan.steps if s.description == "do s2")
    assert original.status is COMPLETED and original.result == REPLACED_BY_PLAN_UPDATE
    assert len({s.id for s in plan.steps}) == len(plan.steps)  # an update by id hits one step


# ── the settled reason keeps the step's own ────────────────────────────────


@pytest.mark.asyncio
async def test_an_unverified_step_keeps_its_reason_when_settled_failed():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", UNVERIFIED, "no evidence for the write")]

    plan = await _update(steps, _Planner())

    assert plan.steps[1].status is FAILED
    assert "no evidence for the write" in plan.steps[1].result


# ── the production path, through the mediator ──────────────────────────────


@pytest.mark.asyncio
async def test_through_the_mediator_a_revision_that_adds_nothing_leaves_the_failure():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", FAILED, "boom"), _step("s3", PENDING)]

    plan = await _update(steps, _Planner(), via_mediator=True)

    assert plan.steps[1].status is FAILED
    assert _finish(plan, "s3").outcome() is PlanOutcome.FAILED


@pytest.mark.asyncio
async def test_through_the_mediator_a_revision_that_adds_a_step_covers_the_failure():
    steps = [_step("s1", COMPLETED, "ok"), _step("s2", FAILED, "boom"), _step("s3", PENDING)]

    plan = await _update(steps, _Planner(add=[_step("s4", PENDING)]), via_mediator=True)

    assert plan.steps[1].result == REPLACED_BY_PLAN_UPDATE
    assert _finish(plan, "s3", "s4").outcome() is PlanOutcome.SUCCEEDED


# ── a resumed session sees an unverified step ──────────────────────────────


@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "scan-fallback"])
def test_get_last_plan_folds_an_unverified_step_event(indexed):
    plan = Plan(title="t", steps=[_step("s1", PENDING), _step("s2", PENDING)])
    events = [
        PlanEvent(status=PlanStatus.CREATED, plan=plan),
        StepEvent(step_id="s1", description="do s1", status=COMPLETED),
        StepEvent(step_id="s2", description="do s2", status=UNVERIFIED),
    ]
    session = Session(id="t16")
    if indexed:
        for event in events:
            session = session.add_event(event)
    else:
        session = Session(id="t16", events=events)  # no memory index: the scan path

    folded = session.get_last_plan()

    assert [s.status for s in folded.steps] == [COMPLETED, UNVERIFIED]
    assert folded.outcome() is PlanOutcome.INCOMPLETE
