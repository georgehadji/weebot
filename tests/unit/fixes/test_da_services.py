"""Audit DA-17/18/33/34/35/40/41: application and domain service defects."""

from __future__ import annotations

import pytest

from weebot.application.services.constraint_compilers import compile_enforceable
from weebot.application.services.memory_compactor import MemoryCompactor
from weebot.application.services.session_constraint_extractor import SessionConstraintExtractor
from weebot.application.services.step_evidence_auditor import StepEvidenceAuditor
from weebot.application.services.task_runner import TaskRunner
from weebot.domain.models.audit import AuditVerdict
from weebot.domain.models.event import ToolEvent, ToolStatus
from weebot.domain.models.session import Session, SessionStatus
from weebot.domain.models.session_constraint import SessionConstraintRegistry
from weebot.domain.services.plan_template_cache import compute_task_hash, tokenize


def _run(cmd, out, **kwargs):
    return ToolEvent(
        tool_name="bash",
        function_args={"command": cmd},
        status=ToolStatus.CALLED,
        result=out,
        **kwargs,
    )


async def _verdict(*events):
    return (await StepEvidenceAuditor(None).audit_step(None, list(events))).verdict


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        "10 failed, 3 passed in 1.0s",
        "FAILED tests/test_a.py::test_b - assert 0",
        "==== ERRORS ====\n____ ERROR collecting tests/test_a.py ____",
        "Interrupted: 1 error during collection",
        "ERROR: file or directory not found: tests/nope",
        "ImportError while loading conftest 'tests/conftest.py'.",
        "--- FAIL: TestX (0.00s)\nFAIL",
        "error[E0425]: cannot find value `x`",
        "  2 failing",
    ],
)
async def test_a_failure_hidden_behind_a_pipe_is_caught(output):
    assert await _verdict(_run("pytest -q 2>&1 | tail -3", output)) == AuditVerdict.FAIL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        "tests/test_error_paths.py .....\n5 passed in 0.2s",
        "tests/a.py::test_failed_login PASSED\n1 passed, 1 xfailed, 0 failed, 0 errors",
    ],
)
async def test_a_passing_run_that_mentions_errors_passes(output):
    assert await _verdict(_run("pytest -v", output)) == AuditVerdict.PASS


@pytest.mark.asyncio
async def test_a_nonzero_exit_fails_without_any_marker():
    event = _run("npm test", "boom", is_error=True)
    assert await _verdict(event) == AuditVerdict.FAIL


@pytest.mark.asyncio
async def test_only_the_last_run_of_the_same_command_counts():
    red = _run("pytest -q", "ERROR: Exit code 1", is_error=True)
    green = _run("pytest -q", "1 passed in 0.1s")
    other = _run("pytest tests/other -q", "1 passed in 0.1s")
    assert await _verdict(red, green) == AuditVerdict.PASS
    assert await _verdict(green, red) == AuditVerdict.FAIL
    assert await _verdict(red, other) == AuditVerdict.FAIL


class _Repo:
    def __init__(self):
        self.sessions = {}

    async def save_session(self, session):
        self.sessions[session.id] = session

    async def save_session_if_unchanged(self, session, updated_at):
        self.sessions[session.id] = session
        return True

    async def load_session(self, session_id):
        return self.sessions.get(session_id)

    async def update_session_status(self, session_id, status, expected=None):
        return True


class _Flow:
    def is_done(self):
        return False

    async def run(self, prompt):
        raise RuntimeError("boom")
        yield  # pragma: no cover

    async def teardown(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", [SessionStatus.FAILED, SessionStatus.COMPLETED, SessionStatus.WAITING]
)
async def test_new_user_input_gets_a_fresh_retry_budget(status):
    repo = _Repo()
    runner = TaskRunner(repo, max_session_retries=1)
    session = Session(id="s1", status=status)
    session.context.extra["retries_remaining"] = 0
    await repo.save_session(session)

    if status == SessionStatus.WAITING:
        await runner.resume_session("s1", "go on", lambda _s: _Flow())
    else:
        await runner.start_session(session, lambda _s: _Flow())
    remaining = runner._retries["s1"].remaining
    await runner.cancel_session("s1")  # do not sit out the retry backoff

    assert remaining == 1


def test_non_latin_tasks_get_their_own_template_keys():
    assert compute_task_hash("Δημιούργησε αναφορά πωλήσεων") != compute_task_hash(
        "Διάγραψε παλιά αρχεία καταγραφής"
    )
    assert compute_task_hash("删除 日志文件") != compute_task_hash("备份 日志文件")
    assert compute_task_hash("do it") != compute_task_hash("???")
    assert tokenize("Διάγραψε παλιά αρχεία")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "Never delete the database. Go ahead and refactor the parser.",
        "Go ahead and refactor the parser, but never delete the database.",
    ],
)
async def test_a_prohibition_stays_enforceable_beside_a_permission(text):
    registry = SessionConstraintRegistry()
    result = await SessionConstraintExtractor(llm=None).extract(text, registry=registry)
    for constraint in result.added:
        registry = registry.add(constraint)

    assert compile_enforceable(registry), [(c.text, c.direction) for c in result.added]


def test_calls_with_different_arguments_and_equal_output_are_all_kept():
    events = [_run(c, "") for c in ("mkdir a", "mkdir b")]
    kept = MemoryCompactor()._deduplicate_repeated_tool_results(events)
    assert [e.function_args["command"] for e in kept] == ["mkdir a", "mkdir b"]
