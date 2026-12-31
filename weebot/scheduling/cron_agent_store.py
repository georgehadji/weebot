"""The only reader and writer of ``cron_jobs.json``, the cron agent jobs.

The CLI and the scheduler share the file, so every change starts from a fresh
read and replaces the file in one step.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from apscheduler.triggers.cron import CronTrigger

from weebot.core.durable_state import write_text_atomic
from weebot.domain.models.cron_job import CronExpression, CronJobRecord

logger = logging.getLogger(__name__)

CRON_JOBS_PATH = Path.home() / ".weebot" / "cron_jobs.json"


def read_jobs(path: Path | None = None) -> dict[str, dict]:
    """The stored jobs by id. Raises ValueError for a damaged file and leaves it alone."""
    path = path or CRON_JOBS_PATH
    if not path.exists():
        return {}
    jobs = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(jobs, dict):
        raise ValueError(f"{path} does not hold a table of jobs")
    return jobs


def load_jobs(
    path: Path | None = None, on_damaged: Callable[[Path], None] | None = None
) -> dict[str, dict]:
    """``read_jobs``, but a damaged file is moved aside and reported to *on_damaged*."""
    path = path or CRON_JOBS_PATH
    try:
        return read_jobs(path)
    except ValueError as exc:
        # Set it aside: the next save would otherwise overwrite every job (F77).
        backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        path.replace(backup)
        logger.warning("Unreadable %s (%s); moved to %s", path, exc, backup)
        if on_damaged:
            on_damaged(backup)
        return {}


def save_jobs(jobs: dict[str, dict], path: Path | None = None) -> None:
    write_text_atomic(path or CRON_JOBS_PATH, json.dumps(jobs, indent=2, default=str))


def add_job(
    record: CronJobRecord,
    path: Path | None = None,
    on_damaged: Callable[[Path], None] | None = None,
) -> None:
    """Store *record*. Raises ValueError for a schedule the scheduler would refuse."""
    CronTrigger(**CronExpression.parse(record.schedule).trigger_fields())
    jobs = load_jobs(path, on_damaged)
    jobs[record.id] = record.model_dump(mode="json")
    save_jobs(jobs, path)


def record_run(job_id: str, result: str, path: Path | None = None) -> None:
    """Stamp one run on *job_id*'s record.

    The file can change while a run is in flight (``cron-agent create`` or ``delete``),
    so the copy read before the run must not be written back.
    """
    try:
        jobs = read_jobs(path)
    except (ValueError, OSError) as exc:
        logger.error("Cron jobs file unreadable, run of %s not recorded: %s", job_id, exc)
        return
    record = jobs.get(job_id)
    if record is None:
        return  # deleted while it ran
    record["last_run_at"] = datetime.now(UTC).isoformat()
    record["last_result"] = result[:500]
    record["run_count"] = record.get("run_count", 0) + 1
    save_jobs(jobs, path)
