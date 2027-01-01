"""Dream CLI — scan, list, and build from IdeaContracts.

Usage:
    python -m cli.main dream scan          # Run DreamerAgent + IdeaGate cycle
    python -m cli.main dream list          # List pending Ideas
    python -m cli.main dream build <id>    # Run PlanActFlow on an approved Idea
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape
from rich.table import Table


logger = logging.getLogger(__name__)
console = Console()


def _ideas_path() -> Path:
    from weebot.config.settings import WORKSPACE_ROOT

    return WORKSPACE_ROOT / ".weebot" / "dream_ideas.json"  # git-ignored


def _load_ideas() -> dict[str, dict]:
    """Approved ideas by id. Each command is its own process, so they are kept in a file."""
    path = _ideas_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise click.ClickException(f"Cannot read the saved ideas {path}: {exc}") from exc


@click.group()
def dream() -> None:
    """DreamAgent commands — idea scanning and gate chain."""
    pass


@dream.command("scan")
@click.option("--max-contracts", default=5, type=int, help="Max ideas to generate")
def dream_scan(max_contracts: int) -> None:
    """Run DreamerAgent + IdeaGate cycle and print approved ideas."""

    async def _run() -> None:
        from weebot.interfaces.factories import shared_container

        container = shared_container()  # one container per process

        dreamer = container.get("dreamer_agent")
        if dreamer is None:
            console.print("[red]DreamerAgent not configured in DI[/red]")
            return

        # Gather signals
        from weebot.application.ports.event_store_port import EventStorePort

        event_store = container.get(EventStorePort)
        failed_events = (
            await event_store.query_recent_events(event_type="error", limit=30)
            if event_store
            else []
        )

        # Dream
        console.print("[yellow]Dreaming...[/yellow]")
        contracts = await dreamer.dream(
            opportunity_proposals=[],
            failed_step_events=failed_events,
            audit_violations=[],
            session_id="dream_scan",
        )

        if not contracts:
            console.print("[dim]No ideas surfaced this cycle.[/dim]")
            return

        console.print(f"[green]Dreamer produced {len(contracts)} idea(s)[/green]")

        # Gate -- the container's, with the critic and verifier role tiers. This
        # used to hand-assemble both reviewers on the default LLMPort, so the
        # "idea_gate" binding that configures them properly was never used.
        gate = container.get("idea_gate")
        approved = await gate.process(contracts)

        # Store for later use
        if approved:
            from weebot.core.durable_state import write_text_atomic

            ideas = _load_ideas() | {c.id: c.model_dump(mode="json") for c in approved}
            write_text_atomic(_ideas_path(), json.dumps(ideas, indent=2))

        # Render table
        table = Table(title="Idea Contracts")
        table.add_column("ID", style="cyan")
        table.add_column("Title", style="green")
        table.add_column("Heat", style="yellow")
        table.add_column("Effort", style="magenta")
        table.add_column("Status")

        for c in contracts:
            status = (
                "[green]APPROVED[/green]"
                if c.id in {a.id for a in approved}
                else f"[dim]{c.intent_verdict or c.main_verdict or 'pending'}[/dim]"
            )
            table.add_row(
                c.id[:12], escape(c.title[:40]), f"{c.heat_score:.2f}", c.estimated_effort, status
            )
        console.print(table)

        if approved:
            console.print(
                f"\n[green]✓ {len(approved)} idea(s) approved.[/green] "
                "Run [bold]python -m cli.main dream build <id>[/bold] to execute."
            )

    asyncio.run(_run())


@dream.command("list")
def dream_list() -> None:
    """List pending IdeaContracts."""
    ideas = _load_ideas()
    if not ideas:
        console.print("[dim]No ideas in store. Run 'dream scan' first.[/dim]")
        return

    table = Table(title="Stored IdeaContracts")
    table.add_column("ID", style="cyan")
    table.add_column("Title", style="green")
    table.add_column("Heat", style="yellow")
    table.add_column("Intent", style="magenta")
    table.add_column("Main", style="blue")

    for cid, data in ideas.items():
        table.add_row(
            cid[:12],
            escape(data.get("title", "?")[:40]),
            f"{data.get('heat_score', 0):.2f}",
            data.get("intent_verdict", "—"),
            data.get("main_verdict", "—"),
        )
    console.print(table)


@dream.command("build")
@click.argument("contract_id")
def dream_build(contract_id: str) -> None:
    """Load an approved IdeaContract and run PlanActFlow on its prompt."""

    async def _run() -> None:
        # The tables show the first 12 characters of an id, so a unique start is enough.
        matches = [d for cid, d in _load_ideas().items() if cid.startswith(contract_id)]
        if len(matches) != 1:
            problem = "matches more than one idea" if matches else "not found"
            raise click.ClickException(f"IdeaContract {contract_id} {problem}")
        data = matches[0]

        from weebot.domain.models.idea_contract import IdeaContract

        contract = IdeaContract(**data)

        from weebot.application.ports.state_repo_port import StateRepositoryPort
        from weebot.application.ports.llm_port import LLMPort
        from weebot.domain.models.session import Session

        from weebot.interfaces.factories import shared_container

        container = shared_container()  # one container per process

        llm = container.get(LLMPort)
        state_repo = container.get(StateRepositoryPort)
        session = Session(id=f"dream_{contract.id[:8]}", user_id="dreamer")
        await state_repo.save_session(session)

        from weebot.interfaces.cli.agent_runner import AgentRunner
        from weebot.interfaces.cli.event_logger import CLIEventSubscriber
        from weebot.domain.models.event import WaitForUserEvent

        from weebot.application.cqrs.mediator import Mediator

        # Was container.get("mediator"). Mediator is bound by type, not by that
        # string, so building an idea raised KeyError before the runner existed.
        runner = AgentRunner(
            llm=llm,
            state_repo=state_repo,
            mediator=container.get(Mediator),
            use_rich=False,
            retention_agent=container.get("retention_agent"),
        )
        subscriber = CLIEventSubscriber(use_rich=True)

        console.print(f"[bold]Building idea: {escape(contract.title)}[/bold]")
        console.print(f"  Prompt: {escape(contract.prompt[:100])}...")
        console.print()

        async for event in runner.run_prompt(contract.prompt, session_id=session.id):
            await subscriber.on_event(event)
            if isinstance(event, WaitForUserEvent):
                # to_thread: a bare input() here would block the event loop,
                # freezing the runner's own background tasks while it waits.
                # The subscriber above already printed the question (F37).
                answer = await asyncio.to_thread(input, "\nYour answer: ")
                async for resume_event in runner.resume_session(session.id, answer):
                    await subscriber.on_event(resume_event)
                break

    asyncio.run(_run())
