"""One pending-gate marker decides how a resume is routed (T14, audit M5).

The pause used to be three unrelated flags (`plan_pending_approval`, `_product_gate_pending`,
`_user_gate_pending`) read in a fixed priority order. `extra["pending_gate"] = {"kind": ...}` now
says which gate a waiting session is at; sessions saved with the old flags still route the same
way. An empty reply no longer approves a plan, and a new run does not inherit an old pause.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from weebot.application.flows._run_prologue import begin_run
from weebot.application.flows.flow_router import FlowRouter
from weebot.application.flows.states.executing import ExecutingState
from weebot.application.flows.states.plan_review import PlanReviewState
from weebot.application.flows.states.planning import PlanningState
from weebot.application.flows.states.product_gate import ProductGateState
from weebot.application.services.task_runner import TaskRunner
from weebot.application.services.tool_approval import mark_tool_approval_pending
from weebot.core import plan_file
from weebot.domain.models.event import PlanEvent, ToolApprovalEvent, WaitForUserEvent
from weebot.domain.models.pending_gate import (
    PLAN_APPROVAL,
    PRODUCT_CLARIFICATION,
    pending_gate,
    with_gate,
    without_gate,
)
from weebot.domain.models.plan import Plan, Step
from weebot.domain.models.session import Session, SessionStatus

LEGACY = {
    PLAN_APPROVAL: {"plan_pending_approval": True},
    PRODUCT_CLARIFICATION: {"_product_gate_pending": True},
    "inbound_mail": {"_user_gate_pending": "inbound_mail"},
    "constraint": {"_user_gate_pending": "constraint"},
}


def _session(extra: dict, status: SessionStatus = SessionStatus.WAITING) -> Session:
    plan = Plan(goal="g", steps=[Step(id="s1", description="a"), Step(id="s2", description="b")])
    s = Session(id="t14", title="t").add_event(PlanEvent(plan=plan))
    s = s.model_copy(update={"context": s.context.model_copy(update={"extra": extra})})
    return s.set_status(status)


def _marked(kind: str) -> dict:
    return {"pending_gate": {"kind": kind}}


def _route(extra: dict, prompt: str):
    session = _session(extra)
    return FlowRouter.resolve_initial_state(session, prompt, session.context.extra)


# ── the marker and its legacy reader ───────────────────────────────────────


@pytest.mark.parametrize("kind", list(LEGACY))
def test_each_legacy_flag_reads_as_its_kind(kind):
    assert pending_gate(LEGACY[kind]) == kind


@pytest.mark.parametrize(
    "extra, kind",
    [
        ({}, None),
        ({"plan_pending_approval": False, "_user_gate_pending": None}, None),
        (_marked("constraint"), "constraint"),
        # the marker wins over a stale legacy flag
        ({**_marked("inbound_mail"), "plan_pending_approval": True}, "inbound_mail"),
        # legacy flags keep the order the router always used: product, plan, user gate
        ({"_product_gate_pending": True, "plan_pending_approval": True}, PRODUCT_CLARIFICATION),
        ({"plan_pending_approval": True, "_user_gate_pending": "constraint"}, PLAN_APPROVAL),
        # a marker with no kind says nothing
        ({"pending_gate": {}}, None),
        ({"pending_gate": None}, None),
    ],
)
def test_which_gate_is_pending(extra, kind):
    assert pending_gate(extra) == kind


def test_setting_a_gate_leaves_no_legacy_flag_to_disagree_with_it():
    extra = with_gate({"plan_pending_approval": True, "keep": 1}, "constraint")
    assert extra == {"keep": 1, "pending_gate": {"kind": "constraint"}}


def test_clearing_a_gate_clears_the_marker_and_every_legacy_flag():
    extra = {**LEGACY[PLAN_APPROVAL], **LEGACY["inbound_mail"], **_marked("x"), "keep": 1}
    assert without_gate(extra) == {"keep": 1}


def test_the_writers_set_only_the_marker():
    s = Session(id="w").with_pending_gate(PLAN_APPROVAL)
    assert s.context.extra == _marked(PLAN_APPROVAL) and s.has_pending_approval()

    event = ToolApprovalEvent(
        tool_name="bash", risk_level="high", reason="r", fingerprint="f", allow_always=""
    )
    s = mark_tool_approval_pending(Session(id="w"), event)
    assert s.context.extra["pending_gate"] == {"kind": "tool_approval"}
    assert s.context.extra["_tool_approval_pending"]["fingerprint"] == "f"
    assert "_user_gate_pending" not in s.context.extra


# ── routing by kind, for the marker and for sessions saved with the old flags ──


@pytest.mark.parametrize(
    "mark", [lambda k: _marked(k), lambda k: LEGACY[k]], ids=["marker", "legacy"]
)
class TestRouting:
    def test_product_clarification_goes_back_to_that_state(self, mark):
        state, updated = _route(mark(PRODUCT_CLARIFICATION), "a web shop for shoes")
        assert isinstance(state, ProductGateState)
        assert pending_gate(updated.context.extra) is None

    @pytest.mark.parametrize("reply", ["approve", "  YES ", "lgtm"])
    def test_plan_approval_executes(self, mark, reply):
        state, updated = _route(mark(PLAN_APPROVAL), reply)
        assert isinstance(state, ExecutingState)
        assert updated.status is SessionStatus.RUNNING
        assert pending_gate(updated.context.extra) is None

    def test_plan_change_replans_with_the_request(self, mark):
        state, updated = _route(mark(PLAN_APPROVAL), "add a testing step")
        assert isinstance(state, PlanningState)
        assert updated.context.extra["_plan_modification_request"] == "add a testing step"
        assert pending_gate(updated.context.extra) is None

    @pytest.mark.parametrize("reply", ["", "   ", "\n"])
    def test_an_empty_reply_does_not_approve_the_plan(self, mark, reply):
        state, updated = _route(mark(PLAN_APPROVAL), reply)
        assert isinstance(state, PlanReviewState)  # shown again, not executed
        assert pending_gate(updated.context.extra) is None  # the state sets it again itself

    @pytest.mark.parametrize("gate", ["inbound_mail", "constraint"])
    def test_a_user_gate_approves_and_declines(self, mark, gate):
        state, updated = _route(mark(gate), "go")
        assert isinstance(state, ExecutingState) and pending_gate(updated.context.extra) is None
        state, updated = _route(mark(gate), "do not send anything")
        assert isinstance(state, PlanningState)
        assert updated.context.extra["_plan_modification_request"] == "do not send anything"
        assert pending_gate(updated.context.extra) is None


def test_no_gate_resumes_the_plan():
    state, _ = _route({}, "carry on")
    assert isinstance(state, ExecutingState)


# ── a new run does not inherit an old pause (M5-D3) ────────────────────────


class _Flow:
    async def run(self, prompt):
        if False:
            yield prompt

    def is_done(self):
        return True

    async def teardown(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra", [_marked(PLAN_APPROVAL), LEGACY[PLAN_APPROVAL]], ids=["marker", "legacy"]
)
async def test_starting_a_run_drops_a_pause_left_by_an_earlier_one(extra):
    cancelled = _session(extra, SessionStatus.CANCELLED)
    state_repo = AsyncMock()
    state_repo.load_session = AsyncMock(return_value=cancelled)
    runner = TaskRunner(state_repo=state_repo, event_bus=AsyncMock())
    seen: list[Session] = []

    def factory(s: Session):
        seen.append(s)
        return _Flow()

    await runner.start_session(cancelled, factory)
    await runner._tasks["t14"]

    assert seen and pending_gate(seen[0].context.extra) is None


@pytest.mark.asyncio
async def test_rerunning_a_failed_session_drops_its_stale_pause():
    failed = _session(_marked(PLAN_APPROVAL), SessionStatus.FAILED)
    state_repo = AsyncMock()
    # the first load is the failed row; the run's own reload finds it RUNNING again
    state_repo.load_session = AsyncMock(
        side_effect=[failed] + [failed.set_status(SessionStatus.RUNNING)] * 5
    )
    runner = TaskRunner(state_repo=state_repo, event_bus=AsyncMock())
    seen: list[Session] = []

    def factory(s: Session):
        seen.append(s)
        return _Flow()

    assert await runner.rerun_failed_session("t14", factory)
    await runner._tasks["t14"]

    assert seen and pending_gate(seen[0].context.extra) is None


# ── an empty reply at plan review asks again, through the prologue and the state ──


def _flow_for(session: Session) -> SimpleNamespace:
    """Just what begin_run and PlanReviewState touch of a PlanActFlow."""

    class _Assembler:
        async def assemble(self, **kwargs):
            return kwargs["tools"]

    flow = SimpleNamespace(
        _session=session,
        _log=logging.getLogger("t14"),
        _tracing_port=None,
        _sc_extractor=None,
        _behavioral_learner=None,
        _tool_assembler=_Assembler(),
        _tools=[],
        _summary_executor=None,
        _state_repo=None,
        _hooks=None,
        _misalignment_journal=None,
        _emit=AsyncMock(),
        _plan=None,
        state=None,
    )
    flow.set_state = lambda state: setattr(flow, "state", state)
    return flow


@pytest.mark.asyncio
async def test_an_empty_reply_pauses_at_plan_review_again_and_keeps_the_users_edits(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("weebot.core.output_path._PROJECT_ROOT", tmp_path.resolve())
    session = _session(_marked(PLAN_APPROVAL))
    plan_file.write(session.id, "T", ["the edited first step", "the edited second step"])
    flow = _flow_for(session)

    await begin_run(flow, "")

    assert isinstance(flow.state, PlanReviewState)  # not executed
    assert [s.description for s in flow._plan.steps] == [
        "the edited first step",
        "the edited second step",
    ]

    events = [e async for e in flow.state.execute(flow, "")]

    assert any(isinstance(e, WaitForUserEvent) for e in events)
    assert flow._session.status is SessionStatus.WAITING
    assert pending_gate(flow._session.context.extra) == PLAN_APPROVAL
    # the file the user edits still holds their steps (the review rewrites it from the plan)
    assert plan_file.read_steps(session.id) == [
        "the edited first step",
        "the edited second step",
    ]
