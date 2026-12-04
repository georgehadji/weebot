"""A timed-out mail send has an unknown outcome, and the agent is told so (T12, M16-D1).

`wait_for(to_thread(...))` abandons the worker thread on timeout but the send keeps running, so
"timed out" read as "not sent" and a retry could mail the recipient twice. A timed-out send now
says the outcome is unknown and to look in Sent first; a timed-out read stays a plain timeout.
Until the abandoned send ends, no jmap_request runs, so a Sent check cannot miss it.
"""

from __future__ import annotations

import asyncio
import json
import threading
from unittest.mock import patch

import pytest

from weebot.core.jmap_ops import request_sends_mail
from weebot.tools import atomic_mail_tool
from weebot.tools.atomic_mail_tool import _BREAKER, AtomicMailTool

SEND = json.dumps([["EmailSubmission/set", {"create": {"s": {}}}, "c0"]])
READ = json.dumps([["Email/query", {}, "c0"]])
HIDDEN_SEND = json.dumps([["Email$S/set", {}, "c0"]])  # a send once $S is filled in (R02)


@pytest.fixture(autouse=True)
def reset_state():
    _BREAKER._breakers.clear()
    atomic_mail_tool._unfinished_sends.clear()
    yield
    _BREAKER._breakers.clear()
    atomic_mail_tool._unfinished_sends.clear()


class _Mail:
    """A tool with a 50 ms timeout over a handler that blocks until `release` is set."""

    def __init__(self):
        self.calls: list[str] = []
        self.release = threading.Event()
        self.tool = AtomicMailTool().model_copy(update={"default_timeout_seconds": 0.05})

    def _handler(self, action, args):
        self.calls.append(action)
        self.release.wait(5)
        return {"content": [{"text": "sent"}], "isError": False}

    async def run(self, **kwargs):
        with patch(
            "weebot.tools.atomic_mail_tool._load_handle_tool_call", return_value=self._handler
        ):
            return await self.tool.execute(**kwargs)

    async def finish(self):
        """Let the abandoned thread end and wait until the tool sees it is done."""
        self.release.set()
        for _ in range(100):
            if not atomic_mail_tool._send_still_running():
                return
            await asyncio.sleep(0.02)
        raise AssertionError("the abandoned send never finished")


async def _run(**kwargs):
    mail = _Mail()
    result = await mail.run(**kwargs)
    await mail.finish()
    return result, mail.calls


@pytest.mark.parametrize(
    "kwargs",
    [
        {"action": "jmap_request", "ops_file": "send_mail", "vars": {"TO": "a@b.c"}},
        {"action": "jmap_request", "ops_file": "reply"},
        {"action": "jmap_request", "ops": SEND},
        {"action": "jmap_request", "ops_file": "C:/elsewhere/my_send.json"},
    ],
)
async def test_a_timed_out_send_is_unknown_and_not_retried(kwargs):
    result, calls = await _run(**kwargs)
    assert result.is_error
    assert "OUTCOME UNKNOWN" in result.error
    assert "Sent" in result.error
    assert result.metadata["outcome"] == "unknown"
    assert calls == ["jmap_request"]  # one attempt, no automatic retry


@pytest.mark.parametrize(
    "kwargs",
    [
        {"action": "help"},
        {"action": "jmap_request", "ops_file": "list_inbox"},
        {"action": "jmap_request", "ops": READ},
        {"action": "jmap_request", "ops_file": "send_mail", "dry_run": True},
    ],
)
async def test_a_timed_out_read_is_a_plain_timeout(kwargs):
    result, calls = await _run(**kwargs)
    assert result.is_error
    assert "timed out" in result.error
    assert "UNKNOWN" not in result.error
    assert "outcome" not in result.metadata
    assert len(calls) == 1


async def test_nothing_runs_while_an_abandoned_send_is_still_going():
    mail = _Mail()
    first = await mail.run(action="jmap_request", ops_file="send_mail")
    assert "OUTCOME UNKNOWN" in first.error

    check = await mail.run(action="jmap_request", ops_file="list_inbox")  # a Sent check
    assert check.is_error and check.metadata["outcome"] == "unknown"
    assert "still running" in check.error
    resend = await mail.run(action="jmap_request", ops_file="send_mail")
    assert "still running" in resend.error
    assert mail.calls == ["jmap_request"]  # neither follow-up reached the handler

    await mail.finish()
    mail.tool = AtomicMailTool()  # normal timeout again
    after = await mail.run(action="jmap_request", ops_file="list_inbox")
    assert not after.is_error
    assert mail.calls == ["jmap_request", "jmap_request"]


async def test_other_actions_are_not_held_up_by_an_abandoned_send():
    mail = _Mail()
    await mail.run(action="jmap_request", ops_file="send_mail")
    helped = await mail.run(action="help")
    assert "still running" not in (helped.error or "")
    await mail.finish()


async def test_an_error_during_a_send_is_also_unknown_but_a_read_error_is_not():
    def boom(action, args):
        raise ConnectionError("reset by peer")

    tool = AtomicMailTool()
    with patch("weebot.tools.atomic_mail_tool._load_handle_tool_call", return_value=boom):
        sent = await tool.execute(action="jmap_request", ops_file="send_mail")
        read = await tool.execute(action="jmap_request", ops_file="list_inbox")
    assert "OUTCOME UNKNOWN" in sent.error and sent.metadata["outcome"] == "unknown"
    assert "reset by peer" in sent.error
    assert read.error == "Atomic Mail error: reset by peer"
    assert "outcome" not in read.metadata


@pytest.mark.parametrize(
    "args, sends",
    [
        ({"action": "register"}, False),
        ({"action": "help"}, False),
        ({"action": "jmap_request", "ops_file": "list_inbox.json"}, False),
        ({"action": "jmap_request", "ops_file": "send_mail", "dry_run": True}, False),
        ({"action": "jmap_request", "ops": READ}, False),
        ({"action": "jmap_request", "ops_file": "send_mail"}, True),
        ({"action": "jmap_request", "ops_file": "/any/other/path.json"}, True),
        ({"action": "jmap_request", "ops": SEND}, True),
        ({"action": "jmap_request", "ops": HIDDEN_SEND, "vars": {"S": "Submission"}}, True),
        ({"action": "jmap_request", "ops": "not json"}, True),  # unreadable: fail closed
        ({"action": "jmap_request"}, True),  # neither ops nor preset: fail closed
    ],
)
def test_which_calls_may_send(args, sends):
    assert request_sends_mail(args) is sends
