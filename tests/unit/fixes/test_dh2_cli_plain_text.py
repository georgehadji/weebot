"""Text that is not ours reaches the terminal whole (D31, December 2026 defect hunt)."""

from __future__ import annotations

import asyncio
import io

import pytest
from click.testing import CliRunner
from rich.console import Console

import cli.main as main
import cli.ui as ui
from cli.commands import guard, ponytail
from weebot.domain.exceptions import WeebotError
from weebot.domain.models.event import ErrorEvent, MessageEvent, WaitForUserEvent
from weebot.interfaces.cli.event_logger import CLIEventSubscriber, _format_event

# rich reads `[x]` as a style and drops it, and raises on a closing tag nobody opened.
OUTSIDE = "xs[i] = ys[key] [/done]"


def _wide() -> Console:
    return Console(file=io.StringIO(), width=300)


def test_print_plain_changes_nothing(capsys):
    ui.print_plain(OUTSIDE)
    assert capsys.readouterr().out == OUTSIDE + "\n"


def test_a_model_answer_is_printed_whole(monkeypatch, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    monkeypatch.setattr(ponytail, "_load_skill", lambda name: "skill")
    monkeypatch.setattr(
        ponytail, "_get_llm", lambda: type("L", (), {"complete": lambda self, prompt: OUTSIDE})()
    )
    result = CliRunner().invoke(ponytail.cmd_ponytail_audit, ["--path", str(tmp_path)])
    assert result.exit_code == 0 and OUTSIDE in result.output


def test_the_approval_question_shows_the_whole_command(monkeypatch):
    monkeypatch.delenv("WEEBOT_AUTO_APPROVE", raising=False)
    monkeypatch.setattr(ui.sys, "stdin", type("T", (), {"isatty": lambda self: True})())
    monkeypatch.setattr(ui.Prompt, "ask", lambda *a, **k: "n")
    screen = ui.AgenticUI()
    screen._console = _wide()
    assert screen.ask_approval("bash", "ls [rm -rf x] [/b]", "why [not]") is False
    shown = screen._console.file.getvalue()
    assert "ls [rm -rf x] [/b]" in shown and "why [not]" in shown


def test_the_guard_shows_the_whole_command():
    result = CliRunner().invoke(guard.guard, ["check", "--command", "ls [rm] [/b]"])
    assert "ls [rm] [/b]" in result.output, result.output


@pytest.mark.parametrize("error", [WeebotError(OUTSIDE), RuntimeError(OUTSIDE)])
def test_the_last_error_handler_prints_the_error(monkeypatch, capsys, error):
    def _fail():
        raise error

    monkeypatch.setattr(main, "cli", _fail)
    with pytest.raises(SystemExit):
        main._wrap_main()
    out = capsys.readouterr().out
    assert "ys[key]" in out and "[/done]" in out


@pytest.mark.parametrize(
    "event",
    [MessageEvent(message=OUTSIDE), ErrorEvent(error=OUTSIDE), WaitForUserEvent(question=OUTSIDE)],
)
def test_an_event_keeps_its_text(event, capsys):
    console = _wide()
    console.print(_format_event(event))
    assert OUTSIDE in console.file.getvalue()
    # Without rich the line has neither its tags nor escape signs.
    asyncio.run(CLIEventSubscriber(use_rich=False).on_event(event))
    plain = capsys.readouterr().out
    assert OUTSIDE in plain and "[bold" not in plain and "\\[" not in plain
