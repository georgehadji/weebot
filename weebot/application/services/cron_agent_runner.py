"""Cron Agent Runner — spawns PlanActFlow sessions for cron jobs.

Each cron job tick creates a fresh PlanActFlow with the configured
prompt, attached skills, and toolset.  Results are captured and
forwarded to the delivery service.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from collections.abc import Callable

from weebot.domain.models.cron_job import CronJobRecord
from weebot.domain.models.session import Session as WeebotSession

logger = logging.getLogger(__name__)


class CronAgentRunner:
    """Runs a single cron agent task by spawning a PlanActFlow.

    The runner creates a temporary session, runs the flow with the
    configured prompt, and returns the result for delivery.

    The flow factory is injected rather than imported so this service does
    not depend on the interfaces layer — the same pattern ``BenchmarkRunner``
    uses. The composition root supplies ``interfaces.factories.create_flow``.
    """

    def __init__(
        self,
        llm: Any | None = None,
        state_repo: Any | None = None,
        tool_registry: Any | None = None,
        flow_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._llm = llm
        self._state_repo = state_repo
        self._tool_registry = tool_registry
        self._flow_factory = flow_factory

    async def run(self, job: CronJobRecord) -> str:
        """Execute a cron job and return the result text.

        Everything the job runs -- the flow, and every tool call inside it --
        sees ``in_cron_job()`` as True, so the schedule tool refuses to
        schedule and a job cannot schedule itself into a loop.

        This used to set ``os.environ["WEEBOT_CRON_CONTEXT"] = "1"`` and never
        unset it. The scheduler runs jobs inside the web server's process, so
        after the first job, scheduling would have been disabled for every
        user's session until a restart. See weebot/core/cron_context.py.

        Args:
            job: The cron job to execute.

        Returns:
            The flow's final response text.
        """
        from weebot.core.cron_context import cron_job_context

        from weebot.application.services.tool_approval import DenyApproval, approval_scope

        # No human answers a cron job: tool-call approvals are refused (ADR-013).
        with cron_job_context(), approval_scope(approval=DenyApproval()):
            return await self._run(job)

    async def _run(self, job: CronJobRecord) -> str:
        import uuid

        session_id = f"cron-{job.id}-{uuid.uuid4().hex[:8]}"
        session = WeebotSession(id=session_id, user_id="cron-agent", agent_id="cron-agent")

        # Build tools from configured toolset
        tools = None
        if self._tool_registry and job.attached_toolsets:
            for toolset in job.attached_toolsets:
                try:
                    tools = self._tool_registry.create_tool_collection(toolset)
                    if tools:
                        break
                except ValueError:
                    continue

        if tools is None and self._tool_registry:
            try:
                tools = self._tool_registry.create_tool_collection("automation")
            except ValueError:
                pass

        # Create and run the flow
        if self._flow_factory is None:
            raise RuntimeError(
                "CronAgentRunner requires a flow_factory. Construct it with "
                "flow_factory=create_flow from weebot.interfaces.factories "
                "(the composition root owns that import, not this service)."
            )

        flow = self._flow_factory(
            flow_type="plan_act",
            session=session,
            llm=self._llm,
            tools=tools,
            model=job.model,
            state_repo=self._state_repo,
            profile_name=None,
        )

        # Build the prompt with skill injections
        prompt_parts = [job.prompt]
        if job.attached_skills:
            skill_context = "\n".join(f"- {skill}" for skill in job.attached_skills)
            prompt_parts.insert(0, f"Attached skills:\n{skill_context}\n")

        full_prompt = "\n".join(prompt_parts)

        # Run with timeout.
        #
        # This was `async for event in asyncio.wait_for(flow.run(...), ...)`.
        # flow.run() is an async generator, and wait_for accepts an awaitable,
        # not an async iterable -- so it raised TypeError before producing an
        # event, the handler below caught it, and the job "succeeded" with
        # "Cron job failed: ..." as its output, which the delivery service then
        # sent to the job's channel as though it were a result. The timeout has
        # to wrap a coroutine that consumes the generator.
        response = ""
        error = ""

        async def _consume() -> None:
            nonlocal response, error
            async for event in flow.run(full_prompt):
                if getattr(event, "type", "") == "message":
                    response = getattr(event, "message", "") or response
                elif getattr(event, "type", "") == "error":
                    error = getattr(event, "error", "") or error

        try:
            await asyncio.wait_for(_consume(), timeout=job.max_runtime_seconds)
        except TimeoutError:
            response = f"⚠️ Cron job timed out after {job.max_runtime_seconds} seconds."
            logger.warning("Cron job %s timed out", job.id)
        except Exception as exc:
            response = f"⚠️ Cron job failed: {exc}"
            logger.error("Cron job %s failed: %s", job.id, exc)
        finally:
            # Built for this run alone: an open browser would outlive it in the server.
            if tools is not None:
                try:
                    await tools.teardown()
                except Exception as exc:
                    logger.warning("Tool teardown failed for cron job %s: %s", job.id, exc)

        # A flow reports some failures as events only; a run that answered nothing failed.
        if not response and error:
            logger.error("Cron job %s failed: %s", job.id, error)
            return f"⚠️ Cron job failed: {error}"
        return response or "(no output)"
