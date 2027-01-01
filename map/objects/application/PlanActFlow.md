---
type: object
name: PlanActFlow
code: PlanActFlow
cluster: application
universe: live
status: stale
verified: 2026-11-02
commit: e7c91b6a
---

# PlanActFlow

The runner for one agent turn. It owns the current `FlowState`, the `Session` and the `Plan`, and loops "execute state, check stop conditions" until the session completes, fails, waits for a human, or hits the iteration cap. `run(prompt)` is an async generator that yields `AgentEvent`s.

## Why this shape
The state machine was pulled out into state classes (see FlowState) and the start-state choice into FlowRouter, so what remains here is wiring plus the loop. The file is 654 lines (was 996); `ARCHITECTURE.md:70` lists D4 (its size) as closed on 2026-10-30, after the once-per-run prologue moved to `_run_prologue.py`. The budget and termination logic left for `collaborators/session_budget.py` (plan 5). Construction takes a `PlanActFlowConfig`; the constructor is a dozen lines (`weebot/application/flows/plan_act_flow.py:59-76`) because the three jobs it used to do inline now live in `weebot/application/flows/_plan_act_wiring.py` -- the legacy keyword names at `_plan_act_wiring.py:44`, `config_from_legacy` at `_plan_act_wiring.py:91`, the port wiring at `_plan_act_wiring.py:120` and the agent composition at `_plan_act_wiring.py:215`. The legacy keywords are still accepted and are provably the config's fields (`tests/unit/application/flows/test_the_flow_is_built_from_its_config.py`).

## Shape
`run()` at `plan_act_flow.py:334` binds the session id to every log record, seeds the session cost meter (`plan_act_flow.py:339-341`), then delegates to `_run_states` (`plan_act_flow.py:345`), which starts with `begin_run` (`plan_act_flow.py:346`). `begin_run` is the once-per-run prologue in `weebot/application/flows/_run_prologue.py:26`, in order:
1. Open the `plan_act_iteration` tracing span when OTEL tracing is enabled (`_run_prologue.py:33-49`). Remember the first non-empty prompt as `original_task` (`_run_prologue.py:51-61`).
2. Extract session-scoped constraints if an extractor is wired (`_run_prologue.py:66-67`); hydrate behavioral rules (`_run_prologue.py:70-78`).
3. `ContinuationDetector.resolve_prompt` turns vague follow-ups ("yes") into a full prompt (`_run_prologue.py:80-82`).
4. Assemble tools for this query via `ToolAssembler` (`_run_prologue.py:85-96`).
5. `FlowRouter.resolve_initial_state` picks the start state (`_run_prologue.py:99-103`). For `ExecutingState` the session is saved first (the step handler reloads the plan from the repo) and the last plan becomes `_plan` (`_run_prologue.py:104-111`). For `PlanningState` a rejected plan is recorded in the misalignment journal (`_run_prologue.py:112-124`), and with `PRODUCT_MODE_ENABLED` `ProductGateState` runs first (`_run_prologue.py:126-133`).
6. `pre_execute` hooks (`_run_prologue.py:138-142`).

Then the loop in `plan_act_flow.py`, `while iteration_count <= max_iterations` (`plan_act_flow.py:377`):
7. Per iteration: a `flow cancel` request fails the session and ends the loop (`plan_act_flow.py:379-383`); composable termination conditions can jump to `CompletedState` (`enforce_termination`, `plan_act_flow.py:397-398`); with a cost meter, `enforce_budget` can end the run as `BUDGET_EXCEEDED` or pause it for approval (`plan_act_flow.py:401-407`; both in `collaborators/session_budget.py`); the harness block is re-resolved for the configured model and pushed to the summary executor (`plan_act_flow.py:411-427`); the state runs with the turn prompt, which is emptied once any state yields a non-error event (`plan_act_flow.py:433-445`).
8. `PlanStuckError` yields `ErrorEvent(error_code="PLAN_STUCK")` and ends (`plan_act_flow.py:446-469`). The counter `_similar_plan_count` is bumped in `_snapshot_plan` against `_MAX_SIMILAR_PLANS = 3` (`plan_act_flow.py:541-575`).
9. Stops when session status is COMPLETED, WAITING or FAILED (`plan_act_flow.py:472-476`), or flow status is IDLE (`plan_act_flow.py:479-480`). Then `post_execute` hooks (`plan_act_flow.py:484-496`) and decomposition signals (`plan_act_flow.py:499`). If the cap was exceeded, yields `ErrorEvent("Max iterations ...")` (`plan_act_flow.py:501-502`).

Executors: the flow builds `_summary_executor` from its settings (`_plan_act_wiring.py:272`); steps run on `ExecuteStepHandler`'s executor, which receives the flow's settings through `step_execution_context()` (ADR-015) (`plan_act_flow.py:605-614`). `record_step_usage` adds each step's token usage and skill gaps, and `token_usage` sums them with the summary executor's own (`plan_act_flow.py:596-620`).

Other members: `set_state` (`plan_act_flow.py:291-332`) records per-state duration metrics, updates `status` from the state's class attribute, and opens a tracing span; `_pause_for_user` (`plan_act_flow.py:227-235`) delegates to `collaborators/user_pause.py`; plan undo/redo (`plan_act_flow.py:578-595`).

## Connected to
- **Uses:** `FlowRouter`, `FlowState` subclasses, `PlannerAgent` (`_plan_act_wiring.py:236`), `ExecutorAgent` (`self._summary_executor`), `Mediator` and `StateRepositoryPort` (assigned by `wire_ports`, `_plan_act_wiring.py:132-133`), `ToolAssembler`, `ContinuationDetector`.
- **Constructed at:** `weebot/application/di/__init__.py:433, 724`, `weebot/application/di/_agent_tools.py:[stale 83]`, `weebot/application/di/_skillopt.py:253, 331`, `weebot/application/flows/flow_builder.py:172` (the builder behind the container's `create_flow`; it moved out of `interfaces/factories.py`), `weebot/interfaces/factories.py:319`, `weebot/application/flows/harness_opt_flow.py:295`.
- **Looks like but is not:** the other flows beside it in `application/flows/` (`chat_flow.py`, `skill_opt_flow.py`, `harness_opt_flow.py`, `harness_generation_flow.py`, `hyper_agent_flow.py`), separate classes not covered by this card. `ChatFlow` reuses `IdleState`/`ChatMessageState`.

## If you change this
**Hits:** every state (they call `context.set_state` and read `context._session`, `_plan`, `_summary_executor` and other private attributes, for example `states/summarizing.py:51`, `states/completed.py:383`); the eight construction sites above; `PlanActFlowConfig` in `weebot/application/models/plan_act_flow_config.py`; `StepExecutionContext` and `ExecuteStepHandler`; `collaborators/session_budget.py` (reads `_cost_meter`, `_session` (the `budget` marker), `_termination_conditions`, `_flow_started_at`); hooks `pre_execute`/`post_execute`; the Prometheus metric `flow_step_duration_seconds`; test `tests/unit/test_plan_act_flow_session_constraints.py` and the state tests listed on the FlowState card.
**Does not hit:** FlowRouter's priority table (it takes a `Session`, not the flow); the CQRS handlers' registration; LLM adapters.

## Surfaces
CLI (`flow run/resume/cancel`), web and MCP reach it through the factories listed above. Which entry point calls which factory was not traced for this card.

## See
`weebot/application/flows/plan_act_flow.py`
