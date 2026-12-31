"""Session domain model — tracks a conversation/task lifecycle."""

from __future__ import annotations

from datetime import datetime, UTC
from enum import Enum, StrEnum
import logging
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from .plan import Plan
from .event import AgentEvent, PlanEvent, StepEvent
from .pending_gate import PLAN_APPROVAL, pending_gate, with_gate, without_gate
from weebot.domain.services.session_memory import SessionMemory

logger = logging.getLogger(__name__)


class SessionAction(StrEnum):
    """What a caller may do to a session through the API, by its status (see ``_ALLOWED``)."""

    RUN = "run"  # start it, or start it again after a failure
    STEER = "steer"  # add guidance to a running flow
    RESUME = "resume"  # answer the question or approval a waiting session asked for
    CANCEL = "cancel"  # stop it


# The `context.extra` key that holds why a FAILED session failed (written by the flow and the
# task runner, read by the task runner and the API).
FAILURE_REASON_KEY = "failure_reason"


class IllegalTransition(ValueError):
    """A status change the lifecycle table does not allow (see ``_TRANSITIONS``)."""


class SessionStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"  # stopped on request; not an error

    def allows(self, action: SessionAction) -> bool:
        return action in _ALLOWED[self]

    @classmethod
    def allowing(cls, action: SessionAction) -> frozenset[SessionStatus]:
        """The statuses that allow *action*, for a conditional write."""
        return frozenset(s for s in cls if action in _ALLOWED[s])

    @property
    def allowed_actions(self) -> list[str]:
        """The actions this status allows, in a fixed order, for API responses."""
        return [a.value for a in SessionAction if a in _ALLOWED[self]]


# The session lifecycle in one place: which action each status allows. The API guards read
# it and responses list it, so the UI and agents need not guess. A message (POST /input) is
# accepted in every status; the flow router decides what it means.
_ALLOWED: dict[SessionStatus, frozenset[SessionAction]] = {
    SessionStatus.PENDING: frozenset({SessionAction.RUN, SessionAction.CANCEL}),
    SessionStatus.RUNNING: frozenset({SessionAction.STEER, SessionAction.CANCEL}),
    SessionStatus.WAITING: frozenset({SessionAction.RESUME, SessionAction.CANCEL}),
    SessionStatus.COMPLETED: frozenset(),
    SessionStatus.FAILED: frozenset({SessionAction.RUN}),
    SessionStatus.CANCELLED: frozenset({SessionAction.RUN}),
}


class FactSource(str, Enum):
    """Where a session fact's value came from — LongHorizon-Harness E3.

    EXECUTOR facts are unverified claims made during a step; AUDIT facts
    have passed StepEvidenceAuditor; USER facts came from the human.
    """

    EXECUTOR = "executor"
    AUDIT = "audit"
    USER = "user"


class Fact(BaseModel):
    """A session fact value plus its provenance.

    Lives as the *value* in ``SessionContext.facts`` (not a parallel dict) —
    consumers that only care about the value keep using ``get_fact``/
    ``get_facts``, which unwrap this transparently.
    """

    model_config = ConfigDict(frozen=True)

    value: Any
    source: FactSource = FactSource.EXECUTOR
    verified_by: str | None = None


class SessionContext(BaseModel):
    """Typed session context.

    Known fields are explicit.  Extra keys from legacy/project-specific
    code are captured in ``extra`` and accessible via ``.get(key, default)``.

    The ``original_task`` field stores the first substantive prompt so
    that short follow-ups ("proceed", "yes") can be enriched with it.
    The ``trace_id`` field stores a unique identifier for distributed
    tracing across agents, workflows, and log entries.
    """

    skill_name: str = ""
    skill_content: str = ""
    skill_version: int = 0
    original_task: str = Field(default="", alias="_original_task")
    last_prompt: str = ""
    facts: dict[str, Fact] = Field(default_factory=dict)
    archived: bool = False
    archived_at: str | None = None
    archive_ttl_days: int = 30
    trace_id: str = Field(
        default="",
        description="Distributed trace ID propagated through StructuredLogger for observability (C3)",
    )
    detected_language: str = Field(
        default="", description="ISO 639-1 language code detected from user input (Enhancement 7)"
    )
    meta_notes: list[str] = Field(
        default_factory=list,
        description="Post-task meta-analysis notes injected into future planning cycles (HyperAgents Enhancement 1)",
    )
    extra: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(populate_by_name=True)

    @staticmethod
    def _cap_facts_dict(facts: dict[str, Any]) -> dict[str, Any]:
        """Evict oldest entries when facts exceed the 100-entry limit."""
        max_facts = 100
        if len(facts) > max_facts:
            keys = list(facts.keys())
            overflow = len(keys) - max_facts
            for k in keys[:overflow]:
                del facts[k]
        return facts

    @field_validator("facts", mode="before")
    @classmethod
    def _wrap_legacy_facts(cls, v: Any) -> Any:
        """Wrap bare values from pre-E3 sessions as EXECUTOR-sourced Facts.

        Sessions persisted before provenance tracking store raw values
        (str/int/bool/...) directly; a dict shaped like ``{"value": ...}``
        is a Fact already round-tripping through JSON and is left for
        Pydantic to validate normally.
        """
        if not isinstance(v, dict):
            return v
        wrapped: dict[str, Any] = {}
        for k, raw in v.items():
            if isinstance(raw, (Fact, dict)):
                wrapped[k] = raw
            else:
                wrapped[k] = {"value": raw, "source": FactSource.EXECUTOR}
        return wrapped

    @model_validator(mode="before")
    @classmethod
    def _coerce_from_dict(cls, data: Any) -> Any:
        """Accept plain dict (old serialized format) and extract known fields."""
        if isinstance(data, cls):
            return data
        if isinstance(data, BaseModel):
            return data
        if not isinstance(data, dict):
            return data
        known = {
            "skill_name",
            "skill_content",
            "skill_version",
            "_original_task",
            "original_task",
            "last_prompt",
            "facts",
            "archived",
            "archived_at",
            "archive_ttl_days",
            "trace_id",
            "detected_language",
            "meta_notes",
            "extra",
        }
        result: dict[str, Any] = {}
        # Preserve any pre-existing extra dict (from a roundtrip dump)
        existing_extra = data.get("extra", {}) if isinstance(data.get("extra"), dict) else {}
        extra: dict[str, Any] = dict(existing_extra)
        for k, v in data.items():
            if k == "extra":
                continue  # already captured above
            # Map legacy key name to typed field
            field_key = {"_original_task": "original_task"}.get(k, k)
            if field_key in known:
                result[field_key] = v
            elif k not in known:
                extra[k] = v
        result["extra"] = extra
        return result

    @property
    def _field_names(self) -> set[str]:
        """Cached set of field names for fast membership checks (Pydantic v2 compat)."""
        return set(type(self).model_fields.keys())

    def get(self, key: str, default: Any = None) -> Any:
        """Access known fields or fall through to ``extra``.

        Provides backward compatibility with the old ``Dict[str, Any]``
        access pattern during migration.
        """
        # Handle legacy key name transparently
        mapped_key = {"_original_task": "original_task"}.get(key, key)
        if mapped_key in self._field_names:
            return getattr(self, mapped_key, default)
        return self.extra.get(key, default)

    def __getitem__(self, key: str) -> Any:
        val = self.get(key)
        if val is None:
            if key not in self.extra and key not in self._field_names:
                raise KeyError(key)
        return val

    def __setitem__(self, key: str, value: Any) -> None:
        """Set a known field or fall through to ``extra``."""
        mapped_key = {"_original_task": "original_task"}.get(key, key)
        if mapped_key in self._field_names:
            setattr(self, mapped_key, value)
        else:
            self.extra[key] = value

    def __contains__(self, key: str) -> bool:
        return key in self._field_names or key in self.extra

    def copy(self) -> SessionContext:
        """Return a deep copy (used by old dict-style code)."""
        return self.model_copy(deep=True)


# Which status may follow which, as the writers really behave: the flow, the task runner, the
# router and the repositories. `_ALLOWED` says what a CALLER may ask for; this says what a
# WRITER may do to the row. Staying in the same status is always fine. COMPLETED -> RUNNING is
# a new task or chat turn in the same session; FAILED and CANCELLED -> RUNNING is a re-run.
_TRANSITIONS: dict[SessionStatus, frozenset[SessionStatus]] = {
    SessionStatus.PENDING: frozenset(
        {
            SessionStatus.RUNNING,
            SessionStatus.WAITING,
            SessionStatus.FAILED,
            SessionStatus.CANCELLED,
        }
    ),
    SessionStatus.RUNNING: frozenset(
        {
            SessionStatus.WAITING,
            SessionStatus.COMPLETED,
            SessionStatus.FAILED,
            SessionStatus.CANCELLED,
        }
    ),
    # WAITING -> COMPLETED: a resumed run keeps WAITING in the store while it works, so the
    # runner's closing write comes from WAITING (TaskRunner).
    SessionStatus.WAITING: frozenset(
        {
            SessionStatus.RUNNING,
            SessionStatus.COMPLETED,
            SessionStatus.FAILED,
            SessionStatus.CANCELLED,
        }
    ),
    SessionStatus.COMPLETED: frozenset({SessionStatus.RUNNING}),
    # FAILED or CANCELLED -> WAITING: a checkpoint restore puts an interrupted session back
    # to wait for its resume.
    SessionStatus.FAILED: frozenset({SessionStatus.RUNNING, SessionStatus.WAITING}),
    SessionStatus.CANCELLED: frozenset({SessionStatus.RUNNING, SessionStatus.WAITING}),
}

# Phase A logs an illegal transition; phase B (tests) raises; phase C (production) raises too.
# Flip the default to True once a production log shows no illegal transitions (audit T8).
_strict_transitions = False

# Every illegal change seen while strict. The raise can be swallowed by a broad `except`
# further up, so the test fixture also fails a test that ends with this list not empty.
illegal_transitions_seen: list[str] = []


def set_strict_transitions(strict: bool) -> bool:
    """Make an illegal status change raise (True) or only log (False); returns the old mode."""
    global _strict_transitions
    previous, _strict_transitions = _strict_transitions, strict
    return previous


def _illegal_transition(session_id: str, current: SessionStatus, target: SessionStatus) -> None:
    message = f"illegal session status change {current.value} -> {target.value} ({session_id})"
    if _strict_transitions:
        illegal_transitions_seen.append(message)
        raise IllegalTransition(message)
    logger.warning(message)

def legal_sources(target: SessionStatus) -> frozenset[SessionStatus]:
    """The statuses a session may be in when it moves to *target* (itself included)."""
    return frozenset(s for s in SessionStatus if s is target or target in _TRANSITIONS[s])



class Session(BaseModel):
    """A user session containing events, plan history, and metadata."""

    id: str = Field(default="")
    user_id: str = Field(default="")
    agent_id: str = Field(default="")
    status: SessionStatus = Field(default=SessionStatus.PENDING)
    title: str | None = Field(default=None)
    events: list[AgentEvent] = Field(default_factory=list)
    context: SessionContext = Field(default_factory=SessionContext)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    _memory_index: SessionMemory = PrivateAttr(default_factory=SessionMemory)

    @field_validator("id", mode="before")
    @classmethod
    def _validate_session_id(cls, v: str) -> str:
        """Validate session ID format — reject path traversal characters."""
        if not v:
            return v
        _pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
        if not _pattern.match(v):
            raise ValueError(
                f"Session ID {v!r} contains invalid characters. "
                f"Only alphanumeric, dot, underscore, and hyphen allowed."
            )
        return v

    @model_validator(mode="before")
    @classmethod
    def _fix_broken_context(cls, data: Any) -> Any:
        """Repair sessions saved with the broken json.dumps(context, default=str).

        Before fix: json.dumps(session.context, default=str) produced a repr
        string like \"skill_name='' ...\" instead of valid JSON.  These sessions
        have context_json containing a str instead of a dict.
        """
        if isinstance(data, dict) and isinstance(data.get("context"), str):
            # Broken serialization — context is a repr string.  Return an
            # empty context so the session loads without crashing.
            data["context"] = {}
        return data

    def add_event(self, event: AgentEvent) -> Session:
        events = list(self.events)
        events.append(event)
        new_session = self.model_copy(update={"events": events, "updated_at": datetime.now(UTC)})
        # Pydantic v2 model_copy() resets PrivateAttr to its default_factory
        # (a fresh empty SessionMemory), discarding the accumulated index.
        # Manually carry forward the existing index so get_last_plan() can use
        # O(1) lookup instead of falling back to an O(n) scan every call.
        new_session._memory_index = self._memory_index.copy()
        new_session._memory_index.index_event(len(events) - 1, event)
        return new_session

    def replace_events(self, events: list[AgentEvent]) -> Session:
        """Return a new session with *events* wholesale-replaced (e.g. compaction).

        Unlike ``add_event``, the new event list is not a suffix of the old one —
        list positions indexed by ``_memory_index`` are no longer valid, so the
        index is rebuilt fresh rather than carried forward by identity (which is
        what plain ``model_copy(update={"events": ...})`` does, and which leaves
        ``get_last_plan()`` / ``has_unresolved_wait_event()`` reading stale
        positions into the new, shorter list).
        """
        new_session = self.model_copy(update={"events": events, "updated_at": datetime.now(UTC)})
        new_session._memory_index = SessionMemory()
        for i, event in enumerate(events):
            new_session._memory_index.index_event(i, event)
        return new_session

    def rewound_to(self, events: list[AgentEvent]) -> Session:
        """The session cut back to *events*, the first part of its history (H21).

        The question it waited on may be gone, and a later "yes" must not approve that call.
        """
        dropped = self.events[len(events) :]
        extra = without_gate(self.context.extra)
        extra.pop("_tool_approval_pending", None)
        update: dict[str, Any] = {"context": self.context.model_copy(update={"extra": extra})}
        if any(isinstance(e, (PlanEvent, StepEvent)) for e in dropped):
            # The next message is a task again, not a chat turn or an answer. No transition
            # leads here from COMPLETED: it is a new history.
            update["status"] = SessionStatus.CANCELLED
        return self.model_copy(update=update).replace_events(events)

    def set_status(self, status: SessionStatus) -> Session:
        if status is not self.status and status not in _TRANSITIONS[self.status]:
            _illegal_transition(self.id, self.status, status)
        return self.model_copy(update={"status": status, "updated_at": datetime.now(UTC)})

    def get_last_plan(self) -> Plan | None:
        plan = self._memory_index.find_last_plan(self.events)
        if plan is not None:
            return plan
        # Fallback scan for safety / backwards compatibility.
        # Also reconciles step statuses from StepEvents that occurred
        # after the last PlanEvent.
        from .plan import STEP_EVENT_STATUS, Plan

        last_plan = None
        last_plan_idx = -1
        for i, event in enumerate(self.events):
            if isinstance(event, PlanEvent) and event.plan is not None:
                if isinstance(event.plan, dict):
                    last_plan = Plan.model_validate(event.plan)
                else:
                    last_plan = event.plan
                last_plan_idx = i
        if last_plan is None:
            return None

        # Apply step statuses from StepEvents after the last plan
        for event in self.events[last_plan_idx + 1 :]:
            if isinstance(event, StepEvent) and event.step_id:
                new_status = STEP_EVENT_STATUS.get(event.status)
                if new_status is not None:
                    last_plan = last_plan.update_step_status(event.step_id, new_status)

        return last_plan

    def has_unresolved_wait_event(self) -> bool:
        return self._memory_index.has_unresolved_wait_event(self.events)

    def set_title(self, title: str) -> Session:
        new_session = self.model_copy(update={"title": title})
        new_session._memory_index = self._memory_index.copy()  # model_copy resets private attrs
        return new_session

    def add_user_message(self, text: str, message_id: str | None = None) -> Session:
        """Append the user's message, under *message_id* when the UI already shows it.

        An id already in the session gets a fresh one instead: event ids must stay unique.
        """
        from .event import MessageEvent

        event = MessageEvent(role="user", message=text)
        if message_id and all(e.id != message_id for e in self.events):
            event = event.model_copy(update={"id": message_id})
        return self.add_event(event)

    def with_prompt(self, text: str) -> Session:
        """The session holding *text* as the task to run, before any turn has started."""
        context = self.context.model_copy(update={"last_prompt": text})
        return self.model_copy(update={"context": context})

    def begin_turn(self, text: str, message_id: str | None = None) -> Session:
        """Start a turn with the user's *text*: the prompt to run and their message, as one fact.

        Rewind, retry and the chat history find a turn by its message.
        """
        return self.with_prompt(text).add_user_message(text, message_id=message_id)

    def is_completable(self) -> bool:
        """Return True if this session has all data needed for completion."""
        plan = self.get_last_plan()
        if plan is None:
            return False
        return plan.is_complete()

    def completion_summary(self) -> str:
        """Return a one-line summary of session completion status."""
        plan = self.get_last_plan()
        if plan is None:
            return f"Session {self.id}: no plan (status={self.status.value})"
        done = len(plan.get_completed_steps())
        total = len(plan.steps)
        return f"Session {self.id}: {done}/{total} steps completed (status={self.status.value})"

    def has_pending_approval(self) -> bool:
        """Return True if the session has a plan awaiting user approval."""
        return pending_gate(self.context.extra) == PLAN_APPROVAL

    def with_pending_gate(self, kind: str, **extra: Any) -> Session:
        """The session paused at gate *kind*; *extra* is any other state the reply needs."""
        merged = {**with_gate(self.context.extra, kind), **extra}
        return self.model_copy(
            update={"context": self.context.model_copy(update={"extra": merged})}
        )

    def without_pending_gate(self) -> Session:
        """The session with no gate pending: an answer was taken, or the run is over."""
        cleared = without_gate(self.context.extra)
        return self.model_copy(
            update={"context": self.context.model_copy(update={"extra": cleared})}
        )

    def add_meta_note(self, note: str) -> Session:
        """Append a meta-analysis note for future planning cycles."""
        notes = list(self.context.meta_notes)
        notes.append(note)
        # Keep last 20 notes to prevent unbounded growth
        if len(notes) > 20:
            notes = notes[-20:]
        new_ctx = self.context.model_copy(update={"meta_notes": notes})
        return self.model_copy(update={"context": new_ctx})

    def set_fact(
        self,
        key: str,
        value: Any,
        *,
        source: FactSource = FactSource.EXECUTOR,
        verified_by: str | None = None,
    ) -> Session:
        facts = dict(self.context.facts)
        # Re-insert so a rewritten key counts as newest: the cap evicts the oldest
        # insertion, and a gate flag set True late must not go first (F68).
        facts.pop(key, None)
        facts[key] = Fact(value=value, source=source, verified_by=verified_by)
        SessionContext._cap_facts_dict(facts)
        new_ctx = self.context.model_copy(update={"facts": facts})
        return self.model_copy(update={"context": new_ctx})

    @staticmethod
    def _unwrap_fact(raw: Any) -> Any:
        """Legacy-stored values (pre-E3) are bare, not wrapped in Fact."""
        return raw.value if isinstance(raw, Fact) else raw

    def get_fact(self, key: str, default: Any = None) -> Any:
        if key not in self.context.facts:
            return default
        return self._unwrap_fact(self.context.facts[key])

    def get_fact_source(self, key: str) -> FactSource | None:
        raw = self.context.facts.get(key)
        return raw.source if isinstance(raw, Fact) else None

    def get_facts(self) -> dict[str, Any]:
        try:
            return {k: self._unwrap_fact(v) for k, v in self.context.facts.items()}
        except AttributeError:
            # Old sessions may have context stored as plain dict from
            # the broken json.dumps(..., default=str) serialization.
            ctx = self.context
            if isinstance(ctx, dict):
                return {k: self._unwrap_fact(v) for k, v in ctx.get("facts", {}).items()}
            return {}
