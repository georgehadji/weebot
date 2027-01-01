"""Flow and executor decisions, one home each (defect hunt 2026-12-31, plan section D)."""

from __future__ import annotations

import itertools
import logging
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

from weebot.application.flows.states._step_outcome import StepRoute, route_step
from weebot.domain.models.session import Session, SessionStatus
from weebot.domain.models.session_budget import (
    BudgetDecision,
    BudgetState,
    budget_state,
    decide_budget,
    with_grant,
    with_refusal,
)

# ── D16: the cost limit ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("spent", "hard", "grants", "refused", "decision"),
    [
        (99.0, 0.0, 0, False, "allow"),  # no limit
        (99.0, 0.0, 0, True, "allow"),
        (2.4, 2.5, 0, False, "allow"),
        (2.4, 2.5, 0, True, "allow"),  # money left: the refusal is not in play
        (2.5, 2.5, 0, False, "ask"),
        (2.5, 2.5, 0, True, "stop"),
        (2.5, 2.5, 1, False, "allow"),
        (5.0, 2.5, 1, False, "ask"),
        (5.0, 2.5, 1, True, "stop"),
    ],
)
def test_the_budget_decision(spent, hard, grants, refused, decision):
    assert decide_budget(spent, hard, BudgetState(grants, refused)) is BudgetDecision(decision)


def test_the_budget_marker_replaces_the_old_keys():
    old = {"_budget_grants": 2, "_budget_refused": True, "other": 1}
    assert budget_state(old) == BudgetState(2, True)
    assert with_grant(old) == {"other": 1, "budget": {"grants": 3, "refused": False}}
    assert with_refusal(old) == {"other": 1, "budget": {"grants": 2, "refused": True}}
    assert budget_state({}) == BudgetState()


class _Flow:
    def __init__(self, meter, session):
        self._cost_meter, self._session, self._cost_hard_override = meter, session, None
        self._log, self.state = logging.getLogger("t"), None

    async def _emit(self, event):
        self._session = self._session.add_event(event)

    def set_state(self, state):
        self.state = state

    def _end_run_span(self):
        pass


_RESUME = """
import asyncio, logging, sys
from tests.unit.fixes.test_dh2_flows import _Flow
from weebot.application.flows.collaborators.session_budget import enforce_budget
from weebot.application.flows.flow_router import FlowRouter
from weebot.application.services import tool_approval as ta
from weebot.application.services.session_cost import SessionCostMeter
from weebot.domain.models.session import Session

async def main():
    session = Session.model_validate_json(sys.stdin.read())
    _, session = FlowRouter.resolve_initial_state(session, sys.argv[1], {})
    meter = SessionCostMeter(hard_usd=2.5)
    meter.add(session.id, 3.0)
    with ta.approval_scope(approval=ta.FlowPauseApproval()):
        for _ in range(2):  # a second pass must not ask again
            flow = _Flow(meter, session)
            paused = await enforce_budget(flow)
            session = flow._session
            print("paused" if paused else flow.state._termination_reason if flow.state else "ok")
asyncio.run(main())
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected"),
    [("yes", ["ok"] * 2), ("no", ["BUDGET_EXCEEDED: refused by the user"] * 2)],
)
async def test_a_budget_answer_holds_in_a_new_process(reply, expected):
    from weebot.application.flows.collaborators.session_budget import enforce_budget
    from weebot.application.services import tool_approval as ta
    from weebot.application.services.session_cost import SessionCostMeter

    meter = SessionCostMeter(hard_usd=2.5)
    meter.add("s-dh2", 3.0)
    flow = _Flow(meter, Session(id="s-dh2", status=SessionStatus.RUNNING))
    with ta.approval_scope(approval=ta.FlowPauseApproval()):
        assert await enforce_budget(flow)
    assert flow._session.status is SessionStatus.WAITING

    done = subprocess.run(
        [sys.executable, "-c", _RESUME, reply],
        input=flow._session.model_dump_json(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split("\n")[-3:-1] == expected


# ── D17: where a step goes next ──────────────────────────────────────


def test_every_step_route():
    routes = {
        # (failed, paused): (attended, AUTO without an approval floor)
        (False, False): (StepRoute.CHECK, StepRoute.CHECK),
        (False, True): (StepRoute.PAUSE, StepRoute.COMPLETE_UNASKED),
        (True, False): (StepRoute.FAIL, StepRoute.FAIL),
        (True, True): (StepRoute.PAUSE, StepRoute.FAIL),
    }
    for failed, paused, auto, floor in itertools.product((False, True), repeat=4):
        expected = routes[failed, paused][auto and not floor]
        got = route_step(failed=failed, paused=paused, auto=auto, human_floor=floor)
        assert got is expected, (failed, paused, auto, floor)


# ── D18: one shell splitter ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("command", "hidden"),
    [
        ("pytest -q 2>&1", False),
        ("pytest -q &> log.txt", False),
        ("pytest -q > log.txt 2>&1 | tail", True),
        ("pytest -q &", True),  # the shell answers 0 at once
        ("pytest -q &&\n ruff check .", False),
        ("pytest -q\n", False),
        ("pytest -q\necho done", True),
        ('pytest -k "a;b" && echo "x | y"', False),
    ],
)
def test_the_exit_code_check_reads_the_command_like_the_guards(command, hidden):
    from weebot.application.services.verification_evidence import hides_exit_code

    assert hides_exit_code(command) is hidden


def test_a_quoted_command_is_not_a_check():
    from weebot.application.services.verification_evidence import classify_verification_command

    assert classify_verification_command('echo "first; pytest -q"') is None


# ── D19: an edit alone fails no gate ─────────────────────────────────


@pytest.mark.asyncio
async def test_an_edit_does_not_fail_the_gate_sweep():
    from weebot.application.flows.states.verifying import VerifyingState
    from weebot.domain.models.event import ToolEvent

    edit = ToolEvent(
        tool_name="file_editor", function_args={"command": "str_replace"}, result="edited"
    )
    flow = NS(_session=Session(id="s").add_event(edit), _plan=None)
    assert await VerifyingState()._gate_sweep(flow, "done") == []


# ── D20, D21 ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_stopped_turn_carries_its_reason(monkeypatch):
    from weebot.application.agents.executor import _turn
    from weebot.domain.exceptions import LLMCapacityExhaustedError

    async def full(*_):
        raise LLMCapacityExhaustedError("no slot")

    monkeypatch.setattr(_turn, "call_with_recovery", full)
    executor = NS(
        _system_prompt="", _conversation_buffer=[], _session_constraints_block=None,
        _middleware_chain=None,
    )
    turn = await _turn.next_turn(executor, NS(id="1", description="d"))
    assert turn.stop and "no slot" in turn.error


def test_a_turn_sets_the_prompt_and_the_message():
    before = Session(id="s", context={"model": "m"})
    session = before.begin_turn("count the pears", message_id="m-1")
    assert session.context.last_prompt == "count the pears" and session.context["model"] == "m"
    assert [(e.id, e.role, e.message) for e in session.events] == [
        ("m-1", "user", "count the pears")
    ]
    assert before.context.last_prompt == "" and before.events == []
