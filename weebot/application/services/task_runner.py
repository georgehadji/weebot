"""Background task runner for agent sessions."""

from __future__ import annotations

import asyncio
import logging
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from collections.abc import Callable

from weebot.application.abstractions import BaseFlow
from weebot.application.ports.event_bus_port import EventBusPort
from weebot.application.ports.llm_port import LLMPort
from weebot.application.ports.state_repo_port import StateRepositoryPort
from weebot.application.ports.task_queue_port import TaskQueuePort
from weebot.domain.models.session import (
    FAILURE_REASON_KEY as _FAILURE_KEY,
    Session,
    SessionAction,
    SessionStatus,
)

if TYPE_CHECKING:
    from weebot.application.ports.steering_port import SteeringPort

from weebot.application.services.metrics_bridge import get_metrics as _get_tr_metrics
from weebot.application.models.tool_collection import ToolCollection

logger = logging.getLogger(__name__)

FlowFactory = Callable[[Session], BaseFlow]


@dataclass(order=True)
class PrioritizedSession:
    priority: int
    session: Session = field(compare=False)
    flow_factory: FlowFactory = field(compare=False)


# How long a resume waits for the paused flow's task to finish draining (post-pause hooks)
# before it refuses. WAITING is saved before the task ends, so a quick answer lands here.
_RESUME_DRAIN_WAIT_S = 5.0
_CLOSING_SAVE_TRIES = 3  # compare-and-set attempts for a run's closing save
_RETRIES_KEY = "retries_remaining"
_CANCELLABLE = SessionStatus.allowing(SessionAction.CANCEL)
_INTERRUPTED_REASON = (
    "interrupted: the server stopped while this session was running. "
    "Send a message to resume it at the first unfinished step."
)


def _with_extra(session: Session, **values: object) -> Session:
    """A copy of *session* with keys set on ``context.extra`` (None removes one)."""
    extra = {k: v for k, v in {**session.context.extra, **values}.items() if v is not None}
    context = session.context.model_copy(update={"extra": extra})
    return session.model_copy(update={"context": context})


def _owns_persistence(flow: object) -> bool:
    """True when the flow saves its own session (it has a repo and a session of its own)."""
    has_repo = getattr(flow, "_state_repo", None) is not None
    return has_repo and getattr(flow, "_session", None) is not None


def _flow_view(session: Session, flow: object, yielded: list, title: str) -> Session:
    """The session to write when the flow persists its own: the flow's copy plus what only this
    runner saw (events the flow yielded without emitting, the planner's title). The runner's own
    copy would drop every event the flow emitted and saved, so it is not the base."""
    base = flow._session  # type: ignore[attr-defined]
    known = {e.id for e in base.events}
    for event in yielded:
        if event.id not in known:
            base = base.add_event(event)
            known.add(event.id)
    if title and title != base.title:
        base = base.set_title(title)
    return base


def _closing_view(
    session: Session, stored: Session | None, flow: BaseFlow, flow_session: Session | None
) -> Session:
    """The session as the run's end leaves it, given the row currently stored."""
    if stored is not None and stored.status == SessionStatus.CANCELLED:
        # A cancel (a status-only write while the store held WAITING) landed during this run:
        # the closing whole-row save must not turn it back into COMPLETED.
        return session.set_status(SessionStatus.CANCELLED)
    if flow.is_done():
        return session.set_status(SessionStatus.COMPLETED)
    if flow_session is not None and flow_session.status == SessionStatus.CANCELLED:
        return session.set_status(SessionStatus.CANCELLED)
    if flow_session is not None and flow_session.status == SessionStatus.FAILED:
        # A flow that ended FAILED (plan rejected, cancelled) was reset to WAITING here,
        # so the UI showed "waiting for input" for a run that could never continue.
        return session.set_status(SessionStatus.FAILED)
    return session.set_status(SessionStatus.WAITING)


@dataclass
class _RetryState:
    """One session's retry budget and the factory its retry runs (audit R16).

    The count caches the persisted ``context.extra["retries_remaining"]``; the Session is
    the source of truth, so a restart does not reset the budget (SCL-1). The factory is
    code, not state: a retry after a restart needs the caller to supply one again.
    """

    factory: FlowFactory
    remaining: int


class TaskRunner:
    """Runs agent flows as background asyncio tasks with session persistence."""

    def __init__(
        self,
        state_repo: StateRepositoryPort,
        event_bus: EventBusPort | None = None,
        max_pending: int = 100,
        max_session_retries: int = 3,
        task_queue: TaskQueuePort | None = None,
        max_concurrent_flows: int = 8,
        flow_builder: Callable[..., BaseFlow] | None = None,
    ):
        # The composition root's flow builder (the container's "create_flow"),
        # which supplies the collaborators a flow cannot run without. This
        # service used to import PlanActFlow and construct it itself, and it
        # left the mediator out -- see create_plan_act_factory.
        self._flow_builder = flow_builder
        if max_concurrent_flows < 1:
            raise ValueError(f"max_concurrent_flows must be >= 1, got {max_concurrent_flows}")
        # Phase 1.3 of tasks/specs/arch_audit_2026_09_remediation_plan.md.
        #
        # Every production entry point -- the sessions router and both
        # dispatch_session_input paths -- calls start_session, which spawned a
        # flow immediately with no ceiling at all. The queue below, its
        # max_pending, the worker, and the Redis queue behind TaskQueuePort
        # are reachable only through enqueue_session, which nothing in the
        # product calls; the audit's "the worker drains the queue at memory
        # speed" was wrong for that reason -- the worker never runs.
        #
        # So the bound is on the path that does run: a flow waits here for a
        # slot before it starts executing. Acquired inside the task, not in
        # _start_direct, because _run_flow's retry calls _start_direct from
        # INSIDE a running flow: a slot taken at task creation would make that
        # retry wait for a slot its own caller is holding.
        self._max_concurrent_flows = max_concurrent_flows
        self._flow_slots = asyncio.Semaphore(max_concurrent_flows)
        self._state_repo = state_repo
        self._event_bus = event_bus
        self._max_session_retries = max_session_retries
        self._tasks: dict[str, asyncio.Task] = {}
        # One lock per session around load -> check -> save -> start. Weak values: a lock
        # disappears when nobody holds or awaits it, so idle sessions cost nothing.
        self._session_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._task_queue: TaskQueuePort | None = task_queue
        # Fallback to asyncio.PriorityQueue when no external queue is provided
        self._priority_queue: asyncio.PriorityQueue[PrioritizedSession] = asyncio.PriorityQueue(maxsize=max_pending) if task_queue is None else None  # type: ignore[assignment]
        self._worker_task: asyncio.Task | None = None
        # Held while the session has a task; dropped when its current task ends (R16).
        self._retries: dict[str, _RetryState] = {}

    def _ensure_worker(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker(), name="weebot-taskrunner-worker")

    async def _worker(self) -> None:
        """Background worker that consumes the task queue."""
        if self._task_queue is not None:
            # External queue (Redis) — use TaskQueuePort interface.
            # RESERVED for the Sep plan's Phase 5.2 (decision D4); see task_queue_port.py.
            while True:
                try:
                    item = await self._task_queue.dequeue()
                except asyncio.CancelledError:
                    break
                if item is None:
                    break  # Queue was closed
                await self._start_queued(item.session, item.flow_factory)
                await self._task_queue.ack(item)
        else:
            # Legacy in-memory queue
            while True:
                try:
                    prioritized = await self._priority_queue.get()
                except asyncio.CancelledError:
                    break
                await self._start_queued(prioritized.session, prioritized.flow_factory)
                self._priority_queue.task_done()

    async def _start_queued(self, session: Session, flow_factory: FlowFactory) -> None:
        """Start a dequeued session, unless it changed while queued or is already running."""
        try:
            stored = await self._state_repo.load_session(session.id)
        except Exception:
            logger.warning("Could not reload queued session %s; starting it", session.id,
                           exc_info=True)
            stored = None
        if (
            stored is not None
            and stored.status == SessionStatus.CANCELLED
            and session.status != SessionStatus.CANCELLED
        ):
            # Cancelled while it waited in the queue. A FAILED or CANCELLED snapshot queued on
            # purpose to re-run is not skipped.
            logger.warning("Queued session %s skipped: it was cancelled while queued", session.id)
            return
        try:
            await self.start_session(session, flow_factory)
        except ValueError:
            if self._live_task(session.id) is not None:
                logger.warning("Queued session %s skipped: it is already running", session.id)
                return
            # Not the already-running refusal: the factory failed after RUNNING was saved.
            logger.exception("Queued session %s could not start", session.id)
            await self._state_repo.update_session_status(session.id, SessionStatus.FAILED)

    async def _publish_presence(self, session: Session) -> None:
        """Emit a SessionPresenceEvent on the global channel for the session rail.

        No-op when no event bus is configured (CLI/tests). See
        ``SessionPresenceEvent``'s docstring for why this doesn't go
        through ``session_id`` — it must reach every connected rail, not
        just the one session's own socket.
        """
        if self._event_bus is None:
            return
        from weebot.domain.models.event import SessionPresenceEvent

        try:
            await self._event_bus.publish(
                SessionPresenceEvent(
                    about_session_id=session.id,
                    status=session.status.value,
                    allowed_actions=session.status.allowed_actions,
                    title=session.title or "",
                    owner_user_id=session.user_id or "",
                )
            )
        except Exception:
            logger.debug("Failed to publish session presence for %s", session.id, exc_info=True)

    async def _start_direct(
        self, session: Session, flow_factory: FlowFactory, prompt: str | None = None
    ) -> Session:
        """Internal direct task creation (bypasses queue).

        *prompt* is the text the flow runs with; None means the task
        (``context["last_prompt"]``). A resume passes the user's answer.
        """
        session = session.set_status(SessionStatus.RUNNING)
        await self._state_repo.save_session(session)
        await self._publish_presence(session)
        session_id = session.id

        # Record the factory so _run_flow can retry on failure
        state = self._retries.get(session_id)
        if state is None:
            self._retries[session_id] = _RetryState(
                flow_factory,
                int(session.context.extra.get(_RETRIES_KEY, self._max_session_retries)),
            )
        else:
            state.factory = flow_factory

        task = asyncio.create_task(
            self._run_flow_bounded(session_id, flow_factory(session), prompt),
            name=f"weebot-session-{session_id}",
        )
        self._tasks[session_id] = task

        def _cleanup(t: asyncio.Task) -> None:
            # Only pop if this task is the one currently tracked.
            # When a retry creates a new task via _start_direct, the old
            # task's cleanup must not remove the new task from _tasks, nor the
            # retry state that task now runs on. The current task's end, however
            # it ended, is the end of the session's run (R16): success and
            # cancellation used to keep the factory and its tools forever.
            if self._tasks.get(session_id) is t:
                self._tasks.pop(session_id, None)
                self._retries.pop(session_id, None)
            # `Task.exception()` RAISES CancelledError when the task was
            # cancelled, and cancelling a session is an ordinary operation --
            # `flow cancel <id>` is a CLI command. Unguarded, every cancellation
            # pushed a CancelledError into the loop's exception handler from
            # inside this callback. It corrupted nothing, because the cleanup
            # above had already run, but it filled the log with a spurious error
            # on a normal path -- which buries a real cleanup failure in a stream
            # of identical noise.
            if t.cancelled():
                logger.debug("Session %s was cancelled", session_id)
                return
            exc = t.exception()
            if exc is not None:
                logger.error("Session %s failed: %s", session_id, exc)

        task.add_done_callback(_cleanup)
        return session

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = self._session_locks[session_id] = asyncio.Lock()
        return lock

    def _live_task(self, session_id: str) -> asyncio.Task | None:
        """The session's flow task, if it has not ended."""
        task = self._tasks.get(session_id)
        return task if task is not None and not task.done() else None

    async def start_session(self, session: Session, flow_factory: FlowFactory) -> Session:
        """Start a session immediately as a background task.

        Refuses while a flow for this session is still running: two callers racing on one
        PENDING session would otherwise start two flows writing the same session.

        A start is a new run, so a pause marker left by an earlier one (a plan review that was
        cancelled, a run that failed at a gate) is dropped: the task text is not the answer to
        that question. Answering a waiting session goes through ``resume_session`` instead.
        """
        async with self._lock_for(session.id):
            if self._live_task(session.id) is not None:
                raise ValueError(f"Session {session.id} is already running")
            if session.status not in (SessionStatus.PENDING, SessionStatus.RUNNING):  # new input
                session = _with_extra(session, **{_RETRIES_KEY: None})  # full retry budget
            return await self._start_direct(session.without_pending_gate(), flow_factory)

    async def enqueue_session(
        self, session: Session, flow_factory: FlowFactory, priority: int = 5
    ) -> Session:
        """Enqueue a session with priority for later execution."""
        self._ensure_worker()
        if self._task_queue is not None:
            await self._task_queue.enqueue(session, flow_factory, priority=priority)
        else:
            await self._priority_queue.put(PrioritizedSession(priority, session, flow_factory))
        return session

    @property
    def max_concurrent_flows(self) -> int:
        return self._max_concurrent_flows

    async def _run_flow_bounded(
        self, session_id: str, flow: BaseFlow, prompt: str | None = None
    ) -> None:
        """Run *flow* once a flow slot is free.

        The flow object is built before this is scheduled -- in _start_direct,
        as it always was -- so a factory that raises still reaches the caller
        as an error rather than leaving a session stuck in RUNNING.

        ponytail: a session waiting here still holds its built flow, and the
        number waiting is unbounded; each is a small coroutine plus plain
        objects, no connections or LLM calls. If the waiting set ever shows up
        in memory, build the flow after acquiring the slot and reject past a
        waiting ceiling (HTTP 429) instead.

        ponytail: a retrying flow sleeps its backoff (5-20s) while still holding
        its slot. Correct and deadlock-free, but it idles one slot per retry;
        release before the sleep if failure bursts ever starve healthy flows.
        """
        if self._flow_slots.locked():
            logger.info(
                "Session %s waiting for a flow slot (%d running)",
                session_id,
                self._max_concurrent_flows,
            )
        async with self._flow_slots:
            await self._run_flow(session_id, flow, prompt)

    async def _run_flow(self, session_id: str, flow: BaseFlow, prompt: str | None = None) -> None:
        """Run the flow with this session's ids bound to every log record (OBS-1)."""
        from weebot.core.log_context import log_context

        with log_context(session_id=session_id, new_correlation=True):
            await self._run_flow_logged(session_id, flow, prompt)

    async def _run_flow_logged(
        self, session_id: str, flow: BaseFlow, prompt: str | None = None
    ) -> None:
        """Internal runner that persists events and handles completion."""
        session = await self._state_repo.load_session(session_id)
        if session is None:
            logger.error("Session %s not found for background run", session_id)
            return

        # Session metrics
        try:
            _get_tr_metrics().session_active.inc()
            _get_tr_metrics().session_total.inc()
        except Exception:
            logger.debug("Failed to increment session metrics", exc_info=True)

        owns = _owns_persistence(flow)
        yielded: list = []
        title, retry = "", None
        try:
            run_prompt = prompt if prompt is not None else session.context.get("last_prompt", "")
            async for event in flow.run(run_prompt):
                session = session.add_event(event)
                # The planner's title replaces the one derived from the prompt, and the
                # rail learns of it through the presence event published below.
                new_title = getattr(event, "title", "") if event.type == "title" else ""
                if new_title and new_title != session.title:
                    session = session.set_title(new_title)
                    title = new_title
                if owns:
                    # The flow's EventPublisher saves each event it emits; a second whole-session
                    # save from this copy would overwrite them. This runner writes once, at the end.
                    yielded.append(event)
                else:
                    await self._state_repo.save_session(session)
                if new_title:
                    await self._publish_presence(session)
                # Only publish from the runner when the flow has no event_bus of its
                # own.  When the flow carries an event_bus (the DI container always
                # provides one), flow._emit() already published the event; publishing
                # here too would deliver every event twice to all subscribers (double
                # WebSocket messages, double Prometheus counts, double notifications).
                flow_has_bus = getattr(flow, "_event_bus", None) is not None
                if self._event_bus and not flow_has_bus:
                    await self._event_bus.publish(event)
        except Exception as failure:
            logger.exception("Flow failed for session %s", session_id)
            # Session-level retry: requeue with exponential backoff
            state = self._retries.get(session_id)
            remaining = state.remaining if state else 0
            if state is not None and remaining > 0:
                state.remaining = remaining - 1
                # Persist the spent attempt before sleeping: a crash during the backoff
                # must not hand the session a fresh budget.
                if owns:
                    session = _flow_view(session, flow, yielded, title)
                session = _with_extra(session, **{_RETRIES_KEY: remaining - 1})
                try:
                    await self._state_repo.save_session(session)
                except Exception:
                    logger.warning("cannot persist retry count for %s", session_id, exc_info=True)
                backoff = 5.0 * (2 ** (self._max_session_retries - remaining))
                logger.info(
                    "Retrying session %s in %.0fs (%d retries remaining)",
                    session_id,
                    backoff,
                    remaining - 1,
                )
                await asyncio.sleep(backoff)
                reloaded = await self._state_repo.load_session(session_id)
                if reloaded and state.factory:
                    retry = (reloaded, state.factory, prompt)
                    return
            try:
                if owns:
                    session = _flow_view(session, flow, yielded, title)
                session = _with_extra(
                    session.set_status(SessionStatus.FAILED),
                    **{_RETRIES_KEY: 0, _FAILURE_KEY: f"{type(failure).__name__}: {failure}"[:500]},
                )
                await self._state_repo.save_session(session)
                await self._publish_presence(session)
            except Exception as persist_exc:
                logger.error(
                    "Double failure: state repo write failed after flow crash "
                    "for session %s — session may be orphaned in RUNNING state. "
                    "Error: %s",
                    session_id,
                    persist_exc,
                )
            finally:
                # The dead-letter queue is the persisted FAILED status plus failure_reason
                # (list_failed_sessions reads it); nothing else to record here.
                if state is not None:
                    state.remaining = 0
        else:
            # Sync flow-mutated state (facts, compaction) back into
            # the local session before final save. The flow modifies
            # flow._session independently of this runner's copy.
            flow_session = getattr(flow, "_session", None)
            if owns:
                session = _flow_view(session, flow, yielded, title)
            elif flow_session is not None:
                session = session.model_copy(update={"context": flow_session.context})
            session = await self._save_closing(session, session_id, flow, flow_session)
            await self._publish_presence(session)
        finally:
            try:
                await flow.teardown()
            except Exception:
                logger.debug("Flow teardown error for session %s", session_id, exc_info=True)
            try:
                _get_tr_metrics().session_active.dec()
            except Exception:
                logger.debug("Failed to decrement session active metric", exc_info=True)
            if retry is not None:  # after teardown: the retry shares this flow's tools
                await self._start_direct(*retry)

    async def _save_closing(
        self, session: Session, session_id: str, flow: BaseFlow, flow_session: Session | None
    ) -> Session:
        """Save the run's end state, unless a cancel lands first.

        A run starts by saving RUNNING, so a stored CANCELLED was written during it and must
        not be turned back into COMPLETED. The save is a compare-and-set on the row it read:
        a cancel filed between the read and the write fails the save, and the next try reads
        CANCELLED. After a few lost races the last write wins.
        """
        final = session
        for _ in range(_CLOSING_SAVE_TRIES):
            try:
                stored = await self._state_repo.load_session(session_id)
            except Exception:
                logger.warning("could not re-read %s before its save", session_id, exc_info=True)
                stored = None
            final = _closing_view(session, stored, flow, flow_session)
            if stored is None:
                break
            if await self._state_repo.save_session_if_unchanged(final, stored.updated_at):
                return final
        await self._state_repo.save_session(final)
        return final

    async def resume_session(
        self,
        session_id: str,
        answer: str,
        flow_factory: FlowFactory,
        *,
        message_id: str | None = None,
    ) -> Session:
        """Resume a waiting session by injecting a user answer.

        Under the session's lock, so a second answer that arrives meanwhile finds the
        session RUNNING and is refused instead of starting a second flow.
        """
        async with self._lock_for(session_id):
            session = await self._state_repo.load_session(session_id)
            if session is None:
                raise ValueError(f"Session {session_id} not found")

            if session.status != SessionStatus.WAITING:
                raise ValueError(
                    f"Session {session_id} is not waiting for input "
                    f"(current status: {session.status.value})"
                )

            # WAITING is saved before the paused flow's task ends (it drains hooks first), so
            # a quick answer finds WAITING with the old task still alive. Starting a second
            # flow then lets the old one's final save overwrite the new run and the answer.
            # Give the drain a moment to end; refuse if it does not.
            draining = self._live_task(session_id)
            if draining is not None:
                await asyncio.wait({draining}, timeout=_RESUME_DRAIN_WAIT_S)
                if self._live_task(session_id) is not None:
                    raise ValueError(f"Session {session_id} is still running")
                # The old run's closing save landed during the wait: build on that row.
                session = await self._state_repo.load_session(session_id)
                if session is None or session.status == SessionStatus.CANCELLED:
                    raise ValueError(f"Session {session_id} was cancelled or deleted meanwhile")

            session = session.add_user_message(answer, message_id=message_id)
            session = _with_extra(session.set_status(SessionStatus.RUNNING), **{_RETRIES_KEY: None})
            await self._state_repo.save_session(session)
            # The answer, not last_prompt: FlowRouter reads it as the reply to the
            # pending plan review or gate. Running the task text again would be
            # taken as a plan-change request.
            await self._start_direct(session, flow_factory, prompt=answer)

            return session

    async def resume_from_checkpoint(
        self, session_id: str, flow_factory: FlowFactory, *, checkpoints: Any
    ) -> Session:
        """Re-run an interrupted session from its last flow checkpoint.

        The checkpointed plan replaces the session's own copy only when the
        session fell behind it; FlowRouter then resumes at the first unfinished step.
        """
        from weebot.application.flows._checkpoint_scheduler import restore_from_checkpoint

        async with self._lock_for(session_id):
            session = await self._state_repo.load_session(session_id)
            if session is None:
                raise ValueError(f"Session {session_id} not found")
            if self._live_task(session_id) is not None:
                raise ValueError(f"Session {session_id} is still running")
            if session.status == SessionStatus.COMPLETED:
                raise ValueError(f"Session {session_id} is already completed")
            checkpoint = await checkpoints.load(session_id)
            if checkpoint is None:
                raise ValueError(f"Session {session_id} has no checkpoint")
            session = restore_from_checkpoint(session, checkpoint)
            await self._state_repo.save_session(session)
            await self._start_direct(session, flow_factory, prompt="")
            return session

    async def cancel_session(self, session_id: str) -> bool:
        """Cancel a running session.

        Under the session's lock, so it cannot interleave with a resume or start that is
        replacing the task. With no live task it still marks the session CANCELLED, by a
        status-only write and only if the stored status allows it, so a run that finished
        meanwhile is not overwritten. Returns True only when it stopped a live task.
        """
        async with self._lock_for(session_id):
            task = self._tasks.get(session_id)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                # True means a live task was cancelled. The row is written only while its
                # status still allows a cancel: a run that finished first keeps its status.
                await self._state_repo.update_session_status(
                    session_id, SessionStatus.CANCELLED, expected=_CANCELLABLE
                )
                return True
            # One conditional write: a session that finished meanwhile is not overwritten.
            await self._state_repo.update_session_status(
                session_id, SessionStatus.CANCELLED, expected=_CANCELLABLE
            )
            return False

    async def rerun_failed_session(self, session_id: str, flow_factory: FlowFactory) -> bool:
        """Re-enter a permanently-failed session at the last saved state.

        Restores the session from the state repo and re-submits it through
        *flow_factory*. The caller builds it, as for ``resume_session``: the run's
        own factory is dropped when the run ends, and a fresh process never had it.
        Resets the retry counter so the new attempt gets a full retry budget.

        Returns:
            True if the session was found and re-started, False otherwise.
        """
        async with self._lock_for(session_id):
            return await self._rerun_failed_locked(session_id, flow_factory)

    async def _rerun_failed_locked(self, session_id: str, flow_factory: FlowFactory) -> bool:
        if self._live_task(session_id) is not None:
            logger.warning("rerun_failed_session: session %s is still running", session_id)
            return False
        session = await self._state_repo.load_session(session_id)
        if session is None:
            logger.warning("rerun_failed_session: session %s not found", session_id)
            return False
        if session.status != SessionStatus.FAILED:
            logger.warning(
                "rerun_failed_session: session %s status is %s, not FAILED",
                session_id,
                session.status.value,
            )
            return False

        # Clear dead-letter and retry state so the new attempt gets a clean
        # retry budget. A pause marker from the failed run goes too: the task is not the answer.
        session = session.without_pending_gate()
        session = _with_extra(
            session, **{_RETRIES_KEY: self._max_session_retries, _FAILURE_KEY: None}
        )

        await self._start_direct(session, flow_factory)
        logger.info("Rerun initiated for failed session %s", session_id)
        return True

    async def interrupt_orphans(self) -> list[str]:
        """Mark RUNNING sessions that no task here runs as FAILED, so they can be resumed.

        A run is an asyncio task inside this process. When the process stops, the database
        still says RUNNING, nothing runs the session, and a message sent to it is steered into
        a flow that does not exist. Called once at startup. FAILED with a reason puts the session
        in the dead-letter list, and the composer's FAILED path then resumes it at the first
        unfinished step (FlowRouter reads the saved plan).

        shortcut: assumes this process is the only one running sessions on this database. A live
        run in a second process is marked FAILED here until its next save puts RUNNING back;
        upgrade to an owner pid or heartbeat on the session if that is ever a real setup.

        Returns the ids it marked.
        """
        orphans: list[str] = []
        offset, page = 0, 100
        while True:
            # Ids only: a listed session may come without its events, so each one is loaded
            # whole before it is changed.
            batch = await self._state_repo.list_sessions(
                status=SessionStatus.RUNNING.value, limit=page, offset=offset
            )
            orphans.extend(s.id for s in batch if s.id not in self._tasks)
            if len(batch) < page:
                break
            offset += page
        marked: list[str] = []
        for session_id in orphans:
            async with self._lock_for(session_id):
                session = await self._state_repo.load_session(session_id)
                if session is None or session.status != SessionStatus.RUNNING:
                    continue
                session = _with_extra(session, **{_FAILURE_KEY: _INTERRUPTED_REASON})
                await self._state_repo.save_session(session.set_status(SessionStatus.FAILED))
                marked.append(session_id)
        if marked:
            logger.warning("Marked %d interrupted session(s) FAILED: %s", len(marked), marked)
        return marked

    async def wait_for(self, session_id: str) -> None:
        """Return once the session's run, and every retry it starts, has ended."""
        while (task := self._tasks.get(session_id)) is not None and not task.done():
            await asyncio.wait({task})
            await asyncio.sleep(0)  # let _cleanup run, or a retry register its task

    async def list_failed_sessions(self) -> dict[str, str]:
        """The dead-letter queue: FAILED sessions that carry a failure reason.

        Read from the persisted sessions, so it survives a restart.

        Returns:
            Dict mapping session_id -> the failure that exhausted its retries.
        """
        failed = await self._state_repo.list_sessions(status=SessionStatus.FAILED.value)
        return {
            s.id: str(s.context.extra[_FAILURE_KEY])
            for s in failed
            if s.context.extra.get(_FAILURE_KEY)
        }

    async def shutdown(self) -> None:
        """Cancel worker and wait for queue drain."""
        if self._task_queue is not None:
            await self._task_queue.close()
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass

    async def list_active_sessions(self) -> list[str]:
        """List IDs of currently running sessions."""
        return [sid for sid, t in self._tasks.items() if not t.done()]

    def create_plan_act_factory(
        self,
        llm: LLMPort,
        tools: ToolCollection,
        event_bus: EventBusPort | None = None,
        model: str | None = None,
        ponytail_mode: str | None = None,
        steering: SteeringPort | None = None,
        execution_mode: str | None = None,
    ) -> FlowFactory:
        """Factory helper to create PlanActFlow instances.

        *steering*, when provided, lets a running flow observe non-blocking
        mid-execution feedback sent via ``SteeringPort.send()`` — see
        ``PlanActFlow``'s per-step ``steering.poll()`` call. Without it,
        the web ``/sessions/{id}/steer`` endpoint has nothing to deliver to.

        This used to construct ``PlanActFlow`` directly and pass no mediator.
        ``PlanningState`` has refused to run without one since 2b6f679, so
        every session the web API started -- this is its only way to start a
        task -- emitted "PlanningState requires a Mediator" and planned
        nothing. Building through the composition root's builder fixes that
        for every caller at once, gives web sessions the same wiring the CLI
        gets (code reviewer, verifier, behavioral learner, ...), and removes
        the last import of ``flows`` from ``services``.
        """
        from weebot.application.services.ponytail_skill_prompt import build_ponytail_skill_prompt

        if self._flow_builder is None:
            raise RuntimeError(
                "TaskRunner has no flow builder, so it cannot construct a flow that "
                "can run. Resolve TaskRunner from the container, or pass "
                "flow_builder=container.get('create_flow')."
            )
        build = self._flow_builder
        state_repo = self._state_repo
        skill_prompt = build_ponytail_skill_prompt(existing=None, mode=ponytail_mode)

        def _factory(session: Session) -> BaseFlow:
            from weebot.application.services.session_scoped_event_bus import SessionScopedEventBus

            scoped_bus = SessionScopedEventBus(event_bus, session.id) if event_bus else None
            return build(
                flow_type="plan_act",
                llm=llm,
                tools=tools,
                session=session,
                event_bus=scoped_bus,
                model=model,
                skill_prompt=skill_prompt,
                state_repo=state_repo,
                steering=steering,
                execution_mode=execution_mode,
            )

        return _factory
