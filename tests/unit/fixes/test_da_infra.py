"""Scheduling, LLM failover, persistence and sub-agent cost defects (DA-15..DA-43)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from apscheduler.triggers.cron import CronTrigger

from weebot.scheduling.nl_cron import parse_schedule
from weebot.domain.models.cron_job import CronExpression
from weebot.scheduling.scheduler import ScheduledJob, SchedulingManager


@pytest.mark.parametrize("text", ["every 3 months", "every 90 minutes", "every 0 hours"])
def test_a_schedule_that_cannot_run_as_asked_is_refused(text):
    assert parse_schedule(text) is None


@pytest.mark.parametrize(
    "text,expr",
    [
        ("every 24 hours", "0 0 * * *"),
        ("every 60 minutes", "0 * * * *"),
        ("every 3 hrs", "0 */3 * * *"),
        ("every 30 mins", "*/30 * * * *"),
    ],
)
def test_interval_schedules_yield_a_valid_trigger(text, expr):
    assert parse_schedule(text)["cron_expression"] == expr
    CronTrigger(**CronExpression.parse(expr).trigger_fields())


def test_a_stored_every_24_hours_expression_still_loads():
    CronTrigger(**CronExpression.parse("0 */24 * * *").trigger_fields())


@pytest.mark.parametrize("text", ["daily", "1d", "@daily"])
def test_an_unknown_expression_is_not_silently_hourly(text):
    with pytest.raises(ValueError):
        CronExpression.parse(text).trigger_fields()


@pytest.mark.asyncio
async def test_a_saved_bad_schedule_does_not_stop_the_others_loading(tmp_path):
    jobs = tmp_path / "cron_jobs.json"
    jobs.write_text(json.dumps({"bad": {"schedule": "daily"}, "ok": {"schedule": "0 3 * * *"}}))
    mgr = SchedulingManager(db_path=tmp_path / "jobs.db")
    assert await mgr.load_cron_agent_jobs(jobs, container=object()) == 1
    assert mgr.get_job("ok") and not mgr.get_job("bad")


def _once(run_date: datetime, **fields) -> ScheduledJob:
    return ScheduledJob(
        job_id="o",
        name="o",
        trigger_type="once",
        trigger_config={"run_date": run_date.isoformat()},
        callable_name="cb",
        **fields,
    )


def _manager(tmp_path, ran: list) -> SchedulingManager:
    mgr = SchedulingManager(db_path=tmp_path / "jobs.db")

    async def cb():
        ran.append(1)

    mgr.register_callable("cb", cb)
    return mgr


async def _start_and_stop(mgr: SchedulingManager, wait: float = 0.5) -> None:
    await mgr.start()
    await asyncio.sleep(wait)
    await mgr.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,last_error", [("pending", None), ("failed", "interrupted"), ("failed", "cancelled")]
)
async def test_one_shot_missed_or_cut_off_runs_after_restart(tmp_path, status, last_error):
    ran: list = []
    mgr = _manager(tmp_path, ran)
    past = datetime.now(UTC) - timedelta(hours=1)
    await mgr._save_job(_once(past, status=status, last_error=last_error))
    await _start_and_stop(mgr)
    assert ran == [1]


@pytest.mark.asyncio
async def test_one_shot_killed_mid_run_runs_when_the_lease_ends(tmp_path, monkeypatch):
    monkeypatch.setattr("weebot.scheduling.scheduler._RUN_LEASE", timedelta(0))
    ran: list = []
    mgr = _manager(tmp_path, ran)
    now = datetime.now(UTC)
    await mgr._save_job(_once(now - timedelta(hours=1), status="running", last_run=now))
    await _start_and_stop(mgr, 1.8)
    assert ran == [1]


@pytest.mark.asyncio
async def test_completed_one_shot_never_runs_again(tmp_path):
    ran: list = []
    mgr = _manager(tmp_path, ran)
    await mgr._save_job(_once(datetime.now(UTC) - timedelta(hours=1)))
    await _start_and_stop(mgr)
    assert ran == [1]

    again = _manager(tmp_path, ran)  # the next process
    await again.start()
    await again.update_job("o", name="renamed")
    await again.pause_job("o")
    await again.resume_job("o")
    await asyncio.sleep(0.5)
    await again.stop()
    assert ran == [1]
    assert again.get_job("o").status == "completed"


@pytest.mark.asyncio
async def test_a_new_run_date_makes_a_finished_one_shot_pending(tmp_path):
    ran: list = []
    mgr = _manager(tmp_path, ran)
    await mgr._save_job(_once(datetime.now(UTC) - timedelta(hours=1)))
    await _start_and_stop(mgr)
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    job = await mgr.update_job("o", trigger_config={"run_date": later})
    assert job.status == "pending"


@pytest.mark.asyncio
async def test_rejected_update_keeps_job_scheduled(tmp_path):
    mgr = SchedulingManager(db_path=tmp_path / "jobs.db")
    mgr.scheduler.start()
    mgr.register_callable("cb", lambda: None)
    await mgr.create_job("j", "j", "cron", {"hour": "3"}, callable_name="cb")
    with pytest.raises(ValueError):
        await mgr.update_job("j", trigger_config={"hour": "99"})
    assert mgr.scheduler.get_job("j") is not None
    assert mgr.get_job("j").trigger_config == {"hour": "3"}
    mgr.scheduler.shutdown(wait=False)


async def _cron_agent_job(tmp_path, container) -> ScheduledJob:
    jobs = tmp_path / "cron_jobs.json"
    jobs.write_text(json.dumps({"c": {"name": "c", "schedule": "0 3 * * *", "prompt": "p"}}))
    mgr = SchedulingManager(db_path=tmp_path / "jobs.db")
    await mgr.load_cron_agent_jobs(jobs, container=container)
    await mgr._execute_job("c")
    return mgr.get_job("c")


@pytest.mark.asyncio
async def test_failed_cron_agent_run_is_not_recorded_completed(tmp_path):
    def boom(_):
        raise RuntimeError("LLM down")

    job = await _cron_agent_job(tmp_path, SimpleNamespace(get=boom))
    assert (job.status, job.error_count) == ("failed", 1)


@pytest.mark.asyncio
async def test_a_failure_the_runner_reports_as_text_is_a_failed_run(tmp_path, monkeypatch):
    async def run(self, job):
        return "\u26a0\ufe0f Cron job failed: LLM down"

    async def deliver(self, job, result):
        return None

    monkeypatch.setattr("weebot.application.services.cron_agent_runner.CronAgentRunner.run", run)
    monkeypatch.setattr(
        "weebot.application.services.cron_delivery_service.CronDeliveryService.deliver", deliver
    )
    job = await _cron_agent_job(tmp_path, SimpleNamespace(get=lambda _: None))
    assert job.status == "failed"


@pytest.mark.asyncio
async def test_hanging_direct_provider_falls_back():
    from weebot.application.ports.llm_port import LLMResponse
    from weebot.infrastructure.adapters.llm.direct_or_fallback_adapter import (
        DirectOrFallbackAdapter,
    )

    class Fake:
        _client = SimpleNamespace(api_key="k")

        def __init__(self, hang):
            self.hang = hang

        async def chat(self, messages, **kw):
            if self.hang:
                await asyncio.sleep(30)
            return LLMResponse(content="ok")

    composite = DirectOrFallbackAdapter(Fake(True), Fake(False))
    composite.primary_timeout = 0.05
    answer = await asyncio.wait_for(composite.chat([{"role": "user", "content": "hi"}]), 1)
    assert answer.content == "ok"


def test_the_factory_gives_the_direct_call_half_the_budget(monkeypatch):
    from weebot.infrastructure.adapters.llm import adapter_factory as af

    monkeypatch.setattr(af, "_has_direct_key", lambda name: True)
    monkeypatch.setattr(af, "_resolve_direct_key", lambda name: "sk-test")
    monkeypatch.setattr(af, "_ollama_enabled", lambda: False)
    monkeypatch.setattr(af, "_free_roles_enabled", lambda: False)
    adapter = af.AdapterFactory(enable_caching=False).create_adapter(
        "deepseek", api_key="sk-or", timeout=40.0
    )
    while not hasattr(adapter, "primary_timeout"):
        adapter = adapter._inner
    assert adapter.primary_timeout == 20.0


@pytest.mark.asyncio
async def test_get_neighbors_on_a_connected_node(tmp_path):
    from weebot.domain.models.knowledge_graph import KnowledgeEdge, KnowledgeNode
    from weebot.infrastructure.persistence.sqlite_knowledge_graph import SQLiteKnowledgeGraph

    kg = SQLiteKnowledgeGraph(db_path=str(tmp_path / "kg.db"))
    a = await kg.upsert_node(KnowledgeNode(id="a", label="technology", name="a"))
    b = await kg.upsert_node(KnowledgeNode(id="b", label="technology", name="b"))
    await kg.add_edge(KnowledgeEdge(source_id=a.id, target_id=b.id, relation="uses"))
    for node, other in ((a, b), (b, a)):
        found = await kg.get_neighbors(node.id)
        assert [n["id"] for n in found["nodes"]] == [other.id]
        assert found["edges"][0]["relation"] == "uses"


@pytest.mark.asyncio
@pytest.mark.parametrize("search", ["follow-up", 'say "hi', "C++"])
async def test_note_search_takes_punctuation_literally(tmp_path, search):
    from weebot.infrastructure.persistence.sqlite_tool_repo import SQLiteToolRepository

    repo = SQLiteToolRepository(db_path=str(tmp_path / "t.db"))
    await repo.save_note("note", 'follow-up: say "hi" in C++')
    assert await repo.query_notes(search=search)


@pytest.mark.asyncio
async def test_failed_sub_agent_spend_counts_against_budget():
    from weebot.domain.models.event import ErrorEvent
    from weebot.domain.models.sub_agent import SubAgentRole, SubAgentSpec
    from weebot.infrastructure.adapters.sub_agent_cost_tracker import SubAgentCostTracker
    from weebot.infrastructure.adapters.sub_agent_factory import SubAgentFactory

    class Flow:
        async def run(self, prompt):
            yield ErrorEvent(error="boom")

    meter = SimpleNamespace(link=lambda *a: None, spent=lambda sid: 0.40)
    tracker = SubAgentCostTracker(budget_usd=0.50)
    factory = SubAgentFactory(None, None, tracker, flow_factory=lambda *a: Flow(), cost_meter=meter)
    spec = SubAgentSpec(id="s", role=list(SubAgentRole)[0], prompt="p", description="d")
    await factory.spawn(spec)
    assert tracker.remaining_budget() == pytest.approx(0.10)
