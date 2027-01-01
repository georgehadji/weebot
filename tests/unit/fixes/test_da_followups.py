"""Audit follow-ups: gaps left between the DA fixes (DA-30, DA-31)."""

import pytest
from click.testing import CliRunner

from cli.commands import cron_agent
from weebot.application.services.cron_agent_runner import CronAgentRunner
from weebot.core.approval_policy import ExecApprovalPolicy
from weebot.core.shell_segments import SegmentSyntax
from weebot.domain.models.cron_job import CronJobRecord
from weebot.domain.models.event import ErrorEvent
from weebot.scheduling import cron_agent_store
from weebot.tools.agent_reach import _redirected_command, validate


@pytest.mark.parametrize(("schedule", "saved"), [("daily", 0), ("1d", 0), ("30min", 1)])
def test_cron_agent_create_refuses_what_the_scheduler_cannot_load(
    tmp_path, monkeypatch, schedule, saved
):
    monkeypatch.setattr(cron_agent_store, "CRON_JOBS_PATH", tmp_path / "cron_jobs.json")
    CliRunner().invoke(cron_agent.cron_create, [schedule, "do it"])
    assert len(cron_agent_store.load_jobs()) == saved


@pytest.mark.asyncio
async def test_a_flow_that_only_reports_an_error_is_a_failed_cron_run():
    class _Flow:
        async def run(self, prompt):
            yield ErrorEvent(error="planner down")

    runner = CronAgentRunner(flow_factory=lambda **_: _Flow())
    result = await runner.run(CronJobRecord(id="j", name="j", schedule="1h", prompt="p"))
    assert result == "⚠️ Cron job failed: planner down"


@pytest.mark.parametrize(
    "command",
    [
        "& 'del' -Recurse C:\\Windows",
        "& 'ri' -r -fo C:\\Users\\me\\Documents",
        "& 'sc' -Path a -Value b",
        "${x} = ri foo",
        "$a.b = ri foo",
    ],
)
def test_a_quoted_or_assigned_alias_asks(command):
    result = ExecApprovalPolicy().evaluate(command)
    assert result.requires_confirmation or not result.approved


@pytest.mark.parametrize(
    "code",
    [
        "return copy.deepcopy(x)",
        "return copy(x)",
        "if ('move' in actions):\n    pass",
        "z = (sc - mu) / sd",
        "print(f'Score: {sc}')",
        "if (ri > 0):\n    pass",
        "return sc",
    ],
)
def test_ordinary_python_is_not_read_as_a_shell_alias(code):
    result = ExecApprovalPolicy().evaluate(code, syntax=SegmentSyntax.PYTHON)
    assert result.approved and not result.requires_confirmation


def test_a_redirect_to_plain_http_drops_the_credential():
    command = "curl -sL -H 'Authorization: Bearer t' https://a.com/x"
    assert "Bearer" not in _redirected_command(command, "http://a.com/x")
    assert "Bearer" in _redirected_command(command, "https://a.com/y")


def test_a_continued_line_is_one_command():
    argv, error = validate('yt-dlp --skip-download \\\n "https://youtu.be/abc"')
    assert error is None, error
    assert argv[0] == "yt-dlp"
