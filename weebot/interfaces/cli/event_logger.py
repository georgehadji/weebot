"""CLI event subscriber that pretty-prints agent events."""

from __future__ import annotations

from rich.markup import escape
from rich.text import Text

from weebot.application.ports.event_bus_port import EventBusPort
from weebot.domain.models.event import (
    AgentEvent,
    DoneEvent,
    ErrorEvent,
    MessageEvent,
    PlanEvent,
    PlanReviewEvent,
    StepEvent,
    ThoughtEvent,
    TitleEvent,
    ToolEvent,
    VerificationEvent,
    WaitForUserEvent,
)


def _format_event(event: AgentEvent) -> str:
    """One event as rich markup; the event's own text is escaped."""
    if isinstance(event, TitleEvent):
        return f"\n[bold cyan]📋 {escape(event.title)}[/bold cyan]"
    if isinstance(event, PlanEvent):
        return "[dim]Plan created/updated[/dim]"
    if isinstance(event, PlanReviewEvent):
        # The steps follow in the WaitForUserEvent question; one line is enough.
        return f"[dim]Plan ready for review ({event.step_count} steps)[/dim]"
    if isinstance(event, StepEvent):
        if event.status.value == "completed":
            return f"  ✅ Step {event.step_id}: {escape(event.description)} (completed)"
        elif event.status.value == "failed":
            return f"  ❌ Step {event.step_id}: {escape(event.description)} (failed)"
        return f"  ▶️ Step {event.step_id}: {escape(event.description)} ({event.status.value})"
    if isinstance(event, ToolEvent):
        if event.status.value == "calling":
            return f"    🔧 Calling {event.tool_name}({escape(str(event.function_args))})"
        return f"    🔧 {event.tool_name} -> {escape(str(event.result)[:120])}"
    if isinstance(event, MessageEvent):
        return f"  💬 {escape(event.message)}"
    if isinstance(event, ThoughtEvent):
        return f"    [dim italic]🤔 {escape(event.thought)}[/dim italic]"
    if isinstance(event, WaitForUserEvent):
        return f"\n[bold yellow]❓ {escape(event.question)}[/bold yellow]"
    if isinstance(event, ErrorEvent):
        return f"\n[bold red]⚠️ Error: {escape(event.error)}[/bold red]"
    if isinstance(event, DoneEvent):
        if event.status == "failed":
            return "\n[bold red]✗ Finished with failed steps[/bold red]"
        return "\n[bold green]✨ Done[/bold green]"
    if isinstance(event, VerificationEvent):
        if (event.answer or "").strip().lower().startswith("unknown"):
            verdict = "unverifiable"
        else:
            verdict = "consistent" if event.consistent else "inconsistent"
        return f"    [dim]🔎 Check: {escape(event.question)} ({verdict})[/dim]"
    # Never the pydantic repr: an unlisted type prints its name, one line.
    return f"    [dim]· {getattr(event, 'type', type(event).__name__)}[/dim]"


class CLIEventSubscriber:
    """Subscriber that prints events to the console."""

    def __init__(self, use_rich: bool = True) -> None:
        self.use_rich = use_rich

    async def on_event(self, event: AgentEvent) -> None:
        line = _format_event(event)
        if self.use_rich:
            try:
                from rich.console import Console

                Console().print(line)
                return
            except Exception:
                pass
        line = Text.from_markup(line).plain
        # Safe print with encoding fallback
        try:
            print(line)
        except UnicodeEncodeError:
            # Fallback for Windows terminals without UTF-8
            safe_line = line.encode("ascii", "ignore").decode("ascii")
            print(safe_line)

    def subscribe_to(self, bus: EventBusPort) -> None:
        bus.subscribe(self.on_event)
