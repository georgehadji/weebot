"""CLI runner for the new Clean Architecture agent flows."""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from collections.abc import AsyncGenerator

from weebot.application.models.tool_collection import ToolCollection
from weebot.application.ports.event_bus_port import EventBusPort
from weebot.application.ports.llm_port import LLMPort
from weebot.application.ports.state_repo_port import StateRepositoryPort
from weebot.application.ports.task_router_port import TaskRouterPort
from weebot.application.services.language_detector import LanguageDetector
from weebot.domain.models.event import AgentEvent, WaitForUserEvent
from weebot.domain.models.execution_mode import ExecutionMode

_log = logging.getLogger(__name__)


def _get_task_runner():
    import importlib as _il

    return _il.import_module("weebot.application.services.task_runner").TaskRunner


from weebot.domain.models.session import Session, SessionStatus
from weebot.interfaces.cli.event_logger import CLIEventSubscriber
from weebot.interfaces.factories import build_tools, create_flow, route_and_create_flow



def settled_status(session: Session) -> Session:
    """The status to save when the flow returns. COMPLETED, WAITING (a HITL
    pause) and FAILED (failed steps, `flow cancel`) stand; a session the flow
    left mid-loop waits for the next task description."""
    if session.status in (
        SessionStatus.COMPLETED,
        SessionStatus.WAITING,
        SessionStatus.FAILED,
        SessionStatus.CANCELLED,
    ):
        return session
    return session.set_status(SessionStatus.WAITING)



def _was_emitted(flow, event) -> bool:
    """`_emit` already published this event; it sits at the session's tail."""
    return any(e.id == event.id for e in getattr(flow._session, "events", [])[-8:])


class AgentRunner:
    """High-level runner that encapsulates session lifecycle, flow execution, and event streaming."""

    def __init__(
        self,
        llm: LLMPort,
        state_repo: StateRepositoryPort,
        event_bus: EventBusPort | None = None,
        model: str | None = None,
        role: str = "admin",
        mcp_config: dict | None = None,
        use_rich: bool = True,
        mediator=None,
        skill_prompt: str | None = None,
        steering=None,  # SteeringPort (Phase 5)
        router: TaskRouterPort | None = None,  # Enhancement 6 — Neural Task Router
        retention_agent=None,  # RetentionAgentPort — reviews sessions older than 24h
    ) -> None:
        self._llm = llm
        self._state_repo = state_repo
        self._event_bus = event_bus
        self._model = model
        self._role = role
        self._mcp_config = mcp_config
        self._mediator = mediator
        self._skill_prompt = skill_prompt
        self._steering = steering
        self._router = router  # Enhancement 6
        self._task_runner = _get_task_runner()(state_repo=state_repo, event_bus=event_bus)
        self._tools: ToolCollection | None = None
        # Passed in by the entry point. It was fetched from a Container() built
        # here, in every runner's constructor (W5.3, F28).
        self._retention_agent = retention_agent

        if event_bus and use_rich:
            CLIEventSubscriber(use_rich=use_rich).subscribe_to(event_bus)

    async def close(self) -> None:
        """Tear down the tool collection (HTTP sessions, the shared browser)."""
        if self._tools is not None:
            await self._tools.teardown()
            self._tools = None

    async def _ensure_tools(self) -> ToolCollection:
        if self._tools is None:
            self._tools = await build_tools(
                role=self._role, mcp_config=self._mcp_config, llm_port=self._llm
            )
        return self._tools

    async def _run_retention(self, session_id: str, session_summary: str) -> None:
        """Run RetentionAgent as a background task — never blocks."""
        if self._retention_agent is None:
            return
        try:
            review = await self._retention_agent.review(
                session_id=session_id,
                session_summary=session_summary,
                trust_report=None,
                error_count=0,
                tool_count=0,
            )
            _log.info(
                "RetentionReview %s: %s — %s",
                session_id,
                review.verdict.value,
                review.reasoning[:120],
            )
        except Exception:
            _log.debug("RetentionReview background task failed", exc_info=True)

    async def run_prompt(
        self,
        prompt: str,
        session_id: str | None = None,
        user_id: str = "cli-user",
        agent_id: str = "weebot-cli",
        execution_mode: ExecutionMode = ExecutionMode.INTERACTIVE,
    ) -> AsyncGenerator[AgentEvent, None]:
        # ── Enhancement 7: Detect language ──
        import importlib as _il

        _lang_mod = _il.import_module("weebot.application.services.language_detector")
        lang = _lang_mod.LanguageDetector.detect(prompt)
        if lang != "en":
            language_injection = LanguageDetector.get_injection(lang)
        else:
            language_injection = ""
        """Run a prompt through PlanActFlow, yielding events."""
        session: Session | None = None
        if session_id:
            session = await self._state_repo.load_session(session_id)

        # ── RetentionReview for stale pending sessions ──────────────
        if session is not None and session.status in (SessionStatus.PENDING, SessionStatus.WAITING):
            import time as _time

            if hasattr(session.updated_at, "timestamp"):
                age_hours = (_time.time() - session.updated_at.timestamp()) / 3600
                if age_hours > 24 and self._retention_agent:
                    from weebot.application.services.background_tasks import (
                        get_background_tasks,
                    )

                    _session_summary = session.title or session.id
                    # Same orphan shape as the three in CompletedState: dropped
                    # on the floor, so it was cancelled at asyncio.run()
                    # teardown and any failure went to the loop's default
                    # handler rather than this logger.
                    get_background_tasks().spawn(
                        self._run_retention(session.id, _session_summary),
                        name=f"retention-review:{session.id[:8]}",
                    )

        if session is None:
            session = Session(
                id=session_id or str(uuid.uuid4()), user_id=user_id, agent_id=agent_id
            )
            session = session.model_copy(
                update={"context": session.context.model_copy(update={"last_prompt": prompt})}
            ).add_user_message(prompt)
            await self._state_repo.save_session(session)
        else:
            session = session.model_copy(
                update={"context": session.context.model_copy(update={"last_prompt": prompt})}
            ).add_user_message(prompt)

        # Start behavior tracking for this session
        from weebot.core.behavior_integration import start_session_tracking_async

        behavior_tracker = await start_session_tracking_async(
            session_id=session.id, working_dir=Path.cwd(), user_id=user_id
        )

        if behavior_tracker:
            self._print_behavior_notice(session.id)

        # ── Enhancement 7: Prepend language instruction if non-English ──
        if language_injection:
            # Prepend [LANGUAGE: XX] block so the planner sees it first
            prompt = f"[LANGUAGE: {lang}]  {prompt}"

        tools = await self._ensure_tools()

        # Enhancement 6: route through task router if available
        if self._router is not None:
            flow, task_route = await route_and_create_flow(
                query=prompt,
                session=session,
                llm=self._llm,
                tools=tools,
                router=self._router,
                event_bus=self._event_bus,
                model=self._model,
                skill_prompt=self._skill_prompt,
                mediator=self._mediator,
                steering=self._steering,
                state_repo=self._state_repo,
                execution_mode=execution_mode,
            )
            # Store the route in session context for audit and traceability
            session = session.model_copy(
                update={
                    "context": session.context.model_copy(
                        update={
                            "extra": {
                                **session.context.extra,
                                "task_route": task_route.category.value,
                                "task_complexity": task_route.complexity.value,
                            }
                        }
                    )
                }
            )
        else:
            flow = create_flow(
                flow_type="plan_act",
                session=session,
                llm=self._llm,
                tools=tools,
                event_bus=self._event_bus,
                model=self._model,
                skill_prompt=self._skill_prompt,
                mediator=self._mediator,
                steering=self._steering,
                state_repo=self._state_repo,
                execution_mode=execution_mode,
            )

        async for event in flow.run(prompt):
            # PlanActFlow._emit() already persists every event via
            # save_session(flow._session).  Our local `session` copy
            # lacks flow-side mutations (facts, compaction).  We track
            # only HITL state for the interactive loop — the flow
            # owns canonical persistence.
            if isinstance(event, WaitForUserEvent):
                # Ensure local status is updated for the interactive loop
                session = session.set_status(SessionStatus.WAITING)
            if self._event_bus and not _was_emitted(flow, event):
                await self._event_bus.publish(event)
            yield event

        # Sync flow-mutated state (facts, compaction, status) before final save.
        flow_session = getattr(flow, "_session", None)
        if flow_session is not None:
            # The flow's session is the canonical state after execution
            session = flow_session

        session = settled_status(session)

        await self._state_repo.save_session(session)

        # Stop behavior tracking and show final report
        from weebot.core.behavior_integration import stop_session_tracking_async

        final_stats = await stop_session_tracking_async(session.id, generate_report=True)
        if final_stats:
            self._print_behavior_summary(final_stats)

    async def resume_session(
        self,
        session_id: str,
        answer: str,
        execution_mode: ExecutionMode = ExecutionMode.INTERACTIVE,
    ) -> AsyncGenerator[AgentEvent, None]:
        """Resume a waiting session by injecting a user answer.

        Runs the flow INLINE (not via background task runner) so the
        interactive loop waits for the step to complete before prompting
        for the next task.
        """
        tools = await self._ensure_tools()

        # Load and update the session synchronously
        session = await self._state_repo.load_session(session_id)
        if session is None:
            raise ValueError(f"Session {session_id} not found")
        if session.status != SessionStatus.WAITING:
            raise ValueError(
                f"Session {session_id} is not waiting (status: {session.status.value})"
            )

        # Sanitize credentials from the user's answer before persisting
        from weebot.core.credential_sanitizer import sanitize

        answer = sanitize(answer)

        session = session.add_user_message(answer)
        # Keep status as WAITING — the flow's run() method detects
        # the incomplete plan and resumes execution from the current
        # step.  Setting RUNNING here would bypass the WAITING check
        # and cause a full re-plan.
        await self._state_repo.save_session(session)

        # Run the flow inline — wait for completion
        flow = create_flow(
            flow_type="plan_act",
            session=session,
            llm=self._llm,
            tools=tools,
            event_bus=self._event_bus,
            model=self._model,
            skill_prompt=self._skill_prompt,
            mediator=self._mediator,
            steering=self._steering,
            state_repo=self._state_repo,
            execution_mode=execution_mode,
        )

        async for event in flow.run(answer):
            if isinstance(event, WaitForUserEvent):
                # Ensure local status is updated for the interactive loop
                session = session.set_status(SessionStatus.WAITING)
            if self._event_bus and not _was_emitted(flow, event):
                await self._event_bus.publish(event)
            yield event

        # Sync flow-mutated state (facts, compaction, status) before final save.
        flow_session = getattr(flow, "_session", None)
        if flow_session is not None:
            # The flow's session is the canonical state after execution
            session = flow_session

        session = settled_status(session)

        await self._state_repo.save_session(session)

    async def list_sessions(self, user_id: str | None = None) -> list[Session]:
        """List persisted sessions."""
        return await self._state_repo.list_sessions(user_id=user_id)

    async def flow_undo(self, session_id: str) -> bool:
        """Undo the last plan mutation for a loaded session by rehydrating its flow."""
        session = await self._state_repo.load_session(session_id)
        if session is None:
            return False
        tools = await self._ensure_tools()
        flow = create_flow(
            flow_type="plan_act",
            session=session,
            llm=self._llm,
            tools=tools,
            event_bus=self._event_bus,
            model=self._model,
            skill_prompt=self._skill_prompt,
            mediator=self._mediator,
            steering=self._steering,
        )
        previous = flow.undo()
        if previous is None:
            return False
        session = session.model_copy(
            update={
                "context": session.context.model_copy(
                    update={"extra": {**session.context.extra, "plan_undo": True}}
                )
            }
        )
        await self._state_repo.save_session(session)
        return True

    async def cancel_session(self, session_id: str) -> bool:
        """Cancel a running session."""
        # Stop behavior tracking on cancel
        from weebot.core.behavior_integration import stop_session_tracking_async

        await stop_session_tracking_async(session_id, generate_report=False)
        return await self._task_runner.cancel_session(session_id)

    def _print_behavior_notice(self, session_id: str) -> None:
        """Print notice that behavior tracking is active."""
        try:
            from rich.console import Console
            from rich.panel import Panel

            console = Console()
            console.print(
                Panel(
                    f"[Behavior] Tracking active for session: {session_id[:8]}...\n"
                    f"   All file changes are being recorded to ~/.weebot/ledger/",
                    style="dim",
                    border_style="blue",
                )
            )
        except Exception:
            try:
                print(f"\n🔍 Behavior tracking active: {session_id[:8]}...")
                print("   Recording to ~/.weebot/ledger/\n")
            except UnicodeEncodeError:
                print(f"\n[Behavior] Tracking active for session: {session_id[:8]}...")
                print("   Recording to ~/.weebot/ledger/\n")

    def _print_behavior_summary(self, stats: dict) -> None:
        """Print behavior tracking summary."""
        try:
            from rich.console import Console
            from rich.panel import Panel

            console = Console()

            trust = stats.get("trust_score", 100)
            total = stats.get("trust_details", {}).get("total_actions", 0)

            style = "green" if trust >= 90 else "yellow" if trust >= 70 else "red"

            console.print(
                Panel(
                    f"📊 Session Behavior Report\n"
                    f"   Trust Score: {trust}% | Total Actions: {total}",
                    style=style,
                    border_style=style,
                )
            )
        except Exception:
            trust = stats.get("trust_score", 100)
            total = stats.get("trust_details", {}).get("total_actions", 0)
            try:
                print(f"\n📊 Behavior Report: Trust={trust}%, Actions={total}\n")
            except UnicodeEncodeError:
                print(f"\n[Report] Trust={trust}%, Actions={total}\n")
