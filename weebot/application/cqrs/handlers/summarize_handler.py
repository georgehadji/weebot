"""SummarizeHandler — handles Summarize command.

LIVE — dispatched from ``application/flows/states/summarizing.py`` on
every Plan-Act flow completion. Not actually deprecated: it's an
agent-calling handler (invokes ExecutorAgent) that genuinely benefits
from mediator infra (event fan-out, pipeline behaviors). The prior
``DeprecationWarning`` here was inaccurate — see
tasks/specs/pre_existing_architecture_debt_plan.md, RC-1.
"""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING

from weebot.application.cqrs.base import CommandHandler, CommandResult

if TYPE_CHECKING:
    from weebot.application.ports.llm_port import LLMPort
    from weebot.application.ports.state_repo_port import StateRepositoryPort

from weebot.application.cqrs.commands import SummarizeCommand

# SummarizeHandler delegates to ExecutorAgent — no extra imports needed


class SummarizeHandler(CommandHandler):
    """Generate a final summary via the executor agent through the mediator."""

    def __init__(self, llm: LLMPort, state_repo: StateRepositoryPort | None = None):
        self._llm = llm
        self._state_repo = state_repo

    async def handle(self, command: SummarizeCommand) -> CommandResult:
        from weebot.application.agents.executor import ExecutorAgent
        from weebot.application.agents.executor._iteration_guard import DEFAULT_MAX_CONTEXT_TURNS
        from weebot.application.models.tool_collection import ToolCollection
        from weebot.domain.models.event import MessageEvent

        try:
            # Load session if state_repo is available (best-effort —
            # the flow state also persists via _emit, but direct
            # callers of this handler need their own persistence).
            if self._state_repo:
                session = await self._state_repo.load_session(command.session_id)
            else:
                session = None

            # A new executor knows nothing of the run: give it the conversation to summarize.
            conversation = [
                {"role": event.role, "content": event.message}
                for event in (session.events if session is not None else ())
                if isinstance(event, MessageEvent)
            ]
            executor = ExecutorAgent(
                llm=self._llm,
                tools=ToolCollection(),
                conversation_buffer=deque(conversation, maxlen=DEFAULT_MAX_CONTEXT_TURNS),
            )
            events: list[dict] = []
            async for event in executor.summarize():
                events.append(event.model_dump())
                if session is not None:
                    session = session.add_event(event)

            if session is not None:
                await self._state_repo.save_session(session)

            return CommandResult.ok(
                data={"session_id": command.session_id, "events": events, "status": "summarized"}
            )
        except Exception as exc:
            return CommandResult.fail(error=str(exc), error_code="SUMMARIZE_ERROR")
