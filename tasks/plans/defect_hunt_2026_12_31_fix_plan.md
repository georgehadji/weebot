---
status: done
date: 2026-12-31
---

# Defect hunt of 2026-12-31: plan to implement the fixes

Progress: wave 0 (PR 211), wave 1 (PRs 212, 213, 214) and the fixes of the later whole-project audit (PR 216) are merged. Wave 2 (PRs 217, 218) is merged. Wave 3 is merged: PRs 219 (G), 220 (I), 221 (J) and 222 (H). Wave 4 is merged: PRs 224 (B), 225 (K), 226 (L) and 227 (M). The PostgreSQL contract tests of section H (D25, D39) still need a run against a real server; that is the one check left.

## Context

The hunt confirmed 38 defects (D1 to D42, with gaps) and left 3 suspected (D19, D33, D34) and 1 unknown (D25). Every confirmed defect already has a working fix with a regression test, on the branch `fix/defect-hunt-2026-12-31`.

Those fixes were kept small on purpose, most of them at about 15 lines or less. Some of them therefore sit beside code that already does the job, or in the wrong layer. This plan says, for each module, what the final design is, which pattern it uses and why, and what still has to change after that branch lands.

Assumed load: one operator on a laptop or small server, a few concurrent sessions, and input from web pages, mail and chat that an attacker can influence.

Not covered: the areas the hunt did not read. These are the Docker, WSL2 and Modal sandboxes, most CQRS handlers, the planning, plan_review, critiquing, premortem, product_gate and meta_analysis states, the harness, the memory services, the other LLM adapters, and the browser and document infrastructure.

## Approach

1. **Land the branch first (wave 0).** It stops the harm now, and its tests (`tests/unit/fixes/test_dh_*.py`) become the contract for everything after it.
2. **Then improve the design behind those tests (waves 1 to 4).** A design step may not change what a `test_dh_*` test asserts, unless this plan says so.
3. **One pull request per section** (A to M). Each can be reverted alone.

A pattern is used only where it removes a cause of the defect. Where the branch's fix is already the right design, the plan says "keep" and adds nothing.

## Design rules this plan applies

The first four are the rules of `audit_2026_10_31_fix_plan.md` that apply here. This hunt adds the last two.

1. **Functional core, imperative shell.** A decision is a pure function over values. A thin shell does the I/O.
2. **Parse, do not validate, at a boundary.** Raw text becomes a typed value once.
3. **Default deny.** What a guard does not understand means "ask", never "allow".
4. **One rule, one home.** Five of the 38 defects are copies of a rule that drifted apart (D23, D26, D27, D31, D39).
5. **The aggregate owns its invariants.** If two fields must change together, one domain method changes both (D21, D24).
6. **Absent is not zero.** A value nobody records is left out, never shown as `0` or made up (D32).

Layer rules stay as they are: `.importlinter`, `tests/unit/test_architecture_fitness.py`. Pure policy goes in `weebot/domain` or `weebot/core`. A new cross-layer dependency goes through a port and DI, not `ignore_imports`. Ceilings in `tasks/quality/ceilings.toml` only go down.

## Index

"Branch" means that the fix on the branch is the final design. "Rework" means that it works, but the design below replaces it.

| ID | Defect | Severity | Section | After wave 0 |
|----|--------|----------|---------|------|
| D1 | Rollback of a very large workspace deletes files with no undo | HIGH | A | Branch |
| D2 | Rewind restores the wrong plan's files | HIGH | A | Branch |
| D3 | One locked file blocks all checkpoints | HIGH | A | Rework (pure restore plan) |
| D4 | Rewind to a turn without changes keeps later changes | MEDIUM | A | Rework (exact time) |
| D5 | `.gitattributes` changes line endings on restore | MEDIUM | A | Branch |
| D6 | A nested git repository stops a rollback halfway | MEDIUM | A | Rework (with D3) |
| D24 | An old approval survives a rewind | MEDIUM | A | Rework (domain method) |
| D7 | Edits turn LF files into CRLF | HIGH | B | Rework (one writer) |
| D8 | Insert after the last line joins the text | MEDIUM | B | Branch |
| D9 | A blank-insensitive match indents twice | MEDIUM | B | Branch |
| D12 | Numbered weekdays run a day late | HIGH | C | Rework (value object) |
| D13 | `cron schedule`, `list`, `remove` never worked | HIGH | C | Rework (one job store) |
| D13b | An invalid schedule leaves a broken row | MEDIUM | C | Branch |
| D36 | A scheduled shell command never runs | HIGH | C | Rework (move the refusal) |
| D16 | Budget approval asks forever | HIGH | D | Rework (typed state) |
| D17 | A failed AUTO step counts as completed | HIGH | D | Rework (decision function) |
| D11 | Chat subscribers never see the end | MEDIUM | D | Branch |
| D21 | User messages are not stored | HIGH | D | Rework (domain method) |
| D20 | No model available, step "completed" | LOW | D | Rework (typed outcome) |
| D41 | Summary of a plan without steps fails | MEDIUM | D | Rework (constructor argument) |
| D18 | `pytest \| tail` counts as a pass | MEDIUM | D | Rework (shared shell parser) |
| D19 | `unverified_writes` always fires (suspected) | LOW | D | Open |
| D10 | A reply can contact a foreign Windows share | HIGH | E | Rework (second check) |
| D28 | The network guard misses `curl` routes | HIGH | E | Rework (option table) |
| D29 | "Always allow" covers other programs | MEDIUM | E | Branch |
| D27 | Timed-out commands keep running | HIGH | F | Rework (shared helper) |
| D35 | Direct Claude models fail after a tool call | HIGH | G | Rework (move the translator) |
| D22 | One session fills the search results | MEDIUM | H | Rework (filter in the query) |
| D23 | Scores outside 0 to 1 | MEDIUM | H | Branch |
| D26 | Commitments survive a session delete | LOW | H | Rework (one table list) |
| D39 | PostgreSQL knowledge graph crashes | MEDIUM | H | Rework (contract tests) |
| D25 | NUL characters in PostgreSQL (unknown) | MEDIUM | H | Open |
| D32 | The dashboard shows invented numbers | HIGH | I | Rework (existing query) |
| D37 | The self-knowledge endpoint fails | MEDIUM | I | Branch |
| D33 | Tools tab empty for finished sessions (suspected) | MEDIUM | J | Open |
| D34 | The live view stops reconnecting (suspected) | MEDIUM | J | Open |
| D30 | `flow export` crashes | MEDIUM | K | Branch |
| D31 | Diffs lose text in square brackets | MEDIUM | K | Rework (one helper) |
| D38 | `behavior doctor` crashes | LOW | K | Branch |
| D14 | Non-UTF-8 mail loses letters | MEDIUM | L | Small change |
| D15 | Mail errors are hidden | LOW | L | Branch |
| D42 | Tests write into the real `~/.weebot` | MEDIUM | M | Small addition |

D40 was cleared and needs no work.

## Wave 0: land the branch

- Merge `fix/defect-hunt-2026-12-31` after review. Eleven fixes need a closer look, because they are larger or change behavior: D3, D12, D13, D16, D21, D22, D27, D28, D29, D32, D35.
- **Done when:** CI is green, and the only failing local tests are the three that also fail on `main` (`test_browser_use_got_the_inert_one` and two in `test_retry_amplification.py`) and the flaky breaker test (section M).

## Wave 1: security and data loss

### E. Guards and gateways (D10, D28, D29)

**Layer:** `weebot/core` (pure policy) and `weebot/interfaces/gateways` (shell).
**Paradigm:** parse at the boundary, table-driven rules, default deny.

- **D28, `core/egress_guard.py`. Pattern: specification table.** The branch finds curl's routing options with one regular expression. That is hard to extend, and it knows only curl.
  - Replace `_CURL_ROUTE` and `_curl_routes` with a role for each option in the table that `_HOST_VERBS` already holds: `SWITCH`, `VALUE`, `ROUTE` (the value is a host), `ROUTE_MAP` (`--resolve`, `--connect-to`) and `OPAQUE` (the target cannot be read).
  - One interpreter walks the words for every verb and returns `hosts` and `opaque`.
  - `OPAQUE` covers options that load settings or addresses from elsewhere, such as `curl -K` and `wget -e`. An opaque call always asks, even when every host it names is allowed. Today such a call is judged only by the hosts it names.
  - An option that is not in the table is treated as a switch, and the next word is still checked as a host. So an unknown option can only add a question.
- **D10, `interfaces/gateways/base.py`. Pattern: guard before effect.** The branch corrects the pattern that finds paths. Add a second check where the path is used: refuse a share before anything calls `resolve()`, because `resolve()` is what makes contact. `ShellWord.is_unc` in `core/shell_segments.py` already defines a share, but it does not know `/\host`. Move that rule into one function, `is_network_share(text)`, and call it from both places.
- **D29, `core/approval_scopes.py`: keep.** Saved approvals that used a path or an uppercase flag are asked for once more. No migration.
- **Tests:** a table of command, hosts and opaque; a property test that adding any option to a command never removes a host from the result; share forms `//h`, `\\h`, `/\h`, `\/h`.
- **Risk:** more questions for unusual commands. That is the intended direction.

### A. Checkpoints and rewind (D1 to D6, D24)

**Layer:** port `workspace_checkpoint_port`, adapter `infrastructure/checkpoints/shadow_git.py`, use case `rewind_session.py` (ADR-019).
**Paradigm:** Memento behind a port. `CheckpointRef` is the memento and git is the store. Add a functional core for the part that deletes.

- **D3, D6: a pure `plan_restore`.** Restore decides and deletes in the same loop today, so each new special case (locked file, nested repository, link) adds a branch next to `unlink`. Split it:
  - `plan_restore(changes, unknown, kinds) -> RestorePlan(delete, write, untouched)`: pure, a frozen dataclass, tested as a table with no git and no disk.
  - `restore()` takes the undo snapshot, builds the plan, and carries it out.
  - `RestoreReport` gets a field `untouched`, so the user sees which files were not covered.
- **D4: exact time.** Git keeps whole seconds, so the branch rounds in `rewind_session.py`. Write the time with milliseconds into the metadata that the commit subject already carries, and read `created_at` from there. Old checkpoints fall back to the commit date. The rounding in the use case then goes away.
- **D24: `Session.rewound_to(events)`.** The use case edits `context.extra` by hand. Move "drop the gate, drop the pending approval, set the status" into one method of the session aggregate.
- **D1, D2, D5: keep.**
- **Tests:** the `plan_restore` table; a rewind within one second; a real symbolic link on a runner that may create one (that test is skipped on this machine).
- **Docs:** add `skipped`, the forced undo and the time field to ADR-019.

### F. Process control (D27)

**Layer:** `weebot/core/process_lifecycle.py`, used by `infrastructure/sandbox` and `tools`.
**Paradigm:** one rule, one home.

- The branch added `_kill_tree` to `native_windows.py`, but `core/process_lifecycle.kill_process_tree` already exists for this. That module's own docstring warns about exactly this kind of copy.
- Make the core function the only one:
  - It kills the tree and works for both `subprocess.Popen` and asyncio processes, because it needs only `pid` and `kill()`.
  - It gets a time limit. Today its `taskkill` call has none and would block an event loop.
  - Add `async def kill_tree_and_wait(proc, timeout=5)` for the asyncio callers.
- **Then the callers that still stop only the direct process.** For each one, first write a test with a child that starts its own child. Change only those that fail it: `sandbox/native_kernel.py:243`, `tools/youtube_download_tool.py:199`, `tools/remotion_video.py:230`, `tools/tool_installer.py:103`, `tools/moli_fetch.py:144`, `tools/agent_reach.py:306`, `tools/camofox_browser.py:122`, `scheduling/default_jobs.py:177`, `lsp/client.py:113`, `workspace_snapshot_adapter.py:217`.
- **Risk:** on POSIX, `killpg` needs the child in its own process group. Check `start_new_session` at each caller before switching it.

## Wave 2: runs and schedules

### D. Flows and executor (D11, D16, D17, D18, D19, D20, D21, D41)

**Layer:** `domain/models` for facts, `application/flows` for decisions.
**Paradigm:** the existing State pattern stays. Decisions inside a state become pure functions, and facts that must survive a pause live in the session.

- **D21: `Session.begin_turn(text, message_id=None)`.** "The current prompt" and "the user's message event" are one fact stored twice. The branch adds the event at four places. A single domain method sets `last_prompt` and appends the message, and the callers use it: `dispatch_session_input._with_prompt`, `interfaces/cli/agent_runner.py` (two places) and `web/routers/sessions.py`. Add a fitness test: nothing in `interfaces` or `application/use_cases` writes `last_prompt` directly.
- **D16: typed budget state.** The branch keeps `_budget_grants` and `_budget_refused` as loose keys, and copies the grants to the flow.
  - Follow `domain/models/pending_gate.py`: one key, `budget`, and pure functions `budget_state(extra)`, `with_grant(extra)` and `with_refusal(extra)`.
  - `decide_budget(spent, hard, state, can_ask) -> ALLOW | ASK | STOP` is pure. `enforce_budget` only carries out the answer.
  - Delete `flow._budget_grants`, so that the session is the only source.
  - Keep reading the two old keys for sessions saved in between.
- **D17: `route_step(failed, paused, auto, human_floor) -> StepRoute`.** The defect was the order of two `if` statements. A pure function with the full table of 16 cases makes the order visible and testable. `executing.py` then matches on the result.
- **D20: put the error on `TurnOutcome`** (`agents/executor/_turn.py`). The branch searches the turn's events for the last error. Let the code that stops the turn set a new field, `TurnOutcome.error`, and let `_base.py` read it.
- **D41: pass the conversation in.** `SummarizeHandler` fills a private attribute of the executor. `ToolExecutor` already accepts a `conversation_buffer`, so `ExecutorAgent` should accept the starting conversation as well. Keep the `is None` check from the branch.
- **D18: use the shared shell parser.** `hides_exit_code` splits the command with its own regular expression. Let `core/shell_segments.py` return each segment with the operator that follows it, and make both `split_segments` and `hides_exit_code` use that.
- **D11: keep.**
- **D19: delete the gate.** Gate 5 in `verifying.py` waits for an event with `step_id="gate_verify"`, which nothing creates, so it reports a failure for every edit. The evidence gate (`_gate_evidence`, H20b) already answers the same question from recorded commands. First write the failing test, then delete gate 5. The evidence gate counts only source files, so an edit to other files no longer fails a gate.
- **Tests:** the two decision tables; pause, answer "yes", resume in a new process, continue; pause, answer "no", stop.

### C. Scheduling (D12, D13, D13b, D36)

**Layer:** `domain/models/cron_job.py` for the value, `weebot/scheduling` for the store and the engine, `cli` as a thin adapter.
**Paradigm:** value object, repository, and "make the wrong state impossible to create".

- **D12: a frozen `CronExpression` value object** in the domain.
  - `CronExpression.parse(text)` accepts 5 or 6 fields and raises `ValueError`. Weekdays are stored as names, so the two ways of counting days cannot be confused again.
  - Move `_parse_cron_expression` and `_cron_weekdays` there. The scheduler asks for `.trigger_fields()`.
  - `nl_cron` returns names. It builds its day list from a `set`, so "Monday, Wednesday and Friday" currently gives `5,3,1`, in an order that can change, and a description made of numbers. Keep the spoken order and use day names.
- **D13: one owner for `cron_jobs.json`.** The CLI writes this file (`cli/commands/cron_agent.py:32`) and the scheduler reads it (`scheduler.py:726`), each with its own path and format code. Move path, load, save and the backup of a damaged file into `weebot/scheduling/cron_agent_store.py`. Both `cron schedule` and `cron-agent create` then call one `add_job(record: CronJobRecord)`, instead of one command calling the other.
- **D36: refuse in the owner.** The tool refuses a shell command, but `SchedulingManager.create_job` still accepts one and fails only when the job runs. Move the refusal into `create_job`, and let the tool pass the message on. Existing rows stay readable and are listed as "cannot run". Existing tests that create such jobs must switch to a callable, for example `test_scheduler.py:125` and `test_poll_scheduler_breaker_lifecycle.py:85`.
- **D13b: keep.**
- **Open point:** jobs from other sources that were stored with a numbered weekday before the fix still run a day late. See decision 3.

## Wave 3: providers, stores and web

### G. Anthropic adapter (D35)

**Layer:** `infrastructure/adapters/llm`.
**Paradigm:** Adapter with a pure translator.

- `_multimodal.convert_messages(messages, target)` is already the place where neutral messages become a provider's format. Move `_convert_tool_turns` and `_tool_input` there, for `target="anthropic"`, so that the adapter keeps only transport.
- Merge neighboring `tool` messages into one user message, so that the results of parallel calls stay together. Check this and the error flag for failed tools against the current Anthropic documentation before writing it.
- **Tests:** every tool call has exactly one result, in order; parallel calls; a failed call; an image in a result.
- **Needs approval:** one short live run with a direct Claude model. It is billed.

### H. Persistence (D22, D23, D25, D26, D39)

**Layer:** ports in `application/ports`, adapters in `infrastructure/persistence`.
**Paradigm:** Repository. The filter belongs in the query, and all backends pass one contract test.

- **D22: `search_sessions(query, limit, user_id=None)`** on the port and in the three backends. SQLite joins `event_fts` with `sessions`, which are in the same database. The router then loses its second, larger search, and a page is never short because of other users. Keep the ownership check on the result as a second barrier. Write down first what the check does today for sessions without a user, and keep that behavior.
- **D26: one list of session tables.** `SESSION_OWNED = (("session_constraints", "session_id"), ("correction_records", "session_id"), ("commitments", "source_session_id"))`, used by both backends. A schema test looks for every column whose name ends in `session_id` and fails when its table is neither in the list nor in a list of named exceptions.
- **D39: contract tests for the ports.** One test class per port, run against each backend. The PostgreSQL run is marked `external` and needs a test database.
- **D25: settle it first.** As far as I know, PostgreSQL's `jsonb` does not accept the NUL character. Reproduce it with a real server. If it is confirmed, remove NUL characters from the values, not from the encoded text, in the one JSON encoder in `postgresql/connection.py`.
- **D23: keep.**

### I. Web API (D32, D37)

**Layer:** `interfaces/web`, through the CQRS mediator.
**Paradigm:** query side of CQRS. The router holds no logic.

- **D32:** the branch calls the event store from the router. `GetCostSummaryQuery` already exists and `ops_router.py:96` uses it. Use it here as well.
- The daily chart does not have to stay empty. The `events` table has an indexed `timestamp`, so `get_cost_window` can also return `by_day`. A comment on the branch says that nothing records a daily split. That is wrong, and the comment goes away with this change.
- Request rate and response time are recorded nowhere. Remove both fields from the response and both tiles from the page (rule 6).
- **D37: keep.**
- **Tests:** a week with calls on two days gives two bars; no calls gives an empty state; a browser check of the page.

### J. Web UI (D33, D34)

**Layer:** `weebot-ui/src`.
**Paradigm:** event-sourced view (history, then live events, through one reducer), and a connection that is a state machine without a dead end.

- **D34, `EventStreamProvider.tsx`:** the presence socket in the same file already retries for ever with a capped delay (lines 302 to 309). Give the session socket the same rule: when the SSE stream ends, schedule the next WebSocket attempt. `closed` then means only "nobody is listening".
- **D33, `ToolsTab.tsx`:** the tab shows only live events. Load `api.sessions.events(sessionId)` once, reduce it with the existing `upsertCall`, and reload after a reconnect. `PlanTab.tsx` already loads once and then follows the live events.
- **Tests:** both start with a failing Vitest test, because both are only suspected. Then check in a browser: open a finished session, and stop the server for two minutes with the page open.

## Wave 4: small items and prevention

### B. File editor (D7, D8, D9)

**Layer:** `weebot/tools/file_editor.py`.
**Paradigm:** one writer. The existing Strategy chain for matching stays (ADR-025).

- Three methods write files (`_create`, `_write_large`, `_save_edit`), and each has its own code. Give them one `_write_atomic(path, text)`, which picks the line ending, writes the temporary file and moves it.
- **New files:** they still get CRLF on Windows, so a new shell script does not run in Linux. See decision 1.
- **D8, D9: keep.**

### K. CLI (D30, D31, D38)

- **D31:** use one helper, `print_plain(text)`, for any text that is not ours: diffs, model answers, file contents. `cli/commands/ponytail.py:154`, `:198` and `:209` still print such text as markup. Check the other `console.print` calls with outside text as well.
- **D30, D38: keep.** A compressed export makes a billed call and was not run.

### L. Mail gateway (D14, D15)

- **D14:** use `errors="replace"` instead of `"ignore"`, so that a damaged letter is visible and not silently lost.
- **D15: keep.**

### M. Tests and prevention (D42)

- Add a test that fails when a run changes the `.weebot` folder in the real home: compare a listing at the start and the end of the session.
- `test_a_probe_that_never_reports_does_not_wedge_the_breaker` is flaky: it failed in both full runs of the branch and in 35 of 200 runs by itself. It depends on two real pauses of 60 ms, and the branch does not change this code. Give the breaker a clock argument instead.
- Update the map cards for `WorkspaceCheckpoint`, `EgressGuard`, `Session`, `SessionSearch`, `LLMAdapters`, `EditPipeline` and `WebAPI`, and add one entry to `tasks/lessons.md`: before writing a helper, search `weebot/core` for it.

## Order and dependencies

| Step | Sections | Needs | Can run beside |
|---|---|---|---|
| 0 | Branch | review | nothing |
| 1 | E, A, F | 0 | each other |
| 2 | D, C | A (both change `domain/models/session.py`) and E (both change `core/shell_segments.py`) for D; only 0 for C | each other |
| 3 | G, H, I, J | 0 | each other |
| 4 | B, K, L, M | 0 | each other |

## Check for every pull request

1. Write the failing test first. For a rework, the existing `test_dh_*` tests must stay green.
2. `pytest tests/ -n auto`
3. `python scripts/prepush_gates.py --skip test --skip lint-map-drift` (`lint-map-drift` already fails on `main`)
4. For the UI: `npm test` in `weebot-ui` and a look in a real browser.
5. Lower the ceiling in `tasks/quality/ceilings.toml` when a count drops.

## Decisions for the user

1. **Line endings of new files.** Recommended: LF everywhere, and CRLF only for `.bat` and `.cmd`.
2. **Dashboard tiles without data.** Recommended: remove request rate and response time. The alternative is to start recording them.
3. **Old jobs with numbered weekdays.** Recommended: list them once in `cron list` with a warning, and change nothing automatically, because the user may have adjusted them by hand.
4. **Test data in the real `~/.weebot`.** Old test runs left "Test Job" rows in `jobs.db` and a wrong score in `trust.json`. Recommended: back up both files, delete only the rows with that exact name, and reset the score. This needs a separate yes.
5. **Live checks.** One billed run with a direct Claude model (G), and a PostgreSQL test server (H).
