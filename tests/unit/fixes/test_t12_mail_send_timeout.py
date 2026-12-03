"""A timed-out mail send has an unknown outcome, and the agent is told so (T12, M16-D1).

`wait_for(to_thread(...))` abandons the worker thread on timeout but the send keeps running, so
"timed out" read as "not sent" and a retry could mail the recipient twice. A timed-out send now
says the outcome is unknown and to look in Sent first; a timed-out read stays a plain timeout.
"""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import patch

import pytest

from weebot.core.jmap_ops import request_sends_mail
from weebot.tools.atomic_mail_tool import _BREAKER, AtomicMailTool

SEND = json.dumps([["EmailSubmission/set", {"create": {"s": {}}}, "c0"]])
READ = json.dumps([["Email/query", {}, "c0"]])
HIDDEN_SEND = json.dumps([["Email$S/set", {}, "c0"]])  # a send once $S is filled in (R02)


@pytest.fixture(autouse=True)
def reset_breaker():
    _BREAKER._breakers.clear()
    yield
    _BREAKER._breakers.clear()


async def _run(**kwargs):
    """Run the tool against a handler that outlives the timeout; return (result, handler calls)."""
    calls = []

    def handler(action, args):
        calls.append(action)
        time.sleep(0.3)
        return {"content": [{"text": "sent"}], "isError": False}

    real_wait_for = asyncio.wait_for

    async def short_wait_for(awaitable, timeout):  # the tool's 60 s limit, made short
        return await real_wait_for(awaitable, 0.05)

    with patch("weebot.tools.atomic_mail_tool._load_handle_tool_call", return_value=handler):
        with patch("weebot.tools.atomic_mail_tool.asyncio.wait_for", short_wait_for):
            result = await AtomicMailTool().execute(**kwargs)
    await asyncio.sleep(0.4)  # the abandoned thread finishes; nothing starts it again
    return result, calls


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
