"""Defect hunt 2027-01-01, D1, D2, D4-D6: cron agent jobs run, stop, and clean up as asked."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from weebot.application.cqrs.mediator import CommandResult, Mediator
from weebot.application.flows.plan_act_flow import PlanActFlow
from weebot.application.models.plan_act_flow_config import PlanActFlowConfig
from weebot.application.models.tool_collection import ToolCollection
from weebot.application.ports.llm_port import LLMPort
from weebot.application.services.cron_agent_runner import CronAgentRunner
from weebot.domain.models.cron_job import CronJobRecord
from weebot.domain.models.event import MessageEvent, PlanEvent, PlanStatus
from weebot.domain.models.plan import Plan, Step
from weebot.scheduling import cron_agent_store
from weebot.scheduling.scheduler import SchedulingManager


def _job(**fields) -> CronJobRecord:
    return CronJobRecord(
        **{"id": "j1", "name": "daily", "schedule": "0 9 * * *", "prompt": "sum the news", **fields}
    )


class _Tools:
    def __init__(self):
        self.closed = 0

    async def teardown(self):
        self.closed += 1


def _registry(tools):
    return SimpleNamespace(create_tool_collection=lambda role: tools)


class _Flow:
    """A flow that answers, or fails."""

    def __init__(self, error=None):
        self._error = error

    async def run(self, prompt):
        if self._error:
            raise self._error
        yield MessageEvent(role="assistant", message="done")


@pytest.fixture
def jobs_file(tmp_path, monkeypatch):
    path = tmp_path / "cron_jobs.json"
    monkeypatch.setattr(cron_agent_store, "CRON_JOBS_PATH", path)
    return path


# -- D1 -----------------------------------------------------------------------


def _planning_flow(session, sent):
    plan = Plan(title="t", steps=[Step(id="step-1", description="sum the news")])

    class _Mediator(Mediator):
        async def send(self, command):
            sent.append(type(command).__name__)
            if type(command).__name__ == "CreatePlanCommand":
                event = PlanEvent(status=PlanStatus.CREATED, plan=plan.model_dump(mode="json"))
                return CommandResult.ok({"events": [event.model_dump(mode="json")]})
            return CommandResult.fail("the step is not under test")

    async def chat(**kwargs):
        raise RuntimeError("no LLM in this test")

    llm = MagicMock(spec=LLMPort)
    llm.chat = chat
    return PlanActFlow(
        PlanActFlowConfig(
            llm=llm, tools=ToolCollection(), session=session, mediator=_Mediator()
        )
    )


async def test_a_cron_job_does_not_stop_for_plan_review():
    sent: list[str] = []
    runner = CronAgentRunner(flow_factory=lambda **kw: _planning_flow(kw["session"], sent))

    await runner.run(_job())

    assert "ExecuteStepCommand" in sent


async def test_a_flow_outside_a_cron_job_still_stops_for_plan_review():
    from weebot.domain.models.session import Session, SessionStatus

    sent: list[str] = []
    flow = _planning_flow(Session(id="s", user_id="u", agent_id="a"), sent)
    _ = [e async for e in flow.run("sum the news")]

    assert "ExecuteStepCommand" not in sent
    assert flow._session.status == SessionStatus.WAITING


# -- D2 -----------------------------------------------------------------------


async def _loaded(tmp_path, jobs_file, monkeypatch, ran):
    async def run(self, job):
        ran.append(job.id)
        return "ok"

    monkeypatch.setattr(CronAgentRunner, "run", run)
    cron_agent_store.add_job(_job())
    scheduler = SchedulingManager(db_path=tmp_path / "jobs.db")
    await scheduler.load_cron_agent_jobs(container=SimpleNamespace(get=lambda key: None))
    return scheduler


async def test_a_job_disabled_while_the_server_runs_does_not_run(tmp_path, jobs_file, monkeypatch):
    from cli.commands.cron_agent import cron_agent

    ran: list[str] = []
    scheduler = await _loaded(tmp_path, jobs_file, monkeypatch, ran)

    assert CliRunner().invoke(cron_agent, ["disable", "j1"]).exit_code == 0
    await scheduler._execute_job("j1")
    assert ran == []

    assert CliRunner().invoke(cron_agent, ["enable", "j1"]).exit_code == 0
    await scheduler._execute_job("j1")
    assert ran == ["j1"]


# -- D4 -----------------------------------------------------------------------


@pytest.mark.parametrize("model", ["vendor/some-model", None])
async def test_a_cron_job_runs_on_its_own_model(model):
    seen = {}

    def factory(**kw):
        seen.update(kw)
        return _Flow()

    await CronAgentRunner(flow_factory=factory).run(_job(model=model))

    assert seen.get("model") == model


# -- D5 -----------------------------------------------------------------------


def test_a_removed_cron_job_does_not_come_back_at_the_next_start(tmp_path, jobs_file, monkeypatch):
    import asyncio

    from cli.commands.scheduling import cron

    db = tmp_path / "jobs.db"
    real = SchedulingManager
    monkeypatch.setattr(
        "weebot.scheduling.scheduler.SchedulingManager", lambda *a, **k: real(db_path=db)
    )
    cron_agent_store.add_job(_job())
    cron_agent_store.add_job(_job(id="j2"))
    container = SimpleNamespace(get=lambda key: None)
    asyncio.run(real(db_path=db).load_cron_agent_jobs(container=container))

    result = CliRunner().invoke(cron, ["remove", "j1"])
    assert result.exit_code == 0, result.output

    restarted = real(db_path=db)
    asyncio.run(restarted.load_cron_agent_jobs(container=container))
    assert [j.job_id for j in restarted.list_jobs()] == ["j2"]
    assert list(json.loads(jobs_file.read_text(encoding="utf-8"))) == ["j2"]


# -- D6 -----------------------------------------------------------------------


@pytest.mark.parametrize("error", [None, RuntimeError("LLM down")])
async def test_a_cron_job_closes_its_tools(error):
    tools = _Tools()
    runner = CronAgentRunner(tool_registry=_registry(tools), flow_factory=lambda **kw: _Flow(error))

    await runner.run(_job())

    assert tools.closed == 1


async def test_a_failing_teardown_keeps_the_result():
    async def teardown():
        raise RuntimeError("browser already gone")

    runner = CronAgentRunner(
        tool_registry=_registry(SimpleNamespace(teardown=teardown)),
        flow_factory=lambda **kw: _Flow(),
    )
    assert await runner.run(_job()) == "done"


async def test_a_cancelled_cron_job_closes_its_tools():
    import asyncio

    tools, started = _Tools(), asyncio.Event()

    class _Slow:
        async def run(self, prompt):
            started.set()
            await asyncio.sleep(60)
            yield MessageEvent(role="assistant", message="late")

    runner = CronAgentRunner(tool_registry=_registry(tools), flow_factory=lambda **kw: _Slow())
    task = asyncio.create_task(runner.run(_job()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert tools.closed == 1


def test_removing_an_unknown_job_changes_nothing(tmp_path, jobs_file, monkeypatch):
    from cli.commands.scheduling import cron

    real = SchedulingManager
    monkeypatch.setattr(
        "weebot.scheduling.scheduler.SchedulingManager",
        lambda *a, **k: real(db_path=tmp_path / "jobs.db"),
    )
    cron_agent_store.add_job(_job())
    before = jobs_file.read_bytes()

    assert CliRunner().invoke(cron, ["remove", "nope"]).exit_code != 0
    assert jobs_file.read_bytes() == before
