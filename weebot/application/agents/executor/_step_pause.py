"""Hold a step at a tool approval, and carry it on after the answer.

The state lives in ``services/paused_steps`` because the resume runs in a new
``ExecutorAgent``; this module is what that state means to an executor.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from weebot.application.agents.executor._iteration_guard import IterationGuard
from weebot.application.agents.executor._tool_batch import BatchOutcome, ToolBatchRunner
from weebot.application.services.paused_steps import PausedStep, paused_steps

if TYPE_CHECKING:
    from weebot.application.agents.executor._base import ExecutorAgent
    from weebot.domain.models.plan import Step


def hold_paused_step(
    executor: ExecutorAgent,
    session_id: str,
    step: Step,
    outcome: BatchOutcome,
    guard: IterationGuard,
    batch: ToolBatchRunner,
    thoughts: int,
) -> None:
    """Keep what the step needs to go on, when it stopped at a call that needs approval."""
    if not outcome.waiting:
        return
    paused_steps().hold(
        session_id,
        PausedStep(
            step_id=step.id,
            description=step.description,
            conversation=list(executor._conversation_buffer),
            waiting=outcome.waiting,
            notes=outcome.notes,
            guard=guard,
            batch=batch,
            turns_used=executor._step_budget.used,
            thoughts=thoughts,
            step_result=outcome.step_result,
            events=list(batch.called),
        ),
    )


async def open_step(
    executor: ExecutorAgent, session_id: str, step: Step
) -> tuple[IterationGuard, ToolBatchRunner, int, BatchOutcome]:
    """The step's guard, batch runner, thought count and first outcome (empty for a new step).

    After an approval pause: restore the conversation and run the call the person was asked
    about. Starting over made the model write a new call, which asked again.
    """
    held = paused_steps().take(session_id, step)
    if held is None:
        executor.events_before_pause = []
        config = executor._guard_config
        return IterationGuard(step.id, config), ToolBatchRunner(config), 0, BatchOutcome()

    executor.events_before_pause = list(held.events)
    # In place: the compressor and the tool executor hold the same buffer.
    executor._conversation_buffer.clear()
    executor._conversation_buffer.extend(held.conversation)
    for _ in range(held.turns_used):  # a pause does not refill the step's turns
        executor._step_budget.consume()
    held.guard.exclude_wait(time.monotonic() - held.held_at)
    outcome = await held.batch.resume(
        executor,
        step,
        held.waiting,
        held.guard,
        step_result=held.step_result,
        notes=held.notes,
    )
    return held.guard, held.batch, held.thoughts, outcome
