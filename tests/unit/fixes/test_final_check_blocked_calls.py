"""The final check failed a correct run because a README it read contains "blocked".

The gate looked for the word in every tool result, so reading such a file counted as a
blocked command. The page showed nothing of it, so a real failure was hidden as well.
"""

from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from weebot.application.flows.states._final_check import failed_check_notice, unresolved_blocks
from weebot.application.flows.states.verifying import VerifyingState
from weebot.domain.models.event import MessageEvent, ToolEvent, ToolStatus
from weebot.domain.models.plan import Plan, Step, StepStatus
from weebot.domain.models.session import Session

BLOCKED = "ERROR: Command blocked by BashGuard: removes files."


def _call(tool: str, result: str, *, error: bool = False) -> ToolEvent:
    return ToolEvent(tool_name=tool, status=ToolStatus.CALLED, result=result, is_error=error)


async def _sweep(*events: ToolEvent) -> list[str]:
    session = Session(id="s")
    for event in events:
        session = session.add_event(event)
    return await VerifyingState()._gate_sweep(NS(_session=session, _plan=None), "done")


@pytest.mark.asyncio
async def test_reading_a_file_that_says_blocked_fails_no_gate():
    readme = "Dangerous commands are blocked by BashGuard."
    assert await _sweep(_call("file_editor", readme), _call("powershell", readme)) == []


@pytest.mark.asyncio
async def test_a_failed_command_whose_output_says_blocked_fails_no_gate():
    assert await _sweep(_call("bash", "ERROR: 1 task is blocked", error=True)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        BLOCKED,
        "ERROR: Command denied by policy: writes outside the workspace",
        "ERROR: Security Error: encoded command. Layer 2 triggered.",
        "ERROR: Outbound action blocked — requires human approval. Tool 'http' was stopped",
    ],
)
async def test_a_blocked_call_still_fails_the_gate(result):
    assert await _sweep(_call("bash", result, error=True)) == ["blocked_commands:bash"]


def test_a_later_call_that_worked_resolves_the_block():
    # The old test for "worked" needed the word "success" in the output.
    assert unresolved_blocks([_call("bash", BLOCKED, error=True), _call("bash", "ok")]) == []


def test_an_announced_call_has_not_worked():
    announced = ToolEvent(tool_name="bash", status=ToolStatus.CALLING)
    assert unresolved_blocks([announced, _call("bash", BLOCKED, error=True)]) == ["bash"]


def test_the_notice_says_what_failed_in_words():
    notice = failed_check_notice(
        ["blocked_commands:bash,powershell", "accuracy:test run reported failure"]
    )
    assert "a blocked call never ran (bash, powershell); test run reported failure" in notice


@pytest.mark.parametrize("gates", [[], ["token_budget_exceeded"]])
def test_no_notice_when_the_result_has_no_problem(gates):
    assert failed_check_notice(gates) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("gates, told", [(["unresolved_errors"], 1), ([], 0)])
async def test_a_failed_gate_reaches_the_conversation(monkeypatch, gates, told):
    flow = MagicMock(_verifier_llm=None, _workspace_snapshots=None, _hooks=None)
    flow._event_store = None
    flow._session = Session(id="s")
    flow._session.context.extra["gate_failures"] = ["blocked_commands:bash"]  # an earlier run
    flow._plan = Plan(
        goal="g", steps=[Step(description="d", status=StepStatus.COMPLETED, result="r")]
    )
    flow._emit = AsyncMock()
    scores = '{"correctness": 5, "completeness": 5, "specificity": 5, "restraint": 5}'
    replies = [MagicMock(content=r) for r in ("Did it work?", "It worked.", "YES", scores)]
    flow._llm.chat = AsyncMock(side_effect=replies)
    state = VerifyingState()
    monkeypatch.setattr(state, "_gate_sweep", AsyncMock(return_value=gates))

    events = [e async for e in state.execute(flow)]

    notices = [e for e in events if isinstance(e, MessageEvent)]
    assert len(notices) == told == flow._emit.await_count
    if told:
        assert "an error was not resolved" in notices[0].message
