"""Cron job domain models — scheduled agent task definitions.

Extends the existing SchedulingManager's job model with agent-specific
fields: prompt, attached skills, toolset selection, delivery target,
and runtime limits.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime, UTC
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


_WEEKDAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")


def _cron_weekdays(field: str) -> str:
    """A cron weekday field as names: cron counts from Sunday (0 or 7), APScheduler from Monday."""
    if not re.search(r"\d", field):
        return field
    field = re.sub(r"[a-z]+", lambda m: str(_WEEKDAYS.index(m.group())), field)
    days: set[int] = set()
    for part in field.split(","):
        span, _, step = part.partition("/")
        low, _, high = ("0-6" if span == "*" else span).partition("-")
        days |= {d % 7 for d in range(int(low), int(high or low) + 1, int(step or 1))}
    if not days:
        raise ValueError(f"Invalid cron weekday field: {field!r}")
    return ",".join(_WEEKDAYS[d] for d in sorted(days))


@dataclass(frozen=True)
class CronExpression:
    """A schedule with its weekdays held as names, so the two day counts cannot be confused.

    Ranges are checked by the trigger that consumes ``trigger_fields()``.
    """

    second: str | None = None
    minute: str | None = None
    hour: str | None = None
    day: str | None = None
    month: str | None = None
    day_of_week: str | None = None

    @classmethod
    def parse(cls, text: str) -> CronExpression:
        """Read 5 fields (min hour dom mon dow), 6 (seconds first), or "30min" / "2h"."""
        text = text.strip().lower()
        if m := re.match(r"^(\d+)\s*(min|mins|m)$", text):
            return cls(minute=f"*/{m.group(1)}")
        if m := re.match(r"^(\d+)\s*(h|hour|hours)$", text):
            return cls(hour=f"*/{m.group(1)}")

        parts = text.split()
        if len(parts) == 5:
            minute, hour, day, month, weekdays = parts
            # "*/24" (saved by an older `cron schedule`) is midnight; APScheduler rejects it.
            hour = "0" if hour == "*/24" else hour
            second = None
        elif len(parts) == 6:
            second, minute, hour, day, month, weekdays = parts
        else:
            raise ValueError(f"Unrecognized cron expression: {text!r}")
        return cls(second, minute, hour, day, month, _cron_weekdays(weekdays))

    def trigger_fields(self) -> dict[str, str]:
        """Keyword arguments for APScheduler's CronTrigger."""
        return {name: value for name, value in asdict(self).items() if value is not None}


class DeliveryTargetType(str, Enum):
    """Where to deliver cron agent results."""

    TELEGRAM = "telegram"
    DISCORD = "discord"
    SLACK = "slack"
    FILE = "file"
    NONE = "none"


class DeliveryTarget(BaseModel):
    """Where and how to deliver cron agent results."""

    type: DeliveryTargetType = DeliveryTargetType.NONE
    destination: str | None = Field(
        default=None, description="Chat ID, channel ID, file path, etc."
    )
    format: str = Field(default="text", description="Delivery format: text, markdown, json")


class CronJobRecord(BaseModel):
    """A cron-scheduled agent task.

    Each record defines a job that spawns a PlanActFlow session with
    the specified prompt, skills, and toolsets at the scheduled interval.
    """

    id: str = Field(description="Unique job identifier")
    name: str = Field(description="Human-readable job name")
    schedule: str = Field(description="Cron expression or natural language schedule")
    prompt: str = Field(description="Task prompt for the agent session")
    attached_skills: list[str] = Field(default_factory=list, description="Skill names to inject")
    attached_toolsets: list[str] = Field(
        default_factory=list, description="Toolset names (e.g., 'admin', 'automation')"
    )
    model: str | None = Field(default=None, description="Model override for this job")
    provider: str | None = Field(default=None, description="Provider override")
    deliver_to: DeliveryTarget = Field(default_factory=DeliveryTarget)
    max_runtime_seconds: int = Field(default=300, ge=30, le=3600)
    enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_run_at: datetime | None = None
    last_result: str | None = None
    last_error: str | None = None
    run_count: int = 0
    error_count: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
