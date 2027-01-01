"""The misalignment journal got a blank ``skill_gap`` row for every domain event.

``subscribe_domain`` delivers every domain event on a process-wide bus. The flow's handler
checked neither the type nor the session, and was never unsubscribed, so each finished flow
kept recording the events of later ones.
"""

from __future__ import annotations

import pytest

from weebot.application.flows.plan_act_flow import PlanActFlow
from weebot.application.models.plan_act_flow_config import PlanActFlowConfig
from weebot.application.models.tool_collection import ToolCollection
from weebot.domain.models.event import LLMCallCompleted, MessageEvent, SkillGapDetected
from weebot.domain.models.session import Session, SessionStatus
from weebot.infrastructure.event_bus import AsyncEventBus


class _Journal:
    def __init__(self) -> None:
        self.entries: list = []

    async def record(self, entry) -> None:
        self.entries.append(entry)

    async def get_recent(self, project_path, limit=5) -> list:
        return []


class _LLM:
    async def chat(self, **_kwargs):  # pragma: no cover - a call here is the failure
        raise AssertionError("the scripted state must not reach a model")


class _PublishingState:
    """One state that publishes the given domain events, then ends the run or raises."""

    def __init__(self, bus, events, error: Exception | None = None) -> None:
        self._bus, self._events, self._error = bus, events, error

    async def execute(self, context, _prompt):
        for event in self._events:
            await self._bus.publish_domain_event(event)
        yield MessageEvent(role="assistant", message="done")
        if self._error is not None:
            raise self._error
        context._session = context._session.set_status(SessionStatus.COMPLETED)


def _gap(session_id: str) -> SkillGapDetected:
    return SkillGapDetected(session_id=session_id, step_description="deploy it", best_score=0.1)


def _flow(bus, journal, session_id: str = "s-1") -> PlanActFlow:
    return PlanActFlow(
        PlanActFlowConfig(
            llm=_LLM(),
            tools=ToolCollection(),
            session=Session(id=session_id, status=SessionStatus.RUNNING),
            event_bus=bus,
            misalignment_journal=journal,
        )
    )


async def _run(flow, monkeypatch, state) -> None:
    async def _begin(started, prompt):
        started._state, started._run_span = state, None
        return prompt

    monkeypatch.setattr("weebot.application.flows.plan_act_flow.begin_run", _begin)
    async for _ in flow.run("task"):
        pass


def _gaps(journal) -> list[tuple[str, str]]:
    return [(e.session_id, e.step_description) for e in journal.entries if e.symptom == "skill_gap"]


@pytest.mark.asyncio
async def test_only_this_sessions_skill_gaps_are_recorded(monkeypatch):
    bus, journal = AsyncEventBus(), _Journal()
    events = [LLMCallCompleted(session_id="s-1", model="m"), _gap("another"), _gap("s-1")]

    await _run(_flow(bus, journal), monkeypatch, _PublishingState(bus, events))

    assert _gaps(journal) == [("s-1", "deploy it")]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, RuntimeError("boom")])
async def test_a_flow_stops_listening_when_its_run_ends(monkeypatch, error):
    bus, journal = AsyncEventBus(), _Journal()
    flow = _flow(bus, journal)
    state = _PublishingState(bus, [], error)
    if error is None:
        await _run(flow, monkeypatch, state)
    else:
        with pytest.raises(RuntimeError, match="boom"):
            await _run(flow, monkeypatch, state)

    await bus.publish_domain_event(_gap("s-1"))

    assert _gaps(journal) == []


@pytest.mark.asyncio
async def test_a_second_run_of_the_same_flow_records_each_gap_once(monkeypatch):
    bus, journal = AsyncEventBus(), _Journal()
    flow = _flow(bus, journal)
    await _run(flow, monkeypatch, _PublishingState(bus, []))
    flow._session = flow._session.set_status(SessionStatus.RUNNING)

    await _run(flow, monkeypatch, _PublishingState(bus, [_gap("s-1")]))

    assert _gaps(journal) == [("s-1", "deploy it")]
