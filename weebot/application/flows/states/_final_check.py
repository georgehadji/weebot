"""What the final check's gates count as a blocked call, and how a failed gate is told."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from weebot.application.agents.executor._error_handler import classify_tool_error
from weebot.domain.models.event import AgentEvent, ToolEvent, ToolStatus

_EGRESS_BLOCK = "outbound action blocked"  # _tool_executor._egress_blocked_result
_BLOCK_CLASSES = ("security_blocked", "policy_denied", "confirmation_required")

_PLAIN = {
    "unresolved_errors": "an error was not resolved",
    "verification_stale_after_edit": "no passing check ran after the last code change",
}
# Says something about the run's cost, not about its result.
_NOT_ABOUT_THE_RESULT = ("token_budget_exceeded",)


def _was_blocked(event: ToolEvent) -> bool:
    """Only an error that says so: a file that contains the word "blocked" is no block."""
    if not event.is_error:
        return False
    text = event.result or ""
    return classify_tool_error(text) in _BLOCK_CLASSES or _EGRESS_BLOCK in text.lower()


def unresolved_blocks(events: Iterable[AgentEvent]) -> list[str]:
    """Tools with a blocked call and no call that worked, in the order they were blocked."""
    blocked: dict[str, None] = {}
    worked: set[str] = set()
    for event in events:
        if not isinstance(event, ToolEvent) or event.status is not ToolStatus.CALLED:
            continue
        if _was_blocked(event):
            blocked[event.tool_name] = None
        elif not event.is_error:
            worked.add(event.tool_name)
    return [name for name in blocked if name not in worked]


def failed_check_notice(gate_failures: Sequence[str]) -> str | None:
    """The message for the person when a gate failed, or None when there is nothing to say."""
    problems = [_in_words(g) for g in gate_failures if g not in _NOT_ABOUT_THE_RESULT]
    if not problems:
        return None
    return (
        f"Note: the final check found a problem with this result: {'; '.join(problems)}. "
        "Please check it yourself before you rely on it."
    )


def _in_words(gate: str) -> str:
    name, _, detail = gate.partition(":")
    if name == "blocked_commands":
        return f"a blocked call never ran ({detail.replace(',', ', ')})"
    if name == "outcome_missed":
        return f"the success metric was missed ({detail})"
    if name == "outcome_partial":
        return f"the success metric was only partly met ({detail})"
    return _PLAIN.get(name) or detail or name
