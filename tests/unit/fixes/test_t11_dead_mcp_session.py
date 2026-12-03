"""A crashed MCP server recovers on the next call (T11, M15-D1).

A dead session stayed in `_clients`: `call_tool` reconnected only when the entry was missing,
so every later call failed with the same error. A transport error now drops the session and
reconnects; a call that never reached the server is repeated once, a call that may have run is
not. A call also has a timeout that leaves out time spent waiting on the user.
"""

from __future__ import annotations

import asyncio
import types

import anyio
import pytest

from weebot.core.mcp_naming import build_namespaced_name
from weebot.domain.models.mcp import MCPServerConfig
import weebot.infrastructure.mcp.mcp_client_manager as manager_module
from weebot.infrastructure.mcp.mcp_client_manager import MCPClientManager, is_transport_error

TOOL = build_namespaced_name("srv", "do_it")
NOT_SENT = [anyio.ClosedResourceError(), anyio.BrokenResourceError(), BrokenPipeError()]
MAY_HAVE_RUN = [anyio.EndOfStream(), ConnectionResetError(), EOFError(), None]  # None: code -32000


class _Coded(Exception):
    """What the SDK raises for a request whose stream closed: an error with a JSON-RPC code."""

    def __init__(self, code):
        super().__init__(f"code {code}")
        self.code = code


class _Session:
    def __init__(self, outcome="ok", delay=0.0, ping_ok=True):
        self.outcome, self.delay, self.ping_ok, self.calls = outcome, delay, ping_ok, 0

    async def call_tool(self, name, arguments):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        text = types.SimpleNamespace(text=self.outcome)
        return types.SimpleNamespace(isError=False, content=[text])

    async def send_ping(self):
        if not self.ping_ok:
            await asyncio.sleep(60)


@pytest.fixture
def server(monkeypatch):
    """A manager whose `srv` connects to the next session in `server.queue`."""
    state = types.SimpleNamespace(queue=[], connects=0, down=False, delay=0.0)

    async def _connect_server(self, name, cfg, stack):
        state.connects += 1
        await asyncio.sleep(state.delay)
        if state.down:
            raise RuntimeError("server is down")
        self._clients[name] = state.queue.pop(0)
        self._tools_cache[name] = [types.SimpleNamespace(name="do_it")]

    monkeypatch.setattr(MCPClientManager, "_connect_server", _connect_server)
    m = MCPClientManager({"mcpServers": {"srv": {"command": "x"}}}, max_retries=1)
    m._tools_cache["srv"] = [types.SimpleNamespace(name="do_it")]
    state.manager = m
    return state


def _install(server, session):
    server.manager._clients["srv"] = session


@pytest.mark.parametrize("error", NOT_SENT)
async def test_a_call_that_never_reached_the_server_is_repeated_once(server, error):
    dead, fresh = _Session(error), _Session("recovered")
    _install(server, dead)
    server.queue.append(fresh)
    assert await server.manager.call_tool(TOOL, {}) == "recovered"
    assert (dead.calls, fresh.calls, server.connects) == (1, 1, 1)
    await server.manager.cleanup()


@pytest.mark.parametrize("error", MAY_HAVE_RUN)
async def test_a_call_that_may_have_run_is_not_repeated(server, error):
    dead, fresh = _Session(error or _Coded(-32000)), _Session("recovered")
    _install(server, dead)
    server.queue.append(fresh)
    with pytest.raises(RuntimeError, match="not repeated"):
        await server.manager.call_tool(TOOL, {})
    assert (dead.calls, fresh.calls, server.connects) == (1, 0, 1)
    # The server was reconnected, so the next call works.
    assert await server.manager.call_tool(TOOL, {}) == "recovered"
    await server.manager.cleanup()


async def test_later_calls_use_the_new_session(server):
    dead, fresh = _Session(anyio.ClosedResourceError()), _Session("recovered")
    _install(server, dead)
    server.queue.append(fresh)
    await server.manager.call_tool(TOOL, {})
    await server.manager.call_tool(TOOL, {})
    assert (dead.calls, fresh.calls, server.connects) == (1, 2, 1)
    await server.manager.cleanup()


@pytest.mark.parametrize("error", [ValueError("bad arguments"), _Coded(-32602)])
async def test_a_tool_error_is_not_a_dead_server(server, error):
    session = _Session(error)
    _install(server, session)
    with pytest.raises(RuntimeError, match="MCP tool call failed"):
        await server.manager.call_tool(TOOL, {})
    assert (session.calls, server.connects) == (1, 0)


async def test_the_retry_is_not_retried(server):
    first, second = _Session(BrokenPipeError()), _Session(BrokenPipeError())
    _install(server, first)
    server.queue.append(second)
    with pytest.raises(RuntimeError, match="MCP tool call failed"):
        await server.manager.call_tool(TOOL, {})
    assert (first.calls, second.calls, server.connects) == (1, 1, 1)
    await server.manager.cleanup()


async def test_a_server_that_stays_down_recovers_when_it_comes_back(server):
    _install(server, _Session(anyio.ClosedResourceError()))
    server.down = True
    with pytest.raises(RuntimeError, match="reconnecting failed"):
        await server.manager.call_tool(TOOL, {})
    assert "srv" not in server.manager._clients

    server.down = False  # the tools stayed resolvable, so the next call can try again
    server.queue.append(_Session("back"))
    assert await server.manager.call_tool(TOOL, {}) == "back"
    await server.manager.cleanup()


async def test_calls_that_fail_together_share_one_reconnect(server):
    dead, fresh = _Session(anyio.ClosedResourceError(), delay=0.05), _Session("recovered")
    _install(server, dead)
    server.queue.append(fresh)
    results = await asyncio.gather(*(server.manager.call_tool(TOOL, {}) for _ in range(3)))
    assert results == ["recovered"] * 3
    assert (dead.calls, fresh.calls, server.connects) == (3, 3, 1)
    await server.manager.cleanup()


async def test_calls_queued_behind_a_failed_reconnect_share_its_failure(server):
    _install(server, _Session(anyio.ClosedResourceError(), delay=0.05))
    server.down = True
    results = await asyncio.gather(
        *(server.manager.call_tool(TOOL, {}) for _ in range(4)), return_exceptions=True
    )
    assert all(isinstance(r, RuntimeError) for r in results)
    assert server.connects == 1  # one attempt for the burst, not one per call


async def test_a_call_cancelled_during_a_reconnect_leaves_the_server_recoverable(server):
    _install(server, _Session(anyio.ClosedResourceError()))
    server.delay = 0.2
    call = asyncio.create_task(server.manager.call_tool(TOOL, {}))
    await asyncio.sleep(0.05)  # inside the reconnect
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    assert not server.manager._reconnect_lock("srv").locked()

    server.delay = 0.0
    server.queue.append(_Session("back"))
    assert await server.manager.call_tool(TOOL, {}) == "back"
    await server.manager.cleanup()


async def test_a_hung_call_times_out_and_a_dead_server_is_dropped(server, monkeypatch):
    hung = _Session(delay=5, ping_ok=False)
    _install(server, hung)
    server.manager._call_timeouts["srv"] = 0.05
    monkeypatch.setattr(manager_module, "_PING_TIMEOUT", 0.05)
    with pytest.raises(RuntimeError, match="timed out after 0.05s"):
        await server.manager.call_tool(TOOL, {})
    assert "srv" not in server.manager._clients  # the next call reconnects

    server.queue.append(_Session("back"))
    assert await server.manager.call_tool(TOOL, {}) == "back"
    await server.manager.cleanup()


async def test_a_slow_call_on_a_live_server_keeps_its_session(server):
    slow = _Session(delay=5, ping_ok=True)
    _install(server, slow)
    server.manager._call_timeouts["srv"] = 0.05
    with pytest.raises(RuntimeError, match="timed out"):
        await server.manager.call_tool(TOOL, {})
    assert server.manager._clients["srv"] is slow
    assert server.connects == 0


async def test_time_spent_waiting_on_the_user_is_not_the_tools_time(server):
    _install(server, _Session("answered", delay=0.3))
    server.manager._call_timeouts["srv"] = 0.1
    server.manager._awaiting_reply["srv"] = 1  # an elicitation is open
    assert await server.manager.call_tool(TOOL, {}) == "answered"


async def test_a_callback_marks_the_server_as_waiting_while_it_runs(server):
    seen = []

    async def ask(context, params):
        seen.append(server.manager._awaiting_reply["srv"])
        return "reply"

    wrapped = server.manager._not_timed("srv", ask)
    assert await wrapped(None, None) == "reply"
    assert seen == [1]
    assert server.manager._awaiting_reply["srv"] == 0


async def test_a_server_that_is_down_offers_no_tools(server):
    tool = types.SimpleNamespace(name="do_it", description="d", inputSchema={})
    server.manager._tools_cache["srv"] = [tool]
    assert await server.manager.get_all_tools() == []
    _install(server, _Session())
    assert [t["function"]["name"] for t in await server.manager.get_all_tools()] == [TOOL]


async def test_the_call_timeout_comes_from_the_server_config(monkeypatch):
    async def _connect(self, config, stack):
        pass

    monkeypatch.setattr(MCPClientManager, "_connect_stdio", _connect)
    m = MCPClientManager({})
    await m._connect_server("srv", {"command": "x", "call_timeout_seconds": 7}, None)
    assert m._call_timeouts["srv"] == 7
    assert MCPServerConfig(name="s", command="x").call_timeout_seconds == 120


def test_is_transport_error_ignores_other_errors():
    assert not is_transport_error(ValueError("x"))
    assert not is_transport_error(TimeoutError())
    assert not is_transport_error(_Coded(-32601))
