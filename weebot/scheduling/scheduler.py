"""SchedulingManager - APScheduler-based task scheduling with persistence."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
import json
import logging
import re
from dataclasses import dataclass, asdict
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any
from collections.abc import Callable
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.date import DateTrigger

logger = logging.getLogger(__name__)


class JobStatus(Enum):
    """Status of a scheduled job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"


# What a run records as `last_error` when it never finished (shutdown, crash) rather than failed.
_CANCELLED = "cancelled"
_INTERRUPTED = "interrupted"
_RUN_LEASE = timedelta(minutes=30)  # how long a RUNNING row is believed before it is taken over


def _is_one_shot(job: ScheduledJob) -> bool:
    return job.trigger_type in (TriggerType.DATE.value, TriggerType.ONCE.value)


def _one_shot_is_over(job: ScheduledJob) -> bool:
    """A one-shot that completed, or that failed with an error of its own, is not run again on
    restart: re-running a failed command on every boot repeats its side effects. One that was
    cut off (shutdown, crash) never finished, so it still runs. Retry a failed one with
    update_job."""
    if job.status == JobStatus.COMPLETED.value:
        return True
    return job.status == JobStatus.FAILED.value and job.last_error not in (
        _CANCELLED,
        _INTERRUPTED,
    )


class TriggerType(Enum):
    """Type of trigger for job scheduling."""

    CRON = "cron"
    INTERVAL = "interval"
    DATE = "date"
    ONCE = "once"


def _aware_utc(value: datetime) -> datetime:
    """Rows written before job times were aware hold naive values; read them as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass
class ScheduledJob:
    """Represents a scheduled job."""

    job_id: str
    name: str
    description: str | None = None
    trigger_type: str = "cron"
    trigger_config: dict[str, Any] = None
    command: str | None = None  # Command to execute
    callable_name: str | None = None  # Name of callable to invoke
    status: str = "pending"
    created_at: datetime | None = None
    last_run: datetime | None = None
    next_run: datetime | None = None
    run_count: int = 0
    error_count: int = 0
    last_error: str | None = None
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.created_at is None:
            self.created_at = datetime.now(UTC)
        if self.trigger_config is None:
            self.trigger_config = {}

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        data = asdict(self)
        data["created_at"] = self.created_at.isoformat() if self.created_at else None
        data["last_run"] = self.last_run.isoformat() if self.last_run else None
        data["next_run"] = self.next_run.isoformat() if self.next_run else None
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScheduledJob:
        """Create from dictionary."""
        data = dict(data)
        for key in ("created_at", "last_run", "next_run"):
            if data.get(key):
                data[key] = _aware_utc(datetime.fromisoformat(data[key]))
        # Deserialize trigger_config if it's a JSON string
        if isinstance(data.get("trigger_config"), str):
            data["trigger_config"] = json.loads(data["trigger_config"])
        return cls(**data)


_WEEKDAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")


def _cron_weekdays(field: str) -> str:
    """A cron weekday field as names: cron counts from Sunday (0 or 7), APScheduler from Monday."""
    if not re.search(r"\d", field):
        return field
    field = re.sub(r"[a-z]+", lambda m: str(_WEEKDAYS.index(m.group())), field.lower())
    days: set[int] = set()
    for part in field.split(","):
        span, _, step = part.partition("/")
        low, _, high = ("0-6" if span == "*" else span).partition("-")
        days |= {d % 7 for d in range(int(low), int(high or low) + 1, int(step or 1))}
    if not days:
        raise ValueError(f"Invalid cron weekday field: {field!r}")
    return ",".join(_WEEKDAYS[d] for d in sorted(days))


def _parse_cron_expression(expr: str) -> dict:
    """Parse a cron expression into a dict of keyword args for CronTrigger.

    Supports standard 5-field cron expressions (min hour dom mon dow)
    and simple interval expressions like "30min", "1h", "2hours".
    """
    import re as _cron_re

    expr = expr.strip().lower()

    m = _cron_re.match(r"^(\d+)\s*(min|mins|m)$", expr)
    if m:
        return {"minute": f"*/{m.group(1)}"}
    m = _cron_re.match(r"^(\d+)\s*(h|hour|hours)$", expr)
    if m:
        return {"hour": f"*/{m.group(1)}"}

    parts = expr.split()
    if len(parts) == 5:
        return {
            "minute": parts[0],
            # "*/24" (saved by an older `cron schedule`) is midnight; APScheduler rejects it.
            "hour": "0" if parts[1] == "*/24" else parts[1],
            "day": parts[2],
            "month": parts[3],
            "day_of_week": _cron_weekdays(parts[4]),
        }
    if len(parts) == 6:
        return {
            "second": parts[0],
            "minute": parts[1],
            "hour": parts[2],
            "day": parts[3],
            "month": parts[4],
            "day_of_week": _cron_weekdays(parts[5]),
        }

    raise ValueError(f"Unrecognized cron expression: {expr!r}")


class SchedulingManager:
    """Manages scheduled jobs with APScheduler and SQLite persistence."""

    def __init__(self, db_path: Path | None = None) -> None:
        """Initialize scheduling manager.

        Args:
            db_path: Path to SQLite database for job persistence
        """
        self.db_path = db_path or Path.home() / ".weebot" / "jobs.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.scheduler = AsyncIOScheduler()
        self._callables: dict[str, Callable] = {}
        # Defence-in-depth: track currently executing job IDs so that
        # the update_job() race window (remove_job → re-add) cannot cause
        # double execution. APScheduler's max_instances=1 is the primary
        # guard at the scheduler level; this set is the secondary guard
        # inside _execute_job() for the edge case where a queued coroutine
        # was already dispatched before remove_job() was called.
        self._running_jobs: set = set()
        self._init_db()

    def _init_db(self) -> None:
        """Initialize database schema."""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT,
                    trigger_type TEXT NOT NULL,
                    trigger_config TEXT NOT NULL,
                    command TEXT,
                    callable_name TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_run TEXT,
                    next_run TEXT,
                    run_count INTEGER DEFAULT 0,
                    error_count INTEGER DEFAULT 0,
                    last_error TEXT,
                    enabled INTEGER DEFAULT 1
                )
            """)
            conn.commit()

    def register_callable(self, name: str, func: Callable) -> None:
        """Register a callable that can be triggered by scheduled jobs.

        Args:
            name: Name to register callable under
            func: Callable to register
        """
        self._callables[name] = func
        logger.info(f"Registered callable: {name}")

    async def create_job(
        self,
        job_id: str,
        name: str,
        trigger_type: str,
        trigger_config: dict[str, Any],
        command: str | None = None,
        callable_name: str | None = None,
        description: str | None = None,
        enabled: bool = True,
    ) -> ScheduledJob:
        """Create a new scheduled job.

        Args:
            job_id: Unique job identifier
            name: Human-readable job name
            trigger_type: Type of trigger (cron, interval, date, once)
            trigger_config: Configuration for trigger
            command: Command to execute (for bash/python)
            callable_name: Name of registered callable to invoke
            description: Job description
            enabled: When False the job is persisted but never scheduled.

        Returns:
            ScheduledJob instance
        """
        if not command and not callable_name:
            raise ValueError("Either command or callable_name must be provided")
        if enabled:
            self._create_trigger(trigger_type, trigger_config)  # a bad one must not leave a row

        job = ScheduledJob(
            job_id=job_id,
            name=name,
            description=description,
            trigger_type=trigger_type,
            trigger_config=trigger_config,
            command=command,
            callable_name=callable_name,
            status=JobStatus.PENDING.value,
            enabled=enabled,
        )

        # Store in database
        await self._save_job(job)

        # Schedule if enabled
        if job.enabled:
            await self._schedule_job(job)

        logger.info(f"Created job: {job_id} ({name})")
        return job

    async def update_job(self, job_id: str, **kwargs: Any) -> ScheduledJob:
        """Update a scheduled job.

        Args:
            job_id: Job to update
            **kwargs: Fields to update (name, trigger_config, enabled, etc.)

        Returns:
            Updated ScheduledJob instance
        """
        job = self.get_job(job_id)
        if not job:
            raise ValueError(f"Job not found: {job_id}")

        old_schedule = (job.trigger_type, job.trigger_config)
        for key, value in kwargs.items():
            if hasattr(job, key):
                setattr(job, key, value)
        new_schedule = (job.trigger_type, job.trigger_config) != old_schedule

        # A bad trigger raises here, with the live job and the row still untouched.
        if job.enabled or new_schedule:
            self._create_trigger(job.trigger_type, job.trigger_config)
        finished = (JobStatus.COMPLETED.value, JobStatus.FAILED.value)
        if new_schedule and _is_one_shot(job) and job.status in finished:
            job.status = JobStatus.PENDING.value  # a new run date is a new run

        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)

        # Save before scheduling: an overdue one-shot fires at once and reads the row.
        await self._save_job(job)

        if job.enabled:
            await self._schedule_job(job)

        logger.info(f"Updated job: {job_id}")
        return job

    async def delete_job(self, job_id: str) -> bool:
        """Delete a scheduled job.

        Args:
            job_id: Job to delete

        Returns:
            True if deleted, False if not found
        """
        job = self.get_job(job_id)
        if not job:
            return False

        # Unschedule
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)

        # Remove from database (offload to thread pool)
        def _delete():
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
                conn.commit()

        await asyncio.to_thread(_delete)

        logger.info(f"Deleted job: {job_id}")
        return True

    def get_job(self, job_id: str) -> ScheduledJob | None:
        """Get a job by ID.

        Args:
            job_id: Job ID to retrieve

        Returns:
            ScheduledJob if found, None otherwise
        """
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row:
                return ScheduledJob.from_dict(dict(row))
        return None

    def _run_db(self, func, *args, **kwargs):
        """Run a synchronous DB operation in a thread pool."""
        return asyncio.to_thread(lambda: func(*args, **kwargs))

    def list_jobs(
        self, status: str | None = None, enabled_only: bool = False
    ) -> list[ScheduledJob]:
        """List all jobs with optional filtering.

        Args:
            status: Filter by status (pending, running, completed, failed, paused)
            enabled_only: Only return enabled jobs

        Returns:
            List of ScheduledJob instances
        """
        query = "SELECT * FROM jobs WHERE 1=1"
        params: list[Any] = []

        if status:
            query += " AND status = ?"
            params.append(status)

        if enabled_only:
            query += " AND enabled = 1"

        query += " ORDER BY created_at DESC"

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(query, params).fetchall()
            return [ScheduledJob.from_dict(dict(row)) for row in rows]

    async def _schedule_job(self, job: ScheduledJob) -> None:
        """Schedule a job with APScheduler.

        Args:
            job: ScheduledJob to schedule
        """
        # Create trigger based on type
        trigger = self._create_trigger(job.trigger_type, job.trigger_config)
        options: dict[str, Any] = {}
        if _is_one_shot(job):
            if _one_shot_is_over(job):
                logger.info("One-shot job %s already ran — not scheduled", job.job_id)
                return
            options["misfire_grace_time"] = None  # a missed one still runs, however late
            running_elsewhere = job.status == JobStatus.RUNNING.value
            if running_elsewhere and job.job_id not in self._running_jobs and job.last_run:
                # Cut off by a crash: the run can be claimed only after the lease.
                retry_at = job.last_run + _RUN_LEASE + timedelta(seconds=1)
                if retry_at > trigger.run_date:
                    trigger = DateTrigger(run_date=retry_at)

        # Create job function
        async def job_wrapper() -> None:
            await self._execute_job(job.job_id)

        # Add to scheduler.
        # max_instances=1 is the primary guard: APScheduler will skip a new
        # invocation if the previous one hasn't finished yet.
        # coalesce=True merges missed executions (e.g. after sleep/suspend)
        # into a single catch-up run rather than firing N times.
        self.scheduler.add_job(
            job_wrapper,
            trigger=trigger,
            id=job.job_id,
            name=job.name,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            **options,
        )

        logger.info(f"Scheduled job: {job.job_id} with {job.trigger_type} trigger")

    def _create_trigger(self, trigger_type: str, config: dict[str, Any]) -> Any:
        """Create APScheduler trigger based on type.

        Args:
            trigger_type: Type of trigger (cron, interval, date, once)
            config: Trigger configuration

        Returns:
            APScheduler trigger instance
        """
        if trigger_type == TriggerType.CRON.value:
            # Cron trigger: config = {hour: 12, minute: 30, day_of_week: 'mon-fri'}
            return CronTrigger(**config)

        elif trigger_type == TriggerType.INTERVAL.value:
            # Interval trigger: config = {seconds: 300} or {hours: 1}
            return IntervalTrigger(**config)

        elif trigger_type == TriggerType.DATE.value:
            # Date trigger: config = {run_date: '2026-03-15 14:30:00'}
            run_date = config.get("run_date")
            if isinstance(run_date, str):
                run_date = datetime.fromisoformat(run_date)
            return DateTrigger(run_date=run_date)

        elif trigger_type == TriggerType.ONCE.value:
            # One-time execution
            run_date = config.get("run_date")
            if isinstance(run_date, str):
                run_date = datetime.fromisoformat(run_date)
            return DateTrigger(run_date=run_date)

        else:
            raise ValueError(f"Unknown trigger type: {trigger_type}")

    async def _execute_job(self, job_id: str) -> None:
        """Execute a scheduled job.

        Secondary concurrency guard: the _running_jobs set prevents double
        execution in the update_job() race window (the primary guard is
        max_instances=1 in APScheduler, set at add_job() time).

        Args:
            job_id: Job to execute
        """
        # Secondary guard: if this job is already executing (e.g. a queued
        # coroutine that survived a remove_job() + re-add() cycle), skip it.
        if job_id in self._running_jobs:
            logger.warning("Job %s already executing — skipping duplicate invocation", job_id)
            return

        job = self.get_job(job_id)
        if not job or not job.enabled:
            return
        if job.status == JobStatus.PAUSED.value:
            logger.info("Job %s is paused — skipping execution", job_id)
            return
        if _is_one_shot(job) and _one_shot_is_over(job):
            logger.info("One-shot job %s already ran — skipping", job_id)
            return

        self._running_jobs.add(job_id)
        # Bound before the try: a BaseException other than the ones caught below still
        # reaches the finally, which must record an end rather than read an unbound name.
        outcome: tuple[bool, str | None] = (False, _INTERRUPTED)
        claimed = False
        try:
            claimed = await self._record_run_start(job_id, datetime.now(UTC))
            if not claimed:
                logger.info("Job %s is running in another process or paused — skipping", job_id)
                return

            # Execute payload
            if job.callable_name:
                func = self._callables.get(job.callable_name)
                if func is None:
                    raise ValueError(f"Callable not registered: {job.callable_name}")
                if not callable(func):
                    raise TypeError(f"Registered callable is not callable: {job.callable_name}")
                if asyncio.iscoroutinefunction(func):
                    await func()
                else:
                    func()
                logger.info("Executed job callable: %s", job_id)
            elif job.command:
                # Fail closed instead of reporting false success.
                raise NotImplementedError(
                    "Command execution is not implemented in SchedulingManager; "
                    "register a callable_name for this job."
                )
            else:
                raise ValueError(f"Job {job_id} has neither callable_name nor command")

            outcome = (True, None)

        except asyncio.CancelledError:
            outcome = (False, _CANCELLED)
            raise

        except Exception as exc:
            logger.error("Job execution failed: %s: %s", job_id, exc)
            outcome = (False, str(exc))

        finally:
            self._running_jobs.discard(job_id)
            # Shielded so the cancel that brought us here does not also cancel the write.
            if claimed:  # a run another process owns is not ours to end
                await asyncio.shield(self._record_run_end(job_id, *outcome))

    async def _record_run_start(self, job_id: str, started: datetime) -> bool:
        """Claim the run: mark the row running, atomically. False when another process
        already runs it (the table is shared) or the job was paused after it was read.

        Touches only its run columns: a whole-row save of the snapshot read before the run
        would undo a pause, edit or delete made during it.

        shortcut: a RUNNING row older than _RUN_LEASE counts as abandoned by a crashed
        process and is taken over; a job that really runs longer is run twice. Upgrade to a
        heartbeat if jobs ever run for hours."""
        stale = (started - _RUN_LEASE).isoformat()

        def _write() -> bool:
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                cur = conn.execute(
                    "UPDATE jobs SET status = ?, last_run = ? WHERE job_id = ?"
                    " AND status != ? AND (status != ? OR last_run IS NULL OR last_run < ?)",
                    (
                        JobStatus.RUNNING.value,
                        started.isoformat(),
                        job_id,
                        JobStatus.PAUSED.value,
                        JobStatus.RUNNING.value,
                        stale,
                    ),
                )
                return cur.rowcount == 1

        return await asyncio.to_thread(_write)

    async def _record_run_end(self, job_id: str, ok: bool, error: str | None) -> None:
        """Record the outcome on the current row. A job paused while it ran stays paused;
        a job deleted while it ran stays deleted (the UPDATE matches no row)."""
        done = JobStatus.COMPLETED.value if ok else JobStatus.FAILED.value

        def _write() -> None:
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.execute(
                    "UPDATE jobs SET"
                    " status = CASE WHEN status = ? THEN status ELSE ? END,"
                    " run_count = run_count + ?, error_count = error_count + ?, last_error = ?"
                    " WHERE job_id = ?",
                    (JobStatus.PAUSED.value, done, int(ok), int(not ok), error, job_id),
                )

        await asyncio.to_thread(_write)

    async def _write_status(self, job_id: str, status: str, only_from: str | None = None) -> None:
        """Set the status column alone: a whole-row save of a snapshot read earlier would
        undo the run columns (run_count, last_error, last_run) written by a run meanwhile."""
        sql = "UPDATE jobs SET status = ? WHERE job_id = ?"
        args: tuple[str, ...] = (status, job_id)
        if only_from is not None:
            sql, args = sql + " AND status = ?", (*args, only_from)

        def _write() -> None:
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.execute(sql, args)

        await asyncio.to_thread(_write)

    async def _save_job(self, job: ScheduledJob) -> None:
        """Save job to database (offloaded to thread pool).

        Args:
            job: ScheduledJob to save
        """

        def _save():
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                job_dict = job.to_dict()
                # JSON-serialize trigger_config for storage
                if isinstance(job_dict.get("trigger_config"), dict):
                    job_dict["trigger_config"] = json.dumps(job_dict["trigger_config"])

                placeholders = ", ".join("?" * len(job_dict))
                cols = ", ".join(job_dict.keys())

                conn.execute(
                    f"INSERT OR REPLACE INTO jobs ({cols}) VALUES ({placeholders})",
                    tuple(job_dict.values()),
                )
                conn.commit()

        await asyncio.to_thread(_save)

    async def load_from_config(self, config_path: Path | None = None) -> int:
        """Sync job definitions from a YAML config file into the jobs table.

        New entries are created, and ids listed under ``retired_jobs`` are deleted. An
        existing entry gets only the fields the yaml changed since it was last applied,
        so an edit made at runtime (``schedule_tool`` update_job) survives a restart.

        Args:
            config_path: Path to jobs.yaml. Defaults to project config/jobs.yaml.

        Returns:
            Number of jobs created, updated or deleted.
        """
        if config_path is None:
            config_path = Path(__file__).resolve().parent.parent / "config" / "jobs.yaml"
        if not config_path.exists():
            logger.warning("Job config not found at %s", config_path)
            return 0

        try:
            import yaml

            text = await asyncio.to_thread(config_path.read_text)
            data = yaml.safe_load(text)

            applied = await asyncio.to_thread(self._applied_yaml_defs)
            record: dict[str, dict[str, Any] | None] = {}
            loaded = 0
            for job_def in data.get("jobs") or []:
                fields = {
                    "name": job_def["name"],
                    "description": job_def.get("description", ""),
                    "trigger_type": job_def["trigger_type"],
                    "trigger_config": job_def.get("trigger_config", {}),
                    "callable_name": job_def.get("callable_name"),
                    "enabled": bool(job_def.get("enabled", True)),
                }
                job_id = job_def["job_id"]
                record[job_id] = fields
                existing = self.get_job(job_id)
                if existing is None:
                    await self.create_job(job_id=job_id, **fields)
                    loaded += 1
                    continue
                # An edit in the yaml (enabled, interval) must reach the stored row, which
                # used to keep its first values forever; a field the yaml did not change
                # keeps whatever it was set to at runtime. A row with no applied record
                # (stored before records were kept) takes the yaml as it stands.
                last = applied.get(job_id)
                stored = {k: getattr(existing, k) for k in fields}
                stored["enabled"] = bool(stored["enabled"])
                changed = {
                    k: v
                    for k, v in fields.items()
                    if (last is None or last.get(k) != v) and stored[k] != v
                }
                if changed:
                    await self.update_job(job_def["job_id"], **changed)
                    loaded += 1
            # Jobs removed from the yaml are named here; the table also holds jobs made
            # in code and by users, so absence from the yaml alone is not a reason to delete.
            for job_id in data.get("retired_jobs") or []:
                record[job_id] = None
                if await self.delete_job(job_id):
                    loaded += 1
            await asyncio.to_thread(self._record_yaml_defs, record)
            logger.info("Loaded %d job changes from %s", loaded, config_path)
            return loaded
        except Exception as exc:
            logger.error("Failed to load jobs from config: %s", exc)
            return 0

    def _applied_yaml_defs(self) -> dict[str, dict[str, Any]]:
        """The jobs.yaml fields last applied to each job, by job id."""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS yaml_job_defs "
                "(job_id TEXT PRIMARY KEY, fields_json TEXT NOT NULL)"
            )
            rows = conn.execute("SELECT job_id, fields_json FROM yaml_job_defs").fetchall()
        return {job_id: json.loads(fields) for job_id, fields in rows}

    def _record_yaml_defs(self, record: dict[str, dict[str, Any] | None]) -> None:
        """Store the yaml fields just applied; None forgets a retired job."""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            for job_id, fields in record.items():
                if fields is None:
                    conn.execute("DELETE FROM yaml_job_defs WHERE job_id = ?", (job_id,))
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO yaml_job_defs (job_id, fields_json) VALUES (?, ?)",
                        (job_id, json.dumps(fields)),
                    )

    async def load_cron_agent_jobs(
        self, jobs_path: Path | None = None, container: Any = None
    ) -> int:
        """Schedule the cron agent jobs ``cron-agent create`` saved.

        Each enabled ``CronJobRecord`` in *jobs_path* becomes a cron job whose
        callable runs it through ``CronAgentRunner`` with *container*'s LLM,
        state repo, flow factory and tool registry. The caller passes its
        container (the web server's lifespan does); without one nothing loads.

        Args:
            jobs_path: Path to cron_jobs.json. Defaults to ~/.weebot/cron_jobs.json.
            container: The entry point's DI container.

        Returns:
            Number of cron agent jobs loaded.
        """
        if jobs_path is None:
            jobs_path = Path.home() / ".weebot" / "cron_jobs.json"
        if not jobs_path.exists():
            return 0
        if container is None:
            logger.warning("Cron agent jobs not loaded: no container was passed")
            return 0

        import json

        try:
            data = json.loads(await asyncio.to_thread(jobs_path.read_text, encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.error("Failed to read cron jobs from %s: %s", jobs_path, exc)
            return 0

        loaded = 0
        for job_id, job_data in data.items():
            if not job_data.get("enabled", True):
                continue
            # One callable per job: the scheduler calls a job's callable with
            # no arguments, so a shared one taking job_id raised TypeError.
            callable_name = f"cron_agent:{job_id}"
            self.register_callable(
                callable_name, self._cron_agent_callable(job_id, jobs_path, container)
            )
            schedule = job_data.get("schedule", "0 * * * *")
            try:
                trigger_config = _parse_cron_expression(schedule)
                if (existing := self.get_job(job_id)) is not None:
                    if existing.trigger_config != trigger_config:  # edited, or stored a day off
                        await self.update_job(job_id, trigger_config=trigger_config)
                    continue
                await self.create_job(
                    job_id=job_id,
                    name=job_data.get("name", job_id),
                    description=job_data.get("prompt", "")[:100],
                    trigger_type="cron",
                    trigger_config=trigger_config,
                    callable_name=callable_name,
                )
                loaded += 1
            except Exception as exc:
                logger.error("Failed to schedule cron agent job %s: %s", job_id, exc)

        logger.info("Loaded %d cron agent jobs from %s", loaded, jobs_path)
        return loaded

    @staticmethod
    def _record_cron_agent_run(jobs_path: Path, job_id: str, result: str) -> None:
        """Stamp one run on *job_id*'s record, from a fresh read and an atomic write.

        The file can change while a run is in flight (``cron-agent create`` or ``delete``),
        so the copy read before the run must not be written back.
        """
        import json

        from weebot.core.durable_state import write_text_atomic

        try:
            raw = json.loads(jobs_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.error("Cron jobs file %s unreadable, run not recorded: %s", jobs_path, exc)
            return
        record = raw.get(job_id)
        if record is None:
            return  # deleted while it ran
        record["last_run_at"] = datetime.now(UTC).isoformat()
        record["last_result"] = result[:500]
        record["run_count"] = record.get("run_count", 0) + 1
        write_text_atomic(jobs_path, json.dumps(raw, indent=2))

    @staticmethod
    def _cron_agent_callable(job_id: str, jobs_path: Path, container: Any):
        """An argument-less coroutine function that runs cron agent job *job_id*."""

        async def _run() -> None:
            import json

            from weebot.application.ports.llm_port import LLMPort
            from weebot.application.ports.state_repo_port import StateRepositoryPort
            from weebot.application.services.cron_agent_runner import CronAgentRunner
            from weebot.application.services.cron_delivery_service import CronDeliveryService
            from weebot.domain.models.cron_job import CronJobRecord

            try:
                raw = json.loads(await asyncio.to_thread(jobs_path.read_text, encoding="utf-8"))
                data = raw.get(job_id)
                if data is None:
                    logger.error("Cron job %s not found in %s", job_id, jobs_path)
                    return
                job = CronJobRecord(**{"id": job_id, **data})
                runner = CronAgentRunner(
                    llm=container.get(LLMPort),
                    state_repo=container.get(StateRepositoryPort),
                    # Was None: a scheduled job ran with no tools.
                    tool_registry=container.get("tool_registry"),
                    flow_factory=container.get("create_flow"),
                )
                result = await runner.run(job)
                await CronDeliveryService().deliver(job, result)
                await asyncio.to_thread(
                    SchedulingManager._record_cron_agent_run, jobs_path, job_id, result
                )
                # shortcut: CronAgentRunner reports its own failures and timeouts as result
                # text; have it raise (or return a status) and drop this prefix match.
                if result.startswith("\u26a0\ufe0f Cron job"):
                    raise RuntimeError(result)
            except Exception as exc:
                logger.error("Cron agent job %s failed: %s", job_id, exc)
                raise  # _execute_job records the run as failed

        return _run

    async def run_catch_up(self) -> int:
        """Run catch-up for missed scheduled jobs.

        Checks each enabled job: if its last_run is more than 2x the
        interval behind, it executes once immediately to catch up.
        Uses coalesce semantics — at most one catch-up run per job.

        Returns:
            Number of catch-up jobs executed.
        """
        caught_up = 0
        jobs = self.list_jobs(enabled_only=True)
        now = datetime.now(UTC)

        for job in jobs:
            if job.last_run is None:
                # Never run — skip catch-up (first run will happen on schedule)
                continue

            # Calculate expected interval in seconds
            interval_hours = job.trigger_config.get("hours", 0)
            interval_minutes = job.trigger_config.get("minutes", 0)
            interval_seconds = job.trigger_config.get("seconds", 0)
            total_seconds = interval_hours * 3600 + interval_minutes * 60 + interval_seconds

            if total_seconds <= 0:
                continue  # Cron-triggered jobs need different catch-up logic

            elapsed = (now - job.last_run).total_seconds()
            if elapsed > total_seconds * 2:
                logger.info(
                    "Catch-up: job '%s' last ran %.1f hours ago (interval: %.1f hrs)",
                    job.job_id,
                    elapsed / 3600,
                    total_seconds / 3600,
                )
                try:
                    await self._execute_job(job.job_id)
                    caught_up += 1
                except Exception as exc:
                    logger.warning("Catch-up execution failed for %s: %s", job.job_id, exc)

        if caught_up:
            logger.info("Catch-up complete: %d jobs executed", caught_up)
        return caught_up

    async def reconcile(self) -> None:
        """Make APScheduler match jobs.db: the table is the truth, the scheduler a projection.

        APScheduler keeps its jobs in memory, so after a restart it holds nothing. Safe to
        call any time: `_schedule_job` replaces an existing entry.
        """
        wanted: set[str] = set()
        for job in self.list_jobs(enabled_only=True):
            if job.status == JobStatus.PAUSED.value:
                continue
            if _is_one_shot(job) and _one_shot_is_over(job):
                continue  # a finished one-shot would fire again if re-added
            try:
                await self._schedule_job(job)
            except Exception as exc:
                logger.warning("Could not schedule job %s: %s", job.job_id, exc, exc_info=True)
                continue
            wanted.add(job.job_id)
        for scheduled in self.scheduler.get_jobs():
            if scheduled.id not in wanted:
                self.scheduler.remove_job(scheduled.id)
        logger.info("Scheduler reconciled: %d job(s) scheduled", len(wanted))

    async def start(self) -> None:
        """Start the scheduler, re-add persisted jobs, then run catch-up for missed jobs."""
        if not self.scheduler.running:
            self.scheduler.start()
            logger.info("Scheduler started")
            await self.reconcile()
            # Run catch-up for missed jobs
            await self.run_catch_up()

    async def stop(self) -> None:
        """Stop the scheduler."""
        if self.scheduler.running:
            self.scheduler.shutdown()
            logger.info("Scheduler stopped")

    async def pause_job(self, job_id: str) -> bool:
        """Pause a job (keep scheduled, but skip execution).

        Args:
            job_id: Job to pause

        Returns:
            True if paused, False if not found
        """
        job = self.get_job(job_id)
        if not job:
            return False

        await self._write_status(job_id, JobStatus.PAUSED.value)
        logger.info(f"Paused job: {job_id}")
        return True

    async def resume_job(self, job_id: str) -> bool:
        """Resume a paused job.

        Args:
            job_id: Job to resume

        Returns:
            True if resumed, False if not found
        """
        job = self.get_job(job_id)
        if not job:
            return False

        # A job resumed mid-run is running, not pending; _record_run_end settles it.
        status = JobStatus.RUNNING if job_id in self._running_jobs else JobStatus.PENDING
        # Pausing hides how a one-shot ended; if it ran for its date, restore that.
        if status is JobStatus.PENDING and _is_one_shot(job) and job.last_run:
            run_date = self._create_trigger(job.trigger_type, job.trigger_config).run_date
            if job.last_run >= run_date and job.last_error not in (_CANCELLED, _INTERRUPTED):
                status = JobStatus.COMPLETED if job.last_error is None else JobStatus.FAILED
        await self._write_status(job_id, status.value, only_from=JobStatus.PAUSED.value)

        # Reschedule if needed
        job = self.get_job(job_id)
        if job.enabled and not self.scheduler.get_job(job_id):
            await self._schedule_job(job)

        logger.info(f"Resumed job: {job_id}")
        return True

    def get_next_run_time(self, job_id: str) -> datetime | None:
        """Get next scheduled run time for a job.

        Args:
            job_id: Job to check

        Returns:
            Datetime of next run, or None if not scheduled
        """
        scheduled_job = self.scheduler.get_job(job_id)
        if scheduled_job:
            return scheduled_job.next_run_time
        return None


_process_scheduler: SchedulingManager | None = None


def process_scheduler() -> SchedulingManager:
    """The one SchedulingManager of this process, shared by the app (DI) and the schedule tool.

    They each made their own over the same jobs.db: a job the agent created went into a
    scheduler nobody had started, and starting it ran every job twice (`_running_jobs` only
    guards one instance).
    """
    global _process_scheduler
    if _process_scheduler is None:
        _process_scheduler = SchedulingManager()
    return _process_scheduler
