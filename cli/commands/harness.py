import asyncio
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape
from datetime import UTC
from cli.ui import print_plain
from weebot.config.constants import DB_SESSIONS_PATH

console = Console()


def _answer_scorer(container):
    """The container's ScoringPort, unless WEEBOT_SCORING_MODE leaves answers unscored."""
    from weebot.application.ports.scoring_port import ScoringPort
    from weebot.config import feature_flags

    if feature_flags.SCORING_MODE == "plan_outcome":
        return None
    return container.get(ScoringPort)


async def _tool_runner(model: str | None, skill_name: str):
    """A BenchmarkRunner over the flow ``flow run`` builds: tools, AUTO mode, shared container.

    Returns ``(runner, tools)``; the caller tears the tools down. The earlier target flow
    factory passed ``tools=None`` (no tool-using task could run) and a StructuredLogger that
    crashed the flow on a ``%s`` log call.
    """
    from weebot.application.cqrs.mediator import Mediator
    from weebot.application.harness.metrics import UsageTally
    from weebot.application.harness.runner import BenchmarkRunner
    from weebot.application.harness.scorer import TaskScorer
    from weebot.application.ports.event_bus_port import EventBusPort
    from weebot.application.ports.llm_port import LLMPort
    from weebot.application.ports.state_repo_port import StateRepositoryPort
    from weebot.domain.models.execution_mode import ExecutionMode
    from weebot.interfaces.factories import build_tools, create_flow, shared_container

    container = shared_container()
    llm = container.create_llm_for_model(model) if model else container.get(LLMPort)
    tools = await build_tools(role="admin", llm_port=llm)
    state_repo = container.get(StateRepositoryPort)
    bus = container.get(EventBusPort)
    tally = UsageTally()
    bus.subscribe_domain(tally.on_domain_event)

    def factory(session):
        return create_flow(
            flow_type="plan_act",
            session=session,
            llm=llm,
            tools=tools,
            event_bus=bus,
            model=model,
            mediator=container.get(Mediator),
            state_repo=state_repo,
            execution_mode=ExecutionMode.AUTO,
        )

    runner = BenchmarkRunner(
        flow_factory=factory,
        scorer=TaskScorer(),
        skill_name=skill_name,
        answer_scorer=_answer_scorer(container),
        usage=tally,
        prepare=state_repo.save_session,
    )
    return runner, tools


def _cost_line(records: list[dict]) -> str:
    """Tokens, USD and edit-failure loops per solved task, for the plan's before/after tables."""
    solved = sum(1 for r in records if r.get("passed"))
    total = {k: sum(r.get("metrics", {}).get(k, 0) for r in records) for k in _METRIC_KEYS}
    tokens = total["prompt_tokens"] + total["completion_tokens"]
    per = max(solved, 1)
    return (
        f"Per solved task: {tokens / per:,.0f} tokens, ${total['cost_usd'] / per:.4f}, "
        f"{total['llm_calls'] / per:.1f} LLM calls. Edit-failure loops: "
        f"{total['edit_failure_loops']}."
    )


_METRIC_KEYS = ("llm_calls", "prompt_tokens", "completion_tokens", "cost_usd", "edit_failure_loops")


@click.group()
def benchmark() -> None:
    """Run weebot agents against SIA-compatible benchmark tasks."""


@benchmark.command("model")
@click.argument("model_id")
@click.option(
    "--max-cost", default=0.50, type=float, show_default=True, help="Abort above this estimate"
)
def benchmark_model(model_id: str, max_cost: float) -> None:
    """Measure MODEL_ID on the capability suites and save its quality profile.

    About 60 billed calls. The model router reads the saved profile, merged axis
    by axis over the seeded one.
    """
    import asyncio

    from weebot.application.ports.llm_port import LLMPort
    from weebot.config import capability_profiles
    from weebot.infrastructure.benchmark.runner import BenchmarkRunner, CostGuardError
    from weebot.interfaces.factories import shared_container

    llm = shared_container().get(LLMPort)

    async def call_llm(model, messages):
        return await llm.chat(messages=messages, model=model)

    try:
        profile = asyncio.run(
            BenchmarkRunner(call_llm=call_llm, cost_ceiling=max_cost).run(model_id)
        )
    except CostGuardError as exc:
        raise click.ClickException(str(exc)) from exc
    if profile is None:
        raise click.ClickException(f"every benchmark call failed for {model_id}")
    capability_profiles.save_benchmark_profile(profile)
    for axis, score in sorted(profile.axes.items(), key=lambda kv: kv[0].value):
        console.print(f"  {axis.value:12} {score:.1f}")
    console.print(f"[green]Saved the benchmark profile for {model_id}.[/green]")


@benchmark.command("list")
@click.argument("tasks_dir", type=click.Path(exists=True))
def benchmark_list(tasks_dir: str) -> None:
    """List all benchmark tasks found in TASKS_DIR."""
    from pathlib import Path
    from weebot.application.harness.loader import TaskLoader

    tasks = TaskLoader.load_all_from_dir(Path(tasks_dir))
    if not tasks:
        console.print("[yellow]No tasks found.[/yellow]")
        return
    for task in tasks:
        tags = ", ".join(task.tags) if task.tags else "—"
        console.print(
            f"[bold]{task.task_id}[/bold]  " f"({len(task.samples)} samples, tags: {tags})"
        )


@benchmark.command("run")
@click.argument("task_path", type=click.Path(exists=True))
@click.option("--skill-name", default="general", show_default=True)
@click.option("--model", default=None, help="Override LLM model")
@click.option("--sample", "sample_idx", default=0, type=int, show_default=True)
@click.option("--db", default=DB_SESSIONS_PATH, help="Ignored; kept for old scripts.")
def benchmark_run(
    task_path: str, skill_name: str, model: str | None, sample_idx: int, db: str
) -> None:
    """Run one sample from a benchmark task at TASK_PATH."""
    import asyncio
    import json
    from pathlib import Path
    from weebot.application.harness.loader import TaskLoader

    async def _run() -> None:
        task = TaskLoader.load_from_dir(Path(task_path))
        runner, tools = await _tool_runner(model, skill_name)
        try:
            result = await runner.run_task(task, sample_idx)
        finally:
            await tools.teardown()
        print_plain(json.dumps(result.to_dict(), indent=2))
        status = "[green]PASS[/green]" if result.passed else "[red]FAIL[/red]"
        console.print(f"Score: {result.score:.3f}  {status}")

    asyncio.run(_run())


@benchmark.command("batch")
@click.argument("tasks_dir", type=click.Path(exists=True))
@click.option("--skill-name", default="general", show_default=True)
@click.option("--model", default=None, help="Override LLM model")
@click.option("--concurrency", default=4, type=int, show_default=True)
@click.option("--output", "-o", default="benchmark_results.json", show_default=True)
@click.option("--db", default=DB_SESSIONS_PATH, help="Ignored; kept for old scripts.")
def benchmark_batch(
    tasks_dir: str, skill_name: str, model: str | None, concurrency: int, output: str, db: str
) -> None:
    """Run all samples in all tasks under TASKS_DIR and write results to OUTPUT."""
    import asyncio
    import json
    from pathlib import Path
    from weebot.application.harness.loader import TaskLoader

    async def _run() -> None:
        tasks = TaskLoader.load_all_from_dir(Path(tasks_dir))
        if not tasks:
            console.print("[yellow]No tasks found.[/yellow]")
            return

        runner, tools = await _tool_runner(model, skill_name)
        try:
            results = await runner.run_batch(tasks, concurrency=concurrency)
        finally:
            await tools.teardown()
        records = [r.to_dict() for r in results]
        await asyncio.to_thread(
            Path(output).write_text, json.dumps(records, indent=2), encoding="utf-8"
        )

        passed = sum(1 for r in results if r.passed)
        console.print(f"[green]{passed}[/green]/{len(results)} passed. Results → {output}")
        console.print(_cost_line(records))

    asyncio.run(_run())


@benchmark.command("report")
@click.argument("results_file", type=click.Path(exists=True))
def benchmark_report(results_file: str) -> None:
    """Pretty-print a benchmark results JSON file."""
    import json
    from pathlib import Path

    records = json.loads(Path(results_file).read_text(encoding="utf-8"))
    if not records:
        console.print("[yellow]Empty results file.[/yellow]")
        return

    passed = sum(1 for r in records if r.get("passed"))
    avg_score = sum(r.get("score", 0.0) for r in records) / len(records)
    console.print(
        f"[bold]Results:[/bold] {passed}/{len(records)} passed, avg score {avg_score:.3f}"
    )
    console.print(_cost_line(records))
    console.print("")

    for r in records:
        status = "[green]✓[/green]" if r.get("passed") else "[red]✗[/red]"
        console.print(
            f"  {status} {r['task_id']}[{r['sample_idx']}]  "
            f"score={r['score']:.3f}  "
            f"answer={escape(repr(r.get('answer', '')))}"
        )


@click.group()
def harness() -> None:
    """Generate and manage agent team harnesses for domain-specific workflows."""
    pass


@harness.command("generate")
@click.argument("domain")
@click.option("--output-dir", default=".", help="Output directory (default: current)")
@click.option("--dry-run", is_flag=True, help="Show what would be generated without writing")
def harness_generate(domain: str, output_dir: str, dry_run: bool) -> None:
    """Generate an agent team harness for a domain description.

    DOMAIN is a natural language description of the work, e.g.
    "deep research with web scraping and academic sources".

    Creates agent definitions in .claude/agents/ and skills in
    .claude/skills/ tailored to the domain.
    """

    async def _run() -> None:
        from weebot.application.flows.harness_generation_flow import HarnessGenerationFlow
        from rich.console import Console

        console = Console()

        if dry_run:
            flow = HarnessGenerationFlow(output_dir=output_dir)
            arch = await flow.generate(domain)

            console.print(f"[bold]Domain:[/bold] {arch.domain}")
            console.print(f"[bold]Pattern:[/bold] {arch.pattern.value}")
            console.print(f"\n[bold]Agents ({len(arch.agents)}):[/bold]")
            for a in arch.agents:
                console.print(f"  [cyan]{a.name}[/cyan] — {a.role}")
            console.print(f"\n[bold]Skills ({len(arch.skills)}):[/bold]")
            for s in arch.skills:
                console.print(f"  [green]{s.name}[/green] — {s.description[:60]}")
            console.print("\n[dim]Dry run — no files written.[/dim]")
            return

        flow = HarnessGenerationFlow(output_dir=output_dir)
        arch = await flow.generate_and_write(domain)

        console.print(
            f"[green]✓[/green] Generated [bold]{arch.pattern.value}[/bold] harness for '[cyan]{arch.domain}[/cyan]'"
        )
        console.print(f"  Agents: {len(arch.agents)}")
        console.print(f"  Skills: {len(arch.skills)}")
        console.print(f"  Output: {Path(output_dir).resolve() / '.claude'}")

    asyncio.run(_run())


@harness.command("evolve")
@click.option(
    "--harness-path",
    default="weebot/config/harness/v0.2.0.yaml",
    show_default=True,
    help="Base harness YAML path",
)
@click.option(
    "--output-dir",
    default=None,
    help="Output directory for evolved harnesses (default: <harness_path>/evolved/)",
)
@click.option(
    "--held-in-tasks", "-i", multiple=True, help="Task IDs for held-in evaluation (repeatable)"
)
@click.option(
    "--held-out-tasks", "-o", multiple=True, help="Task IDs for held-out evaluation (repeatable)"
)
@click.option("--max-proposals", default=3, type=int, show_default=True)
@click.option(
    "--iterations",
    default=1,
    type=int,
    show_default=True,
    help="Number of Self-Harness optimization iterations",
)
@click.option("--db", default=DB_SESSIONS_PATH, show_default=True)
@click.option(
    "--quality-signal",
    is_flag=True,
    help="Score failed gate runs' output with one model call each (billed)",
)
def harness_evolve(
    harness_path: str,
    output_dir: str | None,
    held_in_tasks: tuple[str, ...],
    held_out_tasks: tuple[str, ...],
    max_proposals: int,
    iterations: int,
    db: str,
    quality_signal: bool,
) -> None:
    """Run the Self-Harness optimization loop to evolve an agent harness.

    The harness is evaluated against held-in tasks, failure patterns
    are mined from the trajectory repository, and the LLM proposes
    targeted instruction edits.  Edits that pass regression testing
    (Δ_in ≥ 0, Δ_ho ≥ 0) are promoted to new versioned YAML files.
    """
    import asyncio

    async def _run() -> None:
        from weebot.application.di import Container
        from weebot.application.flows.harness_opt_flow import HarnessOptFlow
        from weebot.application.services.harness_optimization_target import (
            HarnessOptimizationTarget,
        )
        from weebot.application.ports.llm_port import LLMPort
        from weebot.infrastructure.persistence.trajectory_repo import TrajectoryRepository

        console.print("[bold]Self-Harness Evolution[/bold]")
        console.print(f"  Harness: {harness_path}")
        console.print(f"  Held-in tasks: {list(held_in_tasks)}")
        console.print(f"  Held-out tasks: {list(held_out_tasks)}")
        console.print(f"  Max proposals per iteration: {max_proposals}")
        console.print(f"  Iterations: {iterations}")

        # Bootstrap DI container
        container = Container()
        container.configure_defaults(db_path=db)
        llm = container.get(LLMPort)
        trajectory_repo = TrajectoryRepository(db_path=db)
        code_quality_signal = None
        if quality_signal:
            from weebot.application.services.code_quality_signal import CodeQualitySignal

            code_quality_signal = CodeQualitySignal(llm=container._create_llm_for_role("verifier"))

        # Create optimization target
        target = HarnessOptimizationTarget(harness_path=harness_path, output_dir=output_dir)
        await target.load()

        if not held_in_tasks and not held_out_tasks:
            console.print(
                "[yellow]No held-in or held-out tasks provided — "
                "the optimizer can mine existing failure patterns "
                "but cannot validate proposals.[/yellow]"
            )

        for iteration in range(iterations):
            console.print(f"\n[bold]Iteration {iteration + 1}/{iterations}[/bold]")

            flow = HarnessOptFlow(
                llm=llm,
                target=target,
                trajectory_repo=trajectory_repo,
                held_in_tasks=list(held_in_tasks),
                held_out_tasks=list(held_out_tasks),
                max_proposals=max_proposals,
                code_quality_signal=code_quality_signal,
                flow_factory=container._create_target_flow_factory(),
            )

            try:
                async for event in flow.run():
                    # `WaitForUserEvent` carries `question`, not `message`, so
                    # the previous `hasattr(event, "message")` filter dropped
                    # every approval prompt silently — while the flow saved the
                    # gated edit anyway. Both halves are fixed; this is the
                    # half that makes the hold visible.
                    question = getattr(event, "question", "")
                    if question:
                        console.print("\n[yellow]⏸ Approval required:[/yellow]")
                        print_plain(question)
                    elif getattr(event, "message", ""):
                        console.print(f"  {escape(event.message)}")
            except Exception as exc:
                console.print(f"[red]Iteration failed: {escape(str(exc))}[/red]")
                break

            held = flow.held_for_approval()
            if held:
                console.print(
                    f"[yellow]{len(held)} edit(s) held for approval and NOT applied: "
                    + ", ".join(e.target_surface for e in held)
                    + "[/yellow]"
                )

            if flow.is_done():
                console.print(f"[green]✓ Iteration {iteration + 1} complete[/green]")

        await trajectory_repo.close()
        console.print("\n[bold green]Self-Harness evolution complete.[/bold green]")

    asyncio.run(_run())


# ── Baseline: record and check eval performance over time ──────────

DEFAULT_BASELINE_PATH = "weebot/config/harness/baseline.json"
DEFAULT_EVAL_TASKS = "weebot/config/harness/eval_tasks.yaml"


def _git_sha() -> str:
    import subprocess

    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except Exception:
        return "unknown"


async def _run_eval_tasks(tasks, model, db, concurrency, judge=False):
    """Run (task_id, split, prompt) triples through PlanActFlow.

    Returns a list of TaskOutcome. Without *judge* a task counts as passed when
    its flow reaches a terminal state without raising — the eval prompts have no
    expected answers, so this measures completion, not correctness. With *judge*
    a ModelJudge on the verifier tier also scores the answer.
    """
    from weebot.application.di import Container

    container = Container()
    container.configure_defaults(db_path=db, default_model=model)
    flow_factory = container._create_target_flow_factory()
    model_judge = None
    if judge:
        from weebot.application.eval.judges import ModelJudge

        model_judge = ModelJudge(llm=container._create_llm_for_role("verifier"))
    return await _score_tasks(tasks, flow_factory, concurrency, judge=model_judge)


async def _score_tasks(tasks, flow_factory, concurrency, judge=None):
    """Run each task's flow; score completion, and the answer when *judge* is given."""
    import asyncio as _asyncio
    import uuid

    from weebot.application.eval.eval_runner import EvalRunner, EvalTask
    from weebot.application.harness.baseline import TaskOutcome, prompt_fingerprint
    from weebot.application.harness.scorer import TaskScorer
    from weebot.domain.models.session import Session

    semaphore = _asyncio.Semaphore(concurrency)

    async def _one(task_id, split, prompt):
        async with semaphore:
            session = Session(
                id=f"baseline-{task_id}-{uuid.uuid4().hex[:8]}",
                user_id="baseline",
                agent_id="harness-baseline",
            )
            ran = {}

            async def target(p):
                flow = flow_factory(session)
                ran["flow"] = flow
                async for _ in flow.run(p):
                    pass
                return TaskScorer._extract_answer(getattr(flow, "_session", session))

            if judge is not None:
                [result] = (
                    await EvalRunner(judge=judge).run(target, [EvalTask(id=task_id, prompt=prompt)])
                ).results
                error, judged = result.error, result
            else:
                error, judged = "", None
                try:
                    await target(prompt)
                except Exception as exc:
                    error = str(exc)
            if error:
                return TaskOutcome(
                    task_id=task_id,
                    split=split,
                    fingerprint=prompt_fingerprint(prompt),
                    passed=False,
                    score=0.0,
                    error=error[:200],
                )
            completed = getattr(ran.get("flow"), "_session", session)
            status = str(getattr(completed, "status", "")).lower()
            finished = "fail" not in status and "error" not in status
            passed = finished and (judged is None or judged.passed)
            score = (judged.score if judged is not None else 1.0) if finished else 0.0
            return TaskOutcome(
                task_id=task_id,
                split=split,
                fingerprint=prompt_fingerprint(prompt),
                passed=passed,
                score=score,
            )

    return list(await _asyncio.gather(*[_one(*t) for t in tasks]))


@harness.group("baseline")
def harness_baseline() -> None:
    """Record and check eval performance against a committed snapshot."""


@harness_baseline.command("record")
@click.option("--output", "-o", default=DEFAULT_BASELINE_PATH, show_default=True)
@click.option("--tasks", default=DEFAULT_EVAL_TASKS, show_default=True)
@click.option("--model", default=None, help="Override LLM model")
@click.option("--db", default="./weebot_baseline.db", show_default=True)
@click.option("--concurrency", default=2, type=int, show_default=True)
@click.option("--notes", default="", help="Free-text note stored in the artifact")
@click.option("--judge", is_flag=True, help="Also score each answer with a model judge (billed)")
def harness_baseline_record(output, tasks, model, db, concurrency, notes, judge) -> None:
    """Run the eval set and write a baseline snapshot.

    Requires LLM credentials. Commit the resulting artifact — every later
    `harness baseline check` is measured against it.
    """
    from datetime import datetime

    from weebot.application.harness.baseline import Baseline, load_eval_tasks
    from weebot.config.harness.schema import HarnessConfig

    triples = load_eval_tasks(tasks)
    console.print(f"Running {len(triples)} eval task(s)…")

    outcomes = asyncio.run(_run_eval_tasks(triples, model, db, concurrency, judge=judge))

    try:
        harness_version = HarnessConfig.default().version
    except Exception:
        harness_version = "unknown"

    baseline = Baseline(
        recorded_at=datetime.now(UTC).isoformat(timespec="seconds"),
        git_sha=_git_sha(),
        model=model or "default",
        harness_version=harness_version,
        outcomes=tuple(outcomes),
        notes=notes,
    )
    path = baseline.save(output)

    console.print(
        f"\n[bold]Baseline recorded[/bold] → {path}\n"
        f"  pass rate  {baseline.pass_rate:.1%} "
        f"({sum(1 for o in outcomes if o.passed)}/{len(outcomes)})\n"
        f"  held-in    {baseline.held_in_pass_rate:.1%}\n"
        f"  held-out   {baseline.held_out_pass_rate:.1%}"
    )
    console.print("[yellow]Commit this file so future runs can be compared to it.[/yellow]")


@harness_baseline.command("check")
@click.option("--baseline", "baseline_path", default=DEFAULT_BASELINE_PATH, show_default=True)
@click.option("--tasks", default=DEFAULT_EVAL_TASKS, show_default=True)
@click.option("--model", default=None, help="Override LLM model")
@click.option("--db", default="./weebot_baseline.db", show_default=True)
@click.option("--concurrency", default=2, type=int, show_default=True)
@click.option(
    "--tolerance",
    default=0.0,
    type=float,
    show_default=True,
    help="Allowed drop in pass rate (0.1 = 10 points)",
)
@click.option("--judge", is_flag=True, help="Score answers with a model judge; match the baseline")
def harness_baseline_check(baseline_path, tasks, model, db, concurrency, tolerance, judge) -> None:
    """Re-run the eval set and compare against the recorded baseline.

    Exits non-zero on regression, so it can gate CI.
    """
    import sys

    from weebot.application.harness.baseline import Baseline, compare, load_eval_tasks

    base = Baseline.load(baseline_path)
    triples = load_eval_tasks(tasks)
    console.print(
        f"Baseline {base.git_sha} ({base.recorded_at}) — "
        f"re-running {len(triples)} eval task(s)…"
    )

    outcomes = asyncio.run(_run_eval_tasks(triples, model, db, concurrency, judge=judge))
    result = compare(base, outcomes, tolerance=tolerance)

    console.print("\n" + result.summary())
    if result.ok:
        console.print("\n[bold green]OK[/bold green] — no regression against baseline.")
    else:
        console.print("\n[bold red]REGRESSION[/bold red] — fresh run is worse than baseline.")
        sys.exit(1)
