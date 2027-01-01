"""Lifecycle bugs in the polling gateways, the scheduler and the circuit breaker.

- A polling gateway's stop() before start() raised AttributeError, and a second start()
  orphaned the first poll loop. Email polled a failing mailbox at a fixed interval.
- Scheduler pause/resume rewrote the whole row from a snapshot, and resume set PENDING on a
  job that was running. The schedule tool had its own SchedulingManager beside the app's.
- A HALF_OPEN circuit breaker let every caller through instead of one probe.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from weebot.core.circuit_breaker import BreakerState, CircuitBreaker
from weebot.interfaces.gateways.email import EmailAdapter
from weebot.interfaces.gateways.signal import SignalAdapter
from weebot.scheduling.scheduler import JobStatus, SchedulingManager, process_scheduler
from weebot.tools.schedule_tool import get_scheduler

# --- polling gateways --------------------------------------------------------------------


def _signal() -> SignalAdapter:
    return SignalAdapter(
        rest_url="http://x", account_number="+1", state_repo=MagicMock(), llm=MagicMock()
    )


async def test_stop_before_start_is_harmless():
    await _signal().stop()


async def test_a_second_start_does_not_start_a_second_loop():
    adapter = _signal()
    runs = 0
    gate = asyncio.Event()

    async def _loop():
        nonlocal runs
        runs += 1
        await gate.wait()

    adapter._poll_loop = _loop
    await adapter.start()
    await adapter.start()
    await asyncio.sleep(0)
    assert runs == 1
    await adapter.stop()
    await adapter.stop()  # twice is fine too
    assert adapter._poll_task is None


async def test_email_backs_off_on_a_failing_mailbox(monkeypatch):
    adapter = EmailAdapter(state_repo=MagicMock(), llm=MagicMock(), poll_interval_seconds=1.0)
    adapter._running = True

    async def _fail():
        raise OSError("imap down")

    adapter.receive_messages = _fail
    slept: list[float] = []

    async def _sleep(delay):
        slept.append(delay)
        if len(slept) >= 10:
            adapter._running = False

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    await adapter._poll_loop()
    assert min(slept) >= 1.0  # never below the configured interval
    assert slept[-1] > 5 * slept[0]  # grows instead of staying fixed


# --- scheduler ---------------------------------------------------------------------------


@pytest.fixture
async def manager(tmp_path):
    mgr = SchedulingManager(db_path=tmp_path / "jobs.db")
    await mgr.create_job("j", "J", "interval", {"seconds": 3600}, callable_name="cb")
    return mgr


async def test_pause_keeps_the_run_columns_a_run_wrote(manager):
    await manager._record_run_start("j", datetime.now(UTC))
    await manager.pause_job("j")
    await manager._record_run_end("j", ok=False, error="boom")
    job = manager.get_job("j")
    assert (job.status, job.error_count, job.last_error) == (JobStatus.PAUSED.value, 1, "boom")


async def test_resume_of_a_job_mid_run_says_running(manager):
    await manager.pause_job("j")
    manager._running_jobs.add("j")
    await manager.resume_job("j")
    assert manager.get_job("j").status == JobStatus.RUNNING.value


async def test_resume_leaves_a_job_that_is_not_paused_alone(manager):
    await manager._record_run_end("j", ok=True, error=None)
    await manager.resume_job("j")
    assert manager.get_job("j").status == JobStatus.COMPLETED.value


def test_the_schedule_tool_and_the_app_share_one_scheduler():
    from weebot.application.di import Container

    assert get_scheduler() is process_scheduler()
    container = Container()
    container.configure_defaults()
    assert container.build_scheduler() is process_scheduler()


# --- circuit breaker ---------------------------------------------------------------------


class _Clock:
    """A clock that moves only when the test says so; real pauses made these tests flaky."""

    now = 1000.0

    def __call__(self) -> float:
        return self.now


def _open_breaker(clock: _Clock) -> CircuitBreaker:
    return CircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=5,
        jitter_percent=0,
        enable_stagger=False,
        clock=clock,
    )


async def test_half_open_lets_one_probe_through():
    clock = _Clock()
    breaker = _open_breaker(clock)
    await breaker.record_failure("m")
    clock.now += 6
    first, second = await breaker.evaluate("m"), await breaker.evaluate("m")
    assert first.allowed and first.state == BreakerState.HALF_OPEN
    assert not second.allowed and second.reason == "Probe in flight"
    await breaker.record_success("m")
    assert (await breaker.evaluate("m")).state == BreakerState.CLOSED


async def test_a_probe_that_never_reports_does_not_wedge_the_breaker():
    clock = _Clock()
    breaker = _open_breaker(clock)
    await breaker.record_failure("m")
    clock.now += 6
    assert (await breaker.evaluate("m")).allowed  # the probe, which never reports back
    clock.now += 6
    assert (await breaker.evaluate("m")).allowed


# --- scheduler: restart and a second process ----------------------------------------------


async def _one_shot(mgr, job_id="once"):
    await mgr.create_job(job_id, "O", "once", {"run_date": "2999-01-01T00:00:00+00:00"},
                         callable_name="noop")


async def test_a_failed_one_shot_is_not_rerun_on_restart(manager):
    await _one_shot(manager)
    await manager._record_run_end("once", ok=False, error="boom")
    await manager.reconcile()
    assert manager.scheduler.get_job("once") is None
    assert manager.get_job("once").status == JobStatus.FAILED.value


async def test_a_one_shot_cut_off_by_shutdown_is_rerun_on_restart(manager):
    await _one_shot(manager)
    await manager._record_run_end("once", ok=False, error="cancelled")
    await manager.reconcile()
    assert manager.scheduler.get_job("once") is not None


async def test_a_second_process_cannot_claim_a_job_that_is_running(manager):
    now = datetime.now(UTC)
    assert await manager._record_run_start("j", now) is True
    other = SchedulingManager(db_path=manager.db_path)  # another process, same jobs.db
    assert await other._record_run_start("j", now) is False
    await manager._record_run_end("j", ok=True, error=None)
    assert await other._record_run_start("j", now) is True


async def test_a_run_abandoned_by_a_crashed_process_is_taken_over(manager):
    long_ago = datetime.now(UTC) - timedelta(hours=2)
    await manager._record_run_start("j", long_ago)
    assert await manager._record_run_start("j", datetime.now(UTC)) is True


async def test_a_job_paused_after_it_was_read_is_not_started(manager):
    await manager.pause_job("j")
    assert await manager._record_run_start("j", datetime.now(UTC)) is False
    assert manager.get_job("j").status == JobStatus.PAUSED.value
