"""A "yes" to a paused tool call runs that call and carries the step on.

On a real web task the step started from the beginning after each "Approve once": the model
wrote a slightly different command, the single-use grant did not match it, and it asked
again (8 pauses in one step, and an approved write that never ran). Each resume builds a
new ExecutorAgent, as ExecuteStepHandler does.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from weebot.application.agents.executor import ExecutorAgent
from weebot.application.cqrs.commands import ExecuteStepCommand
from weebot.application.cqrs.handlers.execute_step_handler import ExecuteStepHandler
from weebot.application.models.tool_collection import ToolCollection
from weebot.application.services.paused_steps import PausedSteps
from weebot.application.services.tool_approval import (
    FlowPauseApproval,
    record_flow_reply,
)
from weebot.application.services.tool_guards import GuardedTool, default_guard_chain
from weebot.domain.models.event import PlanEvent, StepEvent, ToolApprovalEvent
from weebot.domain.models.plan import Plan, PlanStatus, Step
from weebot.domain.models.session import Session
from weebot.infrastructure.persistence.in_memory_state_repo import InMemoryStateRepository
from weebot.tools.bash_tool import BashTool

_YES = frozenset({"yes"})


@dataclass
class _Reply:
    content: str = ""
    tool_calls: list = field(default_factory=list)


def _bash(*commands: str) -> _Reply:
    return _Reply(
        content="running",
        tool_calls=[
            {
                "id": f"call-{command}",
                "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": command})},
            }
            for command in commands
        ],
    )


class _Run:
    """One session: a scripted model, and a shell that records what really ran."""

    def __init__(self, *replies: _Reply) -> None:
        self.session = f"s-{uuid4()}"
        self.replies = list(replies)
        self.ran: list[str] = []
        self.prompts: list[list[dict]] = []
        self.step = Step(id="step-1", description="clean the folder")
        self.plan = Plan(title="t", steps=[self.step])

    async def execute_shell(self, script, **_):
        self.ran.append(script)
        return SimpleNamespace(
            timed_out=False, memory_killed=False, success=True, stdout="", stderr="",
            returncode=0, combined_output=f"did: {script}",
        )

    def executor(self, **_) -> ExecutorAgent:
        tool = GuardedTool.wrap(
            BashTool(sandbox=self), default_guard_chain(), "enforce", FlowPauseApproval()
        )
        agent = ExecutorAgent(llm=MagicMock(), tools=ToolCollection(tool))

        async def _cascade(messages, description):
            self.prompts.append(list(messages))
            return self.replies.pop(0)

        agent._cascade.call_with_cascade = _cascade
        return agent

    async def turn(self, user_input: str | None = None, step: Step | None = None) -> list:
        return [
            e
            async for e in self.executor().execute_step(
                self.plan, step or self.step, user_input, session_id=self.session
            )
        ]

    def answer(self, events: list, reply: str) -> bool:
        asked = next(e for e in events if isinstance(e, ToolApprovalEvent))
        pending = {"tool_name": asked.tool_name, "fingerprint": asked.fingerprint}
        return record_flow_reply(self.session, pending, reply, approve_tokens=_YES)


def _asked(events: list) -> list[str]:
    return [e.arguments["command"] for e in events if isinstance(e, ToolApprovalEvent)]


def _status(events: list) -> str:
    return [e.status.value for e in events if isinstance(e, StepEvent)][-1]


async def test_yes_runs_the_call_that_was_shown_and_goes_on_from_there():
    run = _Run(_bash("echo first"), _bash("rm -rf build"), _Reply(content="The folder is clean."))
    paused = await run.turn()
    assert _asked(paused) == ["rm -rf build"] and run.ran == ["echo first"]

    assert run.answer(paused, "yes")
    resumed = await run.turn("yes")

    assert run.ran == ["echo first", "rm -rf build"]
    assert _asked(resumed) == [] and _status(resumed) == "completed"
    # The model saw one conversation: both calls, each followed by its own result.
    tools = [m for m in run.prompts[-1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tools] == ["call-echo first", "call-rm -rf build"]
    assert "did: rm -rf build" in tools[-1]["content"]


async def test_two_calls_in_one_turn_are_asked_one_after_the_other():
    run = _Run(_bash("rm -rf a", "echo ok", "rm -rf b"), _Reply(content="Both are gone."))
    first = await run.turn()
    assert _asked(first) == ["rm -rf a"]
    run.answer(first, "yes")
    second = await run.turn("yes")
    assert _asked(second) == ["rm -rf b"]
    run.answer(second, "yes")
    done = await run.turn("yes")
    assert _status(done) == "completed"
    assert run.ran == ["echo ok", "rm -rf a", "rm -rf b"], "a call ran twice or not at all"
    assert len(run.prompts) == 2, "the model was asked again before the batch was finished"


async def test_without_a_grant_the_held_call_asks_again_and_does_not_run():
    run = _Run(_bash("rm -rf build"))
    await run.turn()
    again = await run.turn()
    assert _asked(again) == ["rm -rf build"] and run.ran == []


async def test_a_no_forgets_the_call():
    run = _Run(_bash("rm -rf build"), _Reply(content="Left the folder as it was."))
    paused = await run.turn()
    assert not run.answer(paused, "no")
    after = await run.turn()
    assert run.ran == [] and _asked(after) == []


async def test_a_replanned_step_with_the_same_id_starts_fresh():
    run = _Run(_bash("rm -rf build"), _Reply(content="Listed the files."))
    run.answer(await run.turn(), "yes")
    await run.turn(step=Step(id="step-1", description="list the files"))
    assert run.ran == []


async def test_the_handler_returns_the_results_from_before_the_pause():
    """The gates after a step judge all of it, not only what ran after the answer."""
    run = _Run(_bash("echo first"), _bash("rm -rf build"), _Reply(content="The folder is clean."))
    repo = InMemoryStateRepository()
    plan_event = PlanEvent(status=PlanStatus.CREATED, plan=run.plan.model_dump(mode="json"))
    await repo.save_session(Session(id=run.session, user_id="u").add_event(plan_event))
    handler = ExecuteStepHandler(repo, executor_factory=run.executor)
    command = ExecuteStepCommand(session_id=run.session, step_id="step-1", model="m", tools=[])

    paused = (await handler.handle(command)).data
    assert paused["events_before_pause"] == []
    asked = next(e for e in paused["events"] if e["type"] == "tool_approval")
    record_flow_reply(run.session, asked, "yes", approve_tokens=_YES)
    resumed = (await handler.handle(command)).data
    [before] = resumed["events_before_pause"]
    assert before["type"] == "tool" and "did: echo first" in before["result"]


def test_waiting_for_a_person_does_not_use_the_step_time():
    from weebot.application.agents.executor._loop_detectors import WallClockWrapUp

    now = [0.0]
    clock = WallClockWrapUp(100, 0.8, clock=lambda: now[0])
    now[0] = 500.0
    clock.exclude(450.0)
    assert clock.observe() is None
    now[0] = 540.0
    assert clock.observe() is not None


def test_the_store_keeps_one_step_per_session_and_a_bounded_number():
    store = PausedSteps(limit=2)
    step = Step(id="step-1", description="d")
    for session in ("a", "b", "c"):
        store.hold(session, SimpleNamespace(step_id="step-1", description="d"))
    assert store.take("a", step) is None
    assert store.take("c", step) is not None and store.take("c", step) is None
