# Changelog

All notable changes to Weebot are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

- A role model picked in the web UI is skipped while its endpoint is off (an `ollama/` model with
  `OLLAMA_ENABLED=false`, a `free/` model with no free roles). It used to be sent to OpenRouter first
  and fail on every call.
- Placeholder text such as `REDACTED` in a direct provider key counts as no key. DeepSeek and Kimi calls
  used to try the vendor's own API with it, and fail there, before OpenRouter.

## [2.4.0] - 2027-01-02

The first tagged release since 2.1.0. It covers everything since version 2.3.2 of July 2026.

### Before you upgrade

- Run `pip install -r requirements.txt` and `playwright install chromium`.
- Backups are off until `WEEBOT_BACKUP_DIR` names a folder in `.env`. They run daily at 03:00 local time
  while the backend runs.
- Set `OLLAMA_ENABLED=false` if you do not run a local Ollama server.

### Added

- **Approvals**: a yes can cover a kind of command, a cheap model reviews commands that no rule
  covers, and an automatic mode (`--auto`, and a switch in the web UI) still refuses the commands
  that must never run unasked.
- **Sessions**: rewind, retry and branch a conversation; resume a session that a stopped server
  left running; a separate CANCELLED status; search that finds parts of words and non-Latin text.
- **Coding tools**: variables stay between `python_execute` calls, edits match approximately and
  refuse a file that changed meanwhile, and new language-server errors are reported after an edit.
- **Connections**: an OpenAI-compatible API under `/v1`, trust levels for MCP servers, browser
  logins filled from a credential vault, and `op://` and `bws://` references in `.env`.
- **Learning**: the learning loops (saved rules, memory consolidation, skill promotion) are on by
  default.
- **Web UI**: a live plan checklist, the models and recorded cost of each task, and a mission
  control page.
- `install_tool` installs a missing dependency from PyPI, npm or winget.

### Fixed

- A tool call approved in the web UI runs and its step continues. The step used to start again and
  ask for another approval each time (#237).
- A final check that could not run is reported. It used to end without a word (#238).
- A task that reads a file with the word "blocked" no longer fails its final check, and a failed
  check is now told in the conversation (#242).
- A stopped Ollama server no longer delays every model call, and its roles fall back to a cloud
  model (#239).
- The command line approval prompt shows the whole call before you answer (#240).
- A restored database keeps the changes that were still in its write-ahead log (#231).
- `health`, `costs`, `list-projects` and `export` end their process (#232).
- Sub-agents stop when their workflow is cancelled (#233), and a failed run releases its tools
  before its retry starts (#234).
- Placeholder text in `.env` no longer counts as a provider key (#235).
- Work that was not recovered is no longer reported as a success (#202), and a mail send that timed
  out is reported as unknown (#198).
- Defects found by whole-project audits in mail, gateways, scheduling, persistence and the shell and
  network guards (#129, #130, #211, #216, #229).

### Known limits

- After a restart of the backend, a step that waited for approval starts again.
- PostgreSQL is not tested for this release. Use SQLite.

### Production Readiness (Phases 0–2)

#### Added
- **Rate limiting**: tiered token-bucket middleware (5 tiers: health, read, mutating, webhook, expensive), configurable via `WEEBOT_RATE_LIMIT_ENABLED`, with `Retry-After` and `X-RateLimit-*` headers (#WI-12)
- **Per-principal API keys**: `ApiKeyPort` + SQLite adapter, CLI key management (`weebot auth create-key`), backward-compatible with `WEEBOT_API_KEY` (#WI-11)
- **Database backup**: online SQLite backup via `sqlite3.Connection.backup()`, integrity verification, 30-day retention, daily cron at 03:00 local time (#WI-16)
- **Container hardening**: non-root user, `cap_drop: ALL`, `read_only` filesystem, `tmpfs` mounts, resource limits, Valkey password authentication (#WI-13)
- **Frontend quality gates**: CI job running `npm ci`, `npm run lint`, `tsc --noEmit`, `npm run build` (#WI-15)
- **Supply-chain scanning**: dedicated `security-scan` CI job with `pip-audit`, `bandit` SAST, and `npm audit` (#WI-10)
- **Model catalog validation**: 60 models cross-validated at startup against `_ROLE_MODEL_CASCADE` (#WI-04)
- **Build system**: `pyproject.toml` with `[build-system]`, dynamic version from `VERSION` file (#WI-05)

#### Changed
- **Dockerfile**: `CMD` changed from `python run_mcp.py` to `uvicorn weebot.interfaces.web.main:app` with `/api/live` health probe (#WI-08)
- **Persistence**: `_SessionQueries` now returns `dict` not `aiosqlite.Row` — fixes the type contract violation at the boundary (#WI-02)
- **Logging**: `WEEBOT_LOG_LEVEL` env var support; all 6 `datetime.utcnow()` calls replaced with `datetime.now(timezone.utc)` (#WI-09)
- **pytest config**: consolidated from `pytest.ini` into `pyproject.toml` `[tool.pytest.ini_options]` (#WI-06)
- **Schema governance**: 8 core tables moved under Alembic; runtime DDL removed from `checkpoint_store.py` (#WI-17)
- **Scheduler service**: removed from Docker Compose (was a silent no-op; scheduler runs inside API lifespan)
- **Correlation IDs**: middleware adding `X-Correlation-Id` on every HTTP response
- **Async blocking I/O**: reduced violations from 94 to 87 in hot-path tools (`ocr`, `reasoner`, `image_gen`, `video_ingest`) (#WI-14)

#### Fixed
- **Session persistence**: `load_session()` / `list_sessions()` no longer raise `AttributeError` — fixes silent data-availability failure (#WI-02)
- **Model catalog drift**: 8 orphaned model IDs replaced with catalog-valid alternatives (#WI-04)
- **`assert` in production**: replaced with explicit `TypeError` (survives `python -O`) in `_row_to_session`
- **`Dockerfile.api` migration gap**: added `docker-entrypoint.sh` entrypoint so Alembic runs on container start
- **`datetime.utcnow`**: fully eradicated (6 sites across 5 files)
- **Dead code**: removed unreferenced `Dockerfile.web`
- **`pytest.ini`**: properly deleted (was shadowing `pyproject.toml` config)

#### Removed
- `pytest.ini` (config merged into `pyproject.toml`)
- `weebot/tests/` shadow tree (27 stale test files moved to `tests/*/stale/`)
- `Dockerfile.web` (unreferenced; UI uses `weebot-ui/Dockerfile`)
- In-app Alembic migration from FastAPI lifespan (entrypoint handles it with `set -e`)
