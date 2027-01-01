"""CLI commands — cron"""

from __future__ import annotations

import click
from rich.console import Console
from rich.markup import escape

console = Console()


@click.group()
def cron() -> None:
    """Schedule recurring tasks with natural language."""
    pass


@cron.command("schedule")
@click.argument("schedule_text", nargs=-1, required=True)
@click.option("--task", required=True, help="Task description to execute")
@click.option("--name", default=None, help="Job name (default: auto-generated)")
def cron_schedule(schedule_text: tuple[str, ...], task: str, name: str | None) -> None:
    """Schedule a recurring task using natural language.

    SCHEDULE_TEXT is a natural-language schedule like
    "every Friday at 2pm" or "every 3 hours".

    Example:
        weebot cron schedule "every day at 9am" --task "Run daily report"
        weebot cron schedule "every Monday" --task "Weekly security audit"
    """
    import uuid

    from cli.commands.cron_agent import add_and_report
    from weebot.domain.models.cron_job import CronJobRecord
    from weebot.scheduling.nl_cron import parse_schedule

    text = " ".join(schedule_text)
    parsed = parse_schedule(text)
    if parsed is None:
        raise click.ClickException(
            f"Could not parse schedule: '{text}'. "
            "Try: 'every day at 9am', 'every Monday at 2pm', 'every 3 hours'."
        )
    # A task given to the agent is a cron-agent job: the server loads and runs those.
    add_and_report(
        CronJobRecord(
            id=f"cron-{uuid.uuid4().hex[:8]}",
            name=name or f"Scheduled: {task[:40]}",
            schedule=parsed["cron_expression"],
            prompt=task,
            attached_toolsets=["automation"],
        )
    )
    console.print(f"Runs {parsed['description']}. See `cron-agent list` to manage it.")


@cron.command("list")
def cron_list() -> None:
    """List all scheduled cron jobs."""
    import asyncio

    async def _run() -> None:
        from weebot.scheduling.scheduler import SchedulingManager
        from rich.table import Table

        mgr = SchedulingManager()
        jobs = mgr.list_jobs()

        if not jobs:
            console.print("[dim]No scheduled jobs.[/dim]")
            return

        table = Table(title="Scheduled Jobs")
        table.add_column("ID", style="cyan")
        table.add_column("Name")
        table.add_column("Schedule")
        table.add_column("Enabled", style="green")

        for j in jobs:
            schedule = (
                j.trigger_config.get("cron_expression", j.trigger_type)
                if hasattr(j, "trigger_config")
                else j.trigger_type
            )
            enabled = "✓" if getattr(j, "enabled", True) else "✗"
            if j.cannot_run:
                enabled = "cannot run"
            table.add_row(
                getattr(j, "job_id", "?")[:12],
                escape(getattr(j, "name", "?")[:40]),
                str(schedule)[:20],
                enabled,
            )
        console.print(table)

    asyncio.run(_run())


@cron.command("remove")
@click.argument("job_id")
def cron_remove(job_id: str) -> None:
    """Remove a scheduled job by ID."""
    import asyncio

    async def _run() -> None:
        from weebot.scheduling import cron_agent_store
        from weebot.scheduling.scheduler import SchedulingManager

        # A cron-agent job left in its file would be scheduled again at the next start.
        jobs = cron_agent_store.load_jobs()
        saved = jobs.pop(job_id, None) is not None
        if saved:
            cron_agent_store.save_jobs(jobs)
        mgr = SchedulingManager()
        if not await mgr.delete_job(job_id) and not saved:
            raise click.ClickException(f"No job '{job_id}'")
        console.print(f"[green]✓[/green] Removed job '[cyan]{job_id}[/cyan]'")

    asyncio.run(_run())


@click.command()
def companion() -> None:
    """Start the Windows desktop companion (system tray + global hotkey).
    Requires optional dependencies: pystray, keyboard, and tkinter.
    """

    async def _run():
        from weebot.interfaces.windows import run_companion

        await run_companion()
