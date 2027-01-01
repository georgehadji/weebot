"""Scheduling redesign behind D12, D13 and D36 (defect hunt of 2026-12-31)."""

from __future__ import annotations

import dataclasses
import json

import pytest
from click.testing import CliRunner

from weebot.domain.models.cron_job import CronExpression, CronJobRecord
from weebot.scheduling import cron_agent_store
from weebot.scheduling.nl_cron import parse_schedule
from weebot.scheduling.scheduler import ScheduledJob, SchedulingManager


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "cron_jobs.json"
    monkeypatch.setattr(cron_agent_store, "CRON_JOBS_PATH", path)
    return path


def _record(job_id="a", schedule="0 9 * * 1") -> CronJobRecord:
    return CronJobRecord(id=job_id, name=job_id, schedule=schedule, prompt="p")


# --- D12: CronExpression ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,fields",
    [
        (
            "0 9 * * 1-5",
            {"minute": "0", "hour": "9", "day": "*", "month": "*",
             "day_of_week": "mon,tue,wed,thu,fri"},
        ),
        (
            "5 0 */24 * * 0",
            {"second": "5", "minute": "0", "hour": "*/24", "day": "*", "month": "*",
             "day_of_week": "sun"},
        ),
        (
            "0 */24 * * *",
            {"minute": "0", "hour": "0", "day": "*", "month": "*", "day_of_week": "*"},
        ),
        ("30min", {"minute": "*/30"}),
        ("2 hours", {"hour": "*/2"}),
    ],
)
def test_parse_yields_trigger_fields(text, fields):
    assert CronExpression.parse(text).trigger_fields() == fields


@pytest.mark.parametrize("text", ["", "daily", "1 2 3 4", "1 2 3 4 5 6 7", "0 9 * * 9-8"])
def test_parse_refuses(text):
    with pytest.raises(ValueError):
        CronExpression.parse(text)


def test_a_cron_expression_is_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        CronExpression.parse("0 9 * * 1").day_of_week = "1"


def test_spoken_days_keep_their_order_as_names():
    parsed = parse_schedule("every Wednesday, Monday and Friday at 9am")
    assert parsed["cron_expression"] == "0 9 * * wed,mon,fri"
    assert parsed["description"] == "Wednesday, Monday, Friday at 09:00"


def test_the_word_month_is_not_a_monday():
    parsed = parse_schedule("every Friday this month at 9am")
    assert parsed["cron_expression"] == "0 9 * * fri"


@pytest.mark.parametrize(
    "text,expr",
    [
        ("every weekday at 9am", "0 9 * * mon-fri"),
        ("weekly on Sunday at 9am", "0 9 * * sun"),
        ("weekly", "0 9 * * mon"),
    ],
)
def test_natural_language_returns_day_names(text, expr):
    assert parse_schedule(text)["cron_expression"] == expr


# --- D13: one owner for cron_jobs.json ----------------------------------------------------


def test_add_job_keeps_the_other_jobs(store):
    cron_agent_store.add_job(_record("a"))
    cron_agent_store.add_job(_record("b"))
    assert list(cron_agent_store.load_jobs()) == ["a", "b"]
    assert sorted(p.name for p in store.parent.iterdir()) == ["cron_jobs.json"]


def test_add_job_refuses_what_the_scheduler_would_refuse(store):
    with pytest.raises(ValueError):
        cron_agent_store.add_job(_record(schedule="0 99 * * *"))
    assert not store.exists()


@pytest.mark.parametrize("damaged", ["{not json", "[1]"])
def test_a_damaged_file_is_kept_aside(store, damaged):
    store.write_text(damaged, encoding="utf-8")
    cron_agent_store.add_job(_record())
    (backup,) = store.parent.glob("cron_jobs.json.corrupt-*")
    assert backup.read_text(encoding="utf-8") == damaged
    assert list(cron_agent_store.load_jobs()) == ["a"]


def test_both_commands_add_through_the_store(store, monkeypatch):
    from cli.commands.cron_agent import cron_agent
    from cli.commands.scheduling import cron

    added = []
    monkeypatch.setattr(cron_agent_store, "add_job", lambda record, **_: added.append(record))
    CliRunner().invoke(cron_agent, ["create", "0 9 * * *", "one"], catch_exceptions=False)
    CliRunner().invoke(
        cron, ["schedule", "every day at 9am", "--task", "two"], catch_exceptions=False
    )
    assert [(r.prompt, r.attached_toolsets) for r in added] == [
        ("one", ["automation"]),
        ("two", ["automation"]),
    ]


def test_a_manual_run_keeps_changes_made_while_it_ran(store, monkeypatch):
    from cli.commands.cron_agent import cron_agent
    from weebot.interfaces import factories

    async def run(self, job):
        cron_agent_store.add_job(_record("b"))  # another process, mid-run
        return "done"

    class _Container:
        def get(self, key):
            return None

    monkeypatch.setattr("weebot.application.services.cron_agent_runner.CronAgentRunner.run", run)
    monkeypatch.setattr(factories, "shared_container", _Container)
    cron_agent_store.add_job(_record("a"))
    CliRunner().invoke(cron_agent, ["run", "a"], catch_exceptions=False)
    saved = json.loads(store.read_text(encoding="utf-8"))
    assert list(saved) == ["a", "b"]
    assert (saved["a"]["run_count"], saved["a"]["last_result"]) == (1, "done")


# --- D36: a shell command is refused by the scheduler ---------------------------------------


async def test_create_job_refuses_a_shell_command(tmp_path):
    mgr = SchedulingManager(db_path=tmp_path / "jobs.db")
    with pytest.raises(ValueError, match="cannot run a shell command"):
        await mgr.create_job("j", "J", "interval", {"seconds": 60}, command="echo hi")
    assert mgr.get_job("j") is None


async def test_update_job_cannot_make_a_command_job(tmp_path):
    mgr = SchedulingManager(db_path=tmp_path / "jobs.db")
    await mgr._save_job(ScheduledJob(job_id="j", name="J", trigger_config={"hour": 1}))
    with pytest.raises(ValueError, match="cannot run a shell command"):
        await mgr.update_job("j", command="echo hi")


@pytest.mark.parametrize("action", ["list_jobs", "get_job"])
async def test_a_stored_command_job_is_listed_as_cannot_run(tmp_path, monkeypatch, action):
    from weebot.tools import schedule_tool

    mgr = SchedulingManager(db_path=tmp_path / "jobs.db")
    await mgr._save_job(
        ScheduledJob(job_id="old", name="Old", trigger_config={"hour": 1}, command="echo hi")
    )
    monkeypatch.setattr(schedule_tool, "get_scheduler", lambda: mgr)
    result = await schedule_tool.ScheduleTool().execute(action=action, job_id="old")
    assert "cannot run" in result.output


def test_cron_list_says_cannot_run(tmp_path, monkeypatch):
    import asyncio

    from cli.commands.scheduling import cron
    from weebot.scheduling import scheduler

    mgr = SchedulingManager(db_path=tmp_path / "jobs.db")
    asyncio.run(mgr._save_job(ScheduledJob(job_id="old", name="Old", command="echo hi")))
    monkeypatch.setattr(scheduler, "SchedulingManager", lambda: mgr)
    result = CliRunner().invoke(cron, ["list"], catch_exceptions=False)
    assert "cannot run" in result.output
