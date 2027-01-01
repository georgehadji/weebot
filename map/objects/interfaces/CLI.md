---
type: object
name: CLI
code: cli (click group), AgentRunner, interfaces.factories
cluster: interfaces
universe: live
status: stale
verified: 2026-11-01
commit: db304f26
---

# CLI

The `python -m cli.main` click application: one root group `cli` (`cli/main.py:133-138`) plus command groups imported from `cli/commands/` and `weebot/interfaces/cli/`. Agent runs go through `AgentRunner` (`weebot/interfaces/cli/agent_runner.py:49`), which builds tools and flows with `create_flow` / `build_tools` in `weebot/interfaces/factories.py`.

## Why this shape
Each command group lives in its own module and is attached with `cli.add_command` at the bottom of `cli/main.py` (`cli/main.py:710-749`), so `cli/main.py` keeps only ops commands (init, doctor, health, costs, hooks, upgrades). Every entry point is meant to share one DI container per process: `shared_container()` (`weebot/interfaces/factories.py:56-72`), built lazily under a lock; `reset_shared_container()` forgets it for tests and does not close what the old one opened (`weebot/interfaces/factories.py:75-83`). The same factories module serves the web routers and the chat gateways, so the CLI and the server build flows the same way.

## Shape
Root commands in `cli/main.py`:

| Command | Line | What it does |
|---|---|---|
| `create`, `status`, `run`, `resume`, `checkpoint` | `cli/main.py:170-229` | print "deprecated, use flow"; nothing else |
| `list-projects` | `cli/main.py:178-196` | `state_repo.list_sessions()` from `_get_state_repo`; prints `session.id` (`cli/main.py:191`; it read `session_id` and raised until 2026-10-24, `tests/unit/fixes/test_minor_fix_retry_and_list_projects.py`) |
| `delete` | `cli/main.py:232-241` | prints that projects no longer exist and nothing was removed, exits 1 |
| `export` | `cli/main.py:244-258` | dumps one session to JSON |
| `costs` | `cli/main.py:267-292` | `GetCostSummaryHandler` over a fresh `EventStore()` (`cli/main.py:261-264`) |
| `init`, `doctor`, `health` | `cli/main.py:307-514` | `init_project` / `run_doctor` from `weebot/interfaces/cli/support.py:52, 212`; `health` adds a model ping (`cli/main.py:458-462`) |
| `hooks init/install`, `check-updates`, `upgrade`, `implement` | `cli/main.py:517-627` | support helpers; `implement` only writes a plan JSON |
| `research init-experiment/validate-data/obsidian-sync` | `cli/main.py:296-700` | imports `research_modules`, `integrations.obsidian` |

Groups registered at `cli/main.py:710-749`:

| Group | Module | Wires |
|---|---|---|
| `flow` (run, resume, recover, list, cancel, retry, undo, skillopt, export, search, decisions) | `cli/commands/flow.py:[stale 111-567]` | `AgentRunner` with its LLM from `_cli_llm` (`cli/commands/flow.py:90-99`), state repo and `Mediator` from the shared container (`cli/commands/flow.py:80-110`); `_cli_llm` resolves the port through `Container.create_llm_for_model` (`application/di/_factories.py:150-166`), so it is wrapped in `BoundedLLMAdapter` (`infrastructure/LLMAdapters.md`); `skillopt` builds its own `Container()` (`cli/commands/flow.py:432`) |
| `hyper` | `cli/commands/hyper.py:27` | shared container (`cli/commands/hyper.py:44-46`), `event_bus=container.get(EventBusPort)` (`cli/commands/hyper.py:60`) |
| `skill`, `agents`, `improve`, `profile`, `cron`, `companion`, `guard`, `analytics`, `soul`, `dream`, `mcp`, `gateway`, `cron-agent`, `auth`, `ponytail*` | `cli/commands/*.py` | see each module; `mcp` manages the MCP client config, not the MCP server |
| `benchmark`, `harness` | `cli/commands/harness.py:22, 191` | each builds its own `Container()` (`cli/commands/harness.py:102, 143, 311, 410`), not the shared one |
| `behavior` | `weebot/interfaces/cli/behavior_commands.py:17` | file-change ledger: watch, status, stop, report, trust, log, override, reflect, summary, reset, doctor |

`flow run` (`cli/commands/flow.py:[stale 117-178]`): streams `runner.run_prompt`, and on each `WaitForUserEvent` reads an answer with `asyncio.to_thread(input)`; on EOF it leaves the session WAITING and prints the resume command (`cli/commands/flow.py:174-182`); `runner.close()` tears the tools down, browser included (`cli/commands/flow.py:192-193`). `_run_async` (`cli/commands/flow.py:29-77`) installs `ConsoleApproval` when stdin is a TTY (`cli/commands/flow.py:46-57`), then drains background tasks (owner `weebot/core/background_tasks.py`, imported through the re-export at `cli/commands/flow.py:61, 71`), closes the MCP toolkit and the DB pools on exit (`cli/commands/flow.py:60-75`).

`AgentRunner` (`weebot/interfaces/cli/agent_runner.py`):
- `run_prompt` (`weebot/interfaces/cli/agent_runner.py:[stale 119-262]`): loads or creates the session, starts behavior tracking, builds tools once (`agent_runner.py:92-97`), then `route_and_create_flow` when a router is set, else `create_flow("plan_act")` (`agent_runner.py:[stale 191-232]`); re-saves the flow's session at the end (`agent_runner.py:251-259`).
- `resume_session` (`agent_runner.py:[stale 264-326]`) requires WAITING (`agent_runner.py:286`), sanitizes the answer (`agent_runner.py:292-294`), runs the flow inline.
- `cancel_session` (`agent_runner.py:370-376`) delegates to a `TaskRunner` built in the constructor (`agent_runner.py:77`). `close` (`agent_runner.py:86-90`) runs `ToolCollection.teardown()` and drops the collection.

`create_flow` (`weebot/interfaces/factories.py:[stale 216-248]`) only passes `_cached` to `build_flow` (`weebot/application/flows/flow_builder.py:[stale 82-220]`), which resolves the optional collaborators and builds `PlanActFlow` (`flow_builder.py:172-213`) or `ChatFlow` (`flow_builder.py:214-225`); the DI `create_flow` binding uses the same builder with the container as resolver (`weebot/application/di/__init__.py:262-281`). `build_tools` (`factories.py:326-402`): registry from the container (`weebot/interfaces/factories.py:337`), sub-agent flow factory (`weebot/interfaces/factories.py:346`), MCP tools (configured servers via `_configured_mcp_tools`, `weebot/interfaces/factories.py:105-137`, reached through `_mcp_tools_within`, `weebot/interfaces/factories.py:367`), Apify presets when `APIFY_API_KEY` is set (`weebot/interfaces/factories.py:377-392`), then `guard_tools` resolved from DI; no guard means `RuntimeError` (`weebot/interfaces/factories.py:396-398`).

Consequences (read from source, not run):
- `pyproject.toml:26` declares `weebot = "cli.main:_wrap_main"`, the wrapper `cli/main.py:147` defines and also runs under `__main__` (`cli/main.py:757-758`).
- `flow run` and `flow resume` build `AgentRunner` with the container's bus (`cli/commands/flow.py:149, 223`), so the flow publishes events and domain events; the runner publishes only events the flow yielded without emitting (`_was_emitted`, `weebot/interfaces/cli/agent_runner.py:44-46, 243-244`).
- `flow cancel` first tries its own process: `TaskRunner.cancel_session` looks in the in-memory `_tasks` (`weebot/application/services/task_runner.py:502-512`), empty in a fresh CLI. Otherwise, for a RUNNING, WAITING or PENDING session, it files a cross-process cancel request and marks a non-RUNNING session FAILED (F77, `cli/commands/flow.py:323-346`).
- `flow retry` builds a PlanActFlow factory the way the web router does, passes it to `rerun_failed_session` and waits for the run with `TaskRunner.wait_for` (`cli/commands/flow.py:354-396`, `task_runner.py:515-546, 543-548`). Before L5 (2026-10-30) the rerun looked for a cached factory that `_cleanup` had already dropped, so it always failed.
- `flow undo` rebuilds a flow whose `PlanHistory` starts empty (`weebot/application/flows/_plan_act_wiring.py:176`), so `undo()` returns None and the command always prints "Nothing to undo" (`weebot/application/services/plan_history.py:55-56`). It also omits `state_repo` (`agent_runner.py:346-356`).
- `_cached` swallows every exception with no log (`factories.py:45-53`); so does `_get_flow_factory` (`weebot/interfaces/factories.py:322-323`). A missing collaborator turns into `None` silently. The sub-agent factory builds `PlanActFlow` with `tools=None` and no mediator, and returns `None` when the shared state repo or bus is missing (`weebot/interfaces/factories.py:289-323`).
- `cron-agent` jobs live in `weebot/scheduling/cron_agent_store.py`, the only reader and writer of the file: `load_jobs` moves an unreadable jobs file aside as `cron_jobs.json.corrupt-<time>`, logs and prints it, then returns `{}`, so the next save does not overwrite the old jobs (F77, `weebot/scheduling/cron_agent_store.py:37-51`).
- The module docstring (`cli/main.py:2-16`) still lists the removed project commands; `_handle_cli_exceptions` is a no-op (`cli/main.py:141-144`).

## Connected to
- **Uses** the DI container (`application/DIContainer.md`), `PlanActFlow` (`application/PlanActFlow.md`), `RoleBasedToolRegistry` via `build_tools`, `SQLiteStateRepository` and the event store (`infrastructure/`).
- **Shares** `create_flow` / `build_tools` with the web routers (`weebot/interfaces/web/routers/sessions.py:360-362, 457-470`, `routers/webhook.py:135`, through `run_scope`) and every chat gateway (see `ChatGateways.md`). The container registers `create_flow` as a service (`weebot/application/di/__init__.py:262-281`) for `TaskRunner`, the scheduler (`weebot/scheduling/scheduler.py:745`) and `cron-agent run` (`cli/commands/cron_agent.py:276`).
- **Looks like but is not:** `run.py` (legacy REPL, also on `shared_container`, `run.py:146-153`); the MCP server (`MCPServer.md`); `cli mcp`, which edits the MCP client's server list.

## If you change this
**Hits:** every CLI command, the web and gateway flow construction (shared factories), tests `tests/unit/cli/test_flow_one_container.py`, `tests/unit/cli/test_flow_run_without_stdin.py`, `tests/unit/cli/test_ponytail_commands.py`, `tests/unit/fixes/test_w53_interface_roots.py`, `tests/unit/fixes/test_w53_container_construction.py`, `tests/unit/fixes/test_w53_completion_jobs.py`, `tests/unit/fixes/test_w53_tool_registry_collaborators.py`, `tests/unit/fixes/test_create_flow_persistence.py`, `tests/unit/fixes/test_mcp_toolkit_closed_on_exit.py`, `tests/unit/fixes/test_f06_financial_tools_ask.py`, `tests/unit/fixes/test_outbound_tools_ask.py`, `tests/unit/fixes/test_cron_agent_jobs_wired.py`, `tests/unit/fixes/test_w42_one_cost_query.py`, `tests/unit/interfaces/test_build_tools_configured_mcp.py`, `tests/unit/application/test_flow_construction_wiring.py`, `tests/unit/application/services/test_background_work_is_owned.py`, `tests/unit/test_bash_guard_cli.py`, `tests/unit/test_fts_search.py`, `tests/unit/test_profile_manager.py`, `tests/unit/tools/test_skill_cli.py`, `tests/unit/test_low_priority.py`, `tests/unit/fixes/test_cli_delete_does_not_lie.py`, `tests/unit/fixes/test_cli_flow_commands_explain.py`, `tests/unit/fixes/test_cron_jobs_file_is_not_lost.py`, `tests/unit/fixes/test_cross_process_cancel.py`, `tests/e2e/test_flow_e2e.py`.
**Does not hit:** the flow state machine itself; the web lifespan container (`WebAPI.md`), which is a different container.

## Surfaces
Humans at a terminal (`python -m cli.main ...`); scripts and CI (`flow run` with closed stdin).

## See
`cli/main.py`, `cli/commands/flow.py`, `weebot/interfaces/factories.py`
