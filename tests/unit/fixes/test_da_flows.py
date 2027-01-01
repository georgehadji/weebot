"""Defect audit 2026-12-31: DA-10, DA-11, DA-12, DA-13, DA-38, DA-45."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from weebot.application.agents.executor import ExecutorAgent
from weebot.application.agents.executor._error_handler import ReplyKind, classify_reply
from weebot.application.di import Container
from weebot.application.flows.states.base import StateId, new_state
from weebot.application.models.tool_collection import ToolCollection
from weebot.application.ports.event_bus_port import EventBusPort
from weebot.application.ports.llm_port import LLMPort, LLMResponse
from weebot.application.ports.state_repo_port import StateRepositoryPort
from weebot.domain.models.event import (
    ErrorEvent,
    MessageEvent,
    PlanEvent,
    PlanStatus,
    ToolEvent,
    ToolStatus,
)
from weebot.domain.models.plan import Plan, Step, StepStatus
from weebot.domain.models.session import Session, SessionStatus
from weebot.domain.models.tool_result import ToolResult
from weebot.interfaces import factories
from weebot.tools.debate import DebateTool
from weebot.tools.dispatch_agents import DispatchAgentsTool
from weebot.tools.workflow_orchestrator import WorkflowOrchestratorTool

ANSWER = "Sure. The bug is in auth.py line 12: the expiry check uses < instead of <=."


@pytest_asyncio.fixture(autouse=True)
async def _close_pools():
    yield
    from weebot.infrastructure.persistence.connection_pool import close_all_pools

    await close_all_pools()


def _session(sid="s"):
    return Session(id=sid, user_id="u", agent_id="a")


def _container(tmp_path):
    c = Container()
    c.configure_defaults(db_path=str(tmp_path / "s.db"))
    llm = MagicMock()
    c.register(LLMPort, lambda: llm)
    return c


# -- DA-10 --------------------------------------------------------------------


def test_dispatched_sub_agent_has_a_mediator(tmp_path, monkeypatch):
    from weebot.application.cqrs.mediator import Mediator

    mediator = MagicMock(spec=Mediator)
    c = _container(tmp_path)
    ports = {
        StateRepositoryPort: c.get(StateRepositoryPort),
        EventBusPort: c.get(EventBusPort),
        Mediator: mediator,
    }
    monkeypatch.setattr(factories, "_cached", lambda key: ports.get(key))

    flow = factories._get_flow_factory(MagicMock(spec=LLMPort))(_session("child"))

    assert flow._mediator is mediator
    assert flow._plan_review is False


async def test_a_sub_agent_does_not_stop_for_plan_review():
    flow, plan = _flow_with_new_plan(PlanStatus.CREATED)
    flow._plan_review = False
    flow._plan = plan
    flow.set_state = MagicMock()

    events = [e async for e in new_state(StateId.PLAN_REVIEW).execute(flow, "")]

    assert events == []
    assert flow.set_state.call_args.args[0].status == new_state(StateId.EXECUTING).status


async def test_planning_saves_a_new_session_before_the_plan_command(tmp_path):
    from weebot.application.flows.states.planning import PlanningState

    repo = _container(tmp_path).get(StateRepositoryPort)
    flow, _ = _flow_with_new_plan(PlanStatus.CREATED)
    flow._state_repo = repo
    send = flow._mediator.send
    found = []

    async def looking_up(command):
        found.append(await repo.load_session(command.session_id))
        return await send(command)

    flow._mediator.send = looking_up

    _ = [e async for e in PlanningState().execute(flow, "tidy the data folder please now")]

    assert found[0] is not None


def _flow(events, status=None):
    """A fake sub-agent flow factory: yields *events*, ends in *status* when given."""

    class _Flow:
        _session = (
            None if status is None
            else _session("x").set_status(SessionStatus.RUNNING).set_status(status)
        )

        async def run(self, prompt):
            for event in events:
                yield event

    return lambda session: _Flow()


@pytest.mark.parametrize(
    ("events", "status", "failed"),
    [
        ([ErrorEvent(error="no mediator")], SessionStatus.FAILED, 1),
        ([ErrorEvent(error="no mediator")], None, 1),
        ([MessageEvent(role="assistant", message="?")], SessionStatus.WAITING, 1),
        # An error the run recovered from is not a failure.
        ([ErrorEvent(error="retried")], SessionStatus.COMPLETED, 0),
    ],
)
async def test_dispatch_reports_failed_sub_agents(events, status, failed):
    tool = DispatchAgentsTool(flow_factory=_flow(events, status))

    result = await tool.execute(tasks=[{"task_id": "t1", "description": "d"}])

    assert result.data["failed"] == failed
    assert result.data["completed"] == 1 - failed


async def test_workflow_reports_failed_sub_agents():
    tool = WorkflowOrchestratorTool(
        flow_factory=_flow([ErrorEvent(error="no mediator")], SessionStatus.FAILED)
    )

    result = await tool.execute(tasks=[{"task_id": "t1", "description": "d", "deps": []}])

    assert result.data["success"] is False
    assert "no mediator" in result.data["failed"][0]["error"]


async def test_debate_with_no_sub_agent_result_is_an_error():
    tool = DebateTool(llm=MagicMock(), flow_factory=_flow([ErrorEvent(error="boom")]))

    result = await tool.execute(question="q")

    assert result.is_error
    assert "0 completed" in result.error


# -- DA-11 --------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        "The answer is 42.",
        "42",
        ANSWER,
        "I do not find any vulnerabilities in the 14 files I scanned.",
    ],
)
def test_real_answer_is_kept(reply):
    assert classify_reply(reply) is ReplyKind.ANSWER


async def test_answer_reaches_the_user():
    async def chat(**kwargs):
        return LLMResponse(content=ANSWER)

    llm = MagicMock(spec=LLMPort)
    llm.chat = chat
    executor = ExecutorAgent(llm=llm, tools=ToolCollection())
    step = Step(id="step-1", description="find the bug")

    messages = [
        e.message
        async for e in executor.execute_step(Plan(title="t", steps=[step]), step, session_id="s")
        if e.type == "message"
    ]

    assert messages == [ANSWER]


# -- DA-12 --------------------------------------------------------------------


def test_subagent_flow_can_change_state(tmp_path):
    flow = _container(tmp_path)._build_plan_act_flow_for_session(_session("child"))
    flow.set_state(new_state(StateId.PLANNING))


def test_skillopt_target_flow_can_change_state(tmp_path):
    flow = _container(tmp_path)._create_target_flow_factory()(_session("s1"))
    flow.set_state(new_state(StateId.PLANNING))


def test_transfer_flow_can_change_state(tmp_path):
    factory = _container(tmp_path)._create_transfer_flow_factory(str(tmp_path / "t.db"))
    factory(_session("s2")).set_state(new_state(StateId.PLANNING))


# -- DA-13 --------------------------------------------------------------------


@pytest.mark.parametrize("breaker", ["policy", "denial"])
async def test_step_stopped_by_a_refusal_loop_is_not_marked_failed(monkeypatch, breaker):
    from weebot.application.services.tool_approval import DENIAL_DATA_KEY

    calls = {"n": 0}

    async def chat(**kwargs):
        calls["n"] += 1
        call = {
            "id": f"c{calls['n']}",
            "type": "function",
            "function": {"name": "bash", "arguments": f'{{"command": "x{calls["n"]}"}}'},
        }
        return LLMResponse(content="", tool_calls=[call])

    llm = MagicMock(spec=LLMPort)
    llm.chat = chat
    executor = ExecutorAgent(llm=llm, tools=ToolCollection())

    async def batch(tool_calls):
        if breaker == "policy":  # the same policy error class, repeated
            return [
                ToolResult.error_result(f"Command blocked: denied by policy ({c['id']})")
                for c in tool_calls
            ]
        return [  # successful-looking results flagged as refused: only the breaker trips
            ToolResult(output=f"refused {c['id']}", data={DENIAL_DATA_KEY: True})
            for c in tool_calls
        ]

    monkeypatch.setattr(executor._tool_executor, "execute_tool_batch", batch)
    executor._trajectory_monitor = None
    step = Step(id="step-1", description="clean the folder")
    plan = Plan(title="t", steps=[step, Step(id="step-2", description="report")])
    session = _session(f"da13-{breaker}").add_event(
        PlanEvent(status=PlanStatus.CREATED, plan=plan.model_dump())
    )

    kinds = []
    async for event in executor.execute_step(plan, step, session_id=session.id):
        session = session.add_event(event)
        kinds.append(event.type)

    assert "wait_for_user" in kinds, "precondition: the step paused"
    assert session.get_last_plan().get_next_step().id == "step-1"


# -- DA-38 --------------------------------------------------------------------


def _flow_with_new_plan(event_status):
    """A PlanActFlow holding an old approval, whose mediator returns a fresh plan."""
    from weebot.application.cqrs.mediator import CommandResult, Mediator
    from weebot.application.flows.plan_act_flow import PlanActFlow
    from weebot.application.models.plan_act_flow_config import PlanActFlowConfig

    plan = Plan(title="t", steps=[Step(id="step-1", description="drop the database")])

    class _Mediator(Mediator):
        async def send(self, command):
            event = PlanEvent(status=event_status, plan=plan.model_dump(mode="json"))
            return CommandResult.ok({"events": [event.model_dump(mode="json")]})

    async def chat(**kwargs):
        raise RuntimeError("no LLM in this test")

    llm = MagicMock(spec=LLMPort)
    llm.chat = chat
    session = _session("da38").set_fact("constraint_gate_ack:step-1", True)
    flow = PlanActFlow(
        PlanActFlowConfig(llm=llm, tools=None, session=session, mediator=_Mediator())
    )
    return flow, plan


async def test_a_new_plan_drops_constraint_approvals():
    from weebot.application.flows.states.planning import PlanningState

    flow, _ = _flow_with_new_plan(PlanStatus.CREATED)

    _ = [e async for e in PlanningState().execute(flow, "tidy the data folder please now")]

    assert flow._plan is not None
    assert not flow._session.get_fact("constraint_gate_ack:step-1")


async def test_a_revised_plan_drops_constraint_approvals():
    from weebot.application.flows.states.updating import UpdatingState

    flow, plan = _flow_with_new_plan(PlanStatus.UPDATED)
    flow._plan = plan.update_step_status("step-1", StepStatus.COMPLETED)

    _ = [e async for e in UpdatingState().execute(flow, "")]

    assert not flow._session.get_fact("constraint_gate_ack:step-1")


# -- DA-45 --------------------------------------------------------------------


async def test_trajectory_carries_the_run_metrics():
    from weebot.application.harness.metrics import UsageTally
    from weebot.application.harness.runner import BenchmarkRunner
    from weebot.domain.models.benchmark_task import SamplePair, WeebotTask

    tally = UsageTally()

    class _Flow:
        def __init__(self, session):
            self._session = session

        async def run(self, prompt):
            await tally.on_domain_event(
                MagicMock(
                    type="llm_call_completed",
                    session_id=self._session.id,
                    prompt_tokens=10,
                    completion_tokens=5,
                    cost=0.25,
                )
            )
            yield ToolEvent(
                tool_call_id="c1",
                tool_name="bash",
                function_name="bash",
                function_args={},
                status=ToolStatus.CALLED,
            )

    runner = BenchmarkRunner(flow_factory=_Flow, usage=tally)
    task = WeebotTask(task_id="t", description="", samples=(SamplePair("p", "1"),))

    summary = await runner.run_to_trajectory(task, 0)

    assert (summary.tool_call_count, summary.total_tokens, summary.total_cost) == (1, 15, 0.25)
