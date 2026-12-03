"""A crashed MCP server recovers on the next call (T11, M15-D1).

A dead session stayed in `_clients`: `call_tool` reconnected only when the entry was missing,
so every later call failed with the same error. A transport error now drops the session,
reconnects once and retries once; a call also has a timeout.
"""

from __future__ import annotations

import asyncio
import types

import anyio
import pytest

from weebot.core.mcp_naming import build_namespaced_name
from weebot.domain.models.mcp import MCPServerConfig
from weebot.infrastructure.mcp.mcp_client_manager import MCPClientManager, is_transport_error

TOOL = build_namespaced_name("srv", "do_it")


class _Coded(Exception):
    """What the SDK raises for a request whose stream closed: an error with a JSON-RPC code."""

    def __init__(self, code):
        super().__init__(f"code {code}")
        self.code = code


class _Session:
    def __init__(self, outcome="ok", delay=0.0):
        self.outcome, self.delay, self.calls = outcome, delay, 0

    async def call_tool(self, name, arguments):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        text = types.SimpleNamespace(text=self.outcome)
        return types.SimpleNamespace(isError=False, content=[text])


@pytest.fixture
def server(monkeypatch):
    """A manager whose `srv` connects to the next session in `server.queue`."""
    state = types.SimpleNamespace(queue=[], connects=0, down=False)

    async def _connect_server(self, name, cfg, stack):
        state.connects += 1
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


@pytest.mark.parametrize(
    "error",
    [anyio.ClosedResourceError(), anyio.BrokenResourceError(), anyio.EndOfStream(),
     BrokenPipeError(), ConnectionResetError(), EOFError(), _Coded(-32000)],
)
async def test_a_transport_error_reconnects_and_retries_once(server, error):
    dead, fresh = _Session(error), _Session("recovered")
    _install(server, dead)
    server.queue.append(fresh)
    assert await server.manager.call_tool(TOOL, {}) == "recovered"
    assert (dead.calls, fresh.calls, server.connects) == (1, 1, 1)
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
    first, second = _Session(EOFError()), _Session(EOFError())
    _install(server, first)
    server.queue.append(second)
    with pytest.raises(RuntimeError, match="MCP tool call failed"):
        await server.manager.call_tool(TOOL, {})
    assert (first.calls, second.calls, server.connects) == (1, 1, 1)
    await server.manager.cleanup()


async def test_a_server_that_stays_down_recovers_when_it_comes_back(server):
    _install(server, _Session(EOFError()))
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


async def test_a_hung_call_times_out_without_a_reconnect(server):
    hung = _Session(delay=5)
    _install(server, hung)
    server.manager._call_timeouts["srv"] = 0.05
    with pytest.raises(RuntimeError, match="timed out after 0.05s"):
        await server.manager.call_tool(TOOL, {})
    assert server.connects == 0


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
