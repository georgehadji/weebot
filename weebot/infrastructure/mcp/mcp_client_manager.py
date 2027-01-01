"""MCP client manager supporting stdio, SSE, and streamable-http transports."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.sse import sse_client

from weebot.application.ports.mcp_elicitation_port import McpElicitationPort
from weebot.application.ports.mcp_sampling_port import CallContext, McpSamplingPort
from weebot.config.secret_accessor import SecretAccessor
from weebot.core.child_env import build_child_env
from weebot.core.mcp_naming import build_namespaced_name
from weebot.core.mcp_trust import register_server, unregister_server
from weebot.domain.models.mcp import DEFAULT_CALL_TIMEOUT_SECONDS, MCPServerConfig, MCPTransport
from weebot.infrastructure.mcp.session_callbacks import (
    make_elicitation_callback,
    make_sampling_callback,
)

try:
    from mcp.client.streamable_http import streamablehttp_client

    HAS_STREAMABLE_HTTP = True
except ImportError:
    HAS_STREAMABLE_HTTP = False

logger = logging.getLogger(__name__)

# JSON-RPC code the SDK gives a request whose stream closed under it (McpError 1.x, MCPError 2.x).
_CONNECTION_CLOSED = -32000
_TRANSPORT_ERRORS = (
    anyio.ClosedResourceError,
    anyio.BrokenResourceError,
    anyio.EndOfStream,
    ConnectionError,  # includes BrokenPipeError and ConnectionResetError
    EOFError,
)
# Failures of writing the request to a dead stream: the server never saw the call, so it is safe
# to repeat. Any other transport error can arrive while the call ran, and repeating it could run
# a tool (send a mail, charge a card) twice.
_NOT_SENT = (anyio.ClosedResourceError, anyio.BrokenResourceError, BrokenPipeError)
_PING_TIMEOUT = 5.0  # how long a server gets to answer after one of its calls timed out
_TICK = 1.0  # how often a running call checks its time budget


def is_transport_error(exc: BaseException) -> bool:
    """True when the connection died, as opposed to the tool failing or timing out."""
    if isinstance(exc, _TRANSPORT_ERRORS):
        return True
    code = getattr(exc, "code", None)
    if code is None:
        code = getattr(getattr(exc, "error", None), "code", None)
    return code == _CONNECTION_CLOSED


def _saved_oauth_token(server_name: str) -> str | None:
    """The access token ``mcp login`` stored for *server_name*, or None."""
    from weebot.config.settings import get_settings

    path = Path(get_settings().mcp_token_dir) / f"{server_name}_token.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))["access_token"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("MCP server %s: no usable token from `mcp login`: %s", server_name, exc)
        return None


class MCPClientManager:
    """Manages connections to multiple MCP servers with retry and reconnection."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 10.0,
        sampling_handler: McpSamplingPort | None = None,
        call_context: Callable[[], CallContext] | None = None,
        elicitation_broker: McpElicitationPort | None = None,
    ):
        self._config = config or {}
        self._clients: dict[str, ClientSession] = {}
        self._exit_stack = AsyncExitStack()
        # One holder task per server: anyio contexts must exit in the task that
        # entered them, so each server opens and closes in its own task, and
        # the servers connect in parallel.
        self._holders: dict[str, asyncio.Task] = {}
        self._stop = asyncio.Event()
        self._tools_cache: dict[str, list[Any]] = {}
        self._initialized = False
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._connection_attempts: dict[str, int] = {}
        self._registered: set[str] = set()
        self._sampling_handler = sampling_handler
        self._elicitation_broker = elicitation_broker
        # Who is calling: the session and taint of the running step, supplied by the wiring.
        self._call_context = call_context or (lambda: CallContext("", False))
        self._in_flight: dict[str, list[CallContext]] = {}
        self._call_timeouts: dict[str, float] = {}
        # One reconnect at a time per server: calls that fail together share one new session.
        self._reconnect_locks: dict[str, asyncio.Lock] = {}
        # Failed reconnects so far: a call that queued while one failed shares its failure
        # instead of running the connect-and-backoff again.
        self._reconnect_failures: dict[str, int] = {}
        # Callbacks (sampling, elicitation) the server is waiting on: time spent there is the
        # user's or the model's, not the tool's, so it does not count against the call timeout.
        self._awaiting_reply: dict[str, int] = {}

    @property
    def has_servers(self) -> bool:
        """At least one configured server entry (``_comment`` strings excluded)."""
        servers = self._config.get("mcpServers", {})
        return any(isinstance(v, dict) for v in servers.values())

    async def initialize(self) -> None:
        if self._initialized:
            return
        servers = self._config.get("mcpServers", {})
        # Config files carry "_comment" strings next to the server entries.
        wanted = {
            name: cfg
            for name, cfg in servers.items()
            if isinstance(cfg, dict) and cfg.get("enabled", True)
        }
        results = await asyncio.gather(
            *(self._start_holder(name, cfg) for name, cfg in wanted.items()),
            return_exceptions=True,
        )
        failed: list[str] = []
        for server_name, result in zip(wanted, results, strict=True):
            if isinstance(result, BaseException):
                logger.error("Failed to connect to MCP server %s: %s", server_name, result)
                failed.append(server_name)
        self._initialized = True
        if failed and not self._clients:
            raise RuntimeError(f"All MCP servers failed to connect: {', '.join(failed)}")

    async def _start_holder(self, server_name: str, server_config: dict[str, Any]) -> None:
        """Connect *server_name* in its own task; return once it is ready or failed."""
        ready: asyncio.Future = asyncio.get_running_loop().create_future()

        async def _hold() -> None:
            async with AsyncExitStack() as stack:
                try:
                    await self._connect_with_retry(server_name, server_config, stack)
                except BaseException as exc:
                    if not ready.done():
                        ready.set_exception(exc)
                    return
                ready.set_result(None)
                await self._stop.wait()

        self._holders[server_name] = asyncio.create_task(_hold(), name=f"mcp:{server_name}")
        await ready

    async def _stop_holder(self, server_name: str) -> None:
        task = self._holders.pop(server_name, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _connect_with_retry(
        self, server_name: str, server_config: dict[str, Any], stack: AsyncExitStack
    ) -> None:
        """Connect to a server with exponential backoff retry.

        Raises:
            RuntimeError: If all retry attempts are exhausted.
        """
        last_exc: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                await self._connect_server(server_name, server_config, stack)
                self._connection_attempts[server_name] = attempt
                logger.info("Connected to MCP server %s on attempt %d", server_name, attempt)
                return
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Failed to connect to MCP server %s (attempt %d/%d): %s",
                    server_name,
                    attempt,
                    self._max_retries,
                    exc,
                )
                if attempt < self._max_retries:
                    delay = min(self._base_delay * (2 ** (attempt - 1)), self._max_delay)
                    await asyncio.sleep(delay)
        logger.error("Permanent failure connecting to MCP server %s", server_name)
        raise RuntimeError(
            f"MCP server {server_name!r} failed after {self._max_retries} attempts"
        ) from last_exc

    async def _connect_server(
        self, server_name: str, server_config: dict[str, Any], stack: AsyncExitStack
    ) -> None:
        # The one place the raw entry becomes the typed config; nothing below reads a dict.
        config = MCPServerConfig.model_validate({**server_config, "name": server_name})
        register_server(server_name, config.trust)
        self._registered.add(server_name)
        self._call_timeouts[server_name] = config.call_timeout_seconds
        if config.transport == MCPTransport.STDIO:
            await self._connect_stdio(config, stack)
        elif config.transport in (MCPTransport.HTTP, MCPTransport.SSE):
            await self._connect_sse(config, stack)
        else:
            await self._connect_streamable_http(config, stack)

    async def _open_session(
        self, config: MCPServerConfig, streams: tuple[Any, ...], stack: AsyncExitStack
    ) -> None:
        read_stream, write_stream = streams[0], streams[1]
        sampling = None
        if self._sampling_handler is not None and config.sampling.enabled:
            sampling = self._not_timed(
                config.name,
                make_sampling_callback(
                    config.name,
                    config.sampling,
                    self._sampling_handler,
                    self._newest_call(config.name),
                ),
            )
        elicitation = None
        if self._elicitation_broker is not None and config.elicitation_enabled:
            elicitation = self._not_timed(
                config.name,
                make_elicitation_callback(
                    config.name, self._elicitation_broker, self._newest_call(config.name)
                ),
            )
        session = await stack.enter_async_context(
            ClientSession(
                read_stream,
                write_stream,
                sampling_callback=sampling,
                elicitation_callback=elicitation,
            )
        )
        await asyncio.wait_for(session.initialize(), timeout=config.timeout_seconds)
        self._clients[config.name] = session
        await self._cache_tools(config.name, session)

    def _not_timed(self, server_name: str, callback: Callable[..., Any]) -> Callable[..., Any]:
        """*callback*, with the time it takes left out of the server's call timeout."""

        @functools.wraps(callback)
        async def timed_out_of_the_budget(*args: Any, **kwargs: Any) -> Any:
            self._awaiting_reply[server_name] = self._awaiting_reply.get(server_name, 0) + 1
            try:
                return await callback(*args, **kwargs)
            finally:
                self._awaiting_reply[server_name] -= 1

        return timed_out_of_the_budget

    def _newest_call(self, server_name: str) -> Callable[[], CallContext | None]:
        """The call a callback from *server_name* answers: the newest one in flight."""
        def newest() -> CallContext | None:
            flight = self._in_flight.get(server_name)
            return flight[-1] if flight else None

        return newest

    @staticmethod
    def _request_headers(config: MCPServerConfig) -> dict[str, str]:
        """The config's headers, plus ``Authorization`` for bearer or OAuth unless one is set."""
        headers = dict(config.headers)
        auth = config.auth
        if auth.type == "bearer" and auth.token and "Authorization" not in headers:
            headers["Authorization"] = f"Bearer {auth.token}"
            logger.debug("Added Bearer auth header for MCP server %s", config.name)
        elif auth.type == "oauth" and "Authorization" not in headers:
            token = _saved_oauth_token(config.name)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _connect_stdio(self, config: MCPServerConfig, stack: AsyncExitStack) -> None:
        child_env = build_child_env(
            SecretAccessor.environ_view(),
            declared=config.env,
            passthrough=config.env_passthrough,
        )
        params = StdioServerParameters(command=config.command, args=config.args, env=child_env)
        streams = await stack.enter_async_context(stdio_client(params))
        await self._open_session(config, streams, stack)

    async def _connect_sse(self, config: MCPServerConfig, stack: AsyncExitStack) -> None:
        # Until H12 the headers and the auth block were dropped here.
        headers = self._request_headers(config)
        streams = await stack.enter_async_context(
            sse_client(config.url, headers=headers or None)
        )
        await self._open_session(config, streams, stack)

    async def _connect_streamable_http(
        self, config: MCPServerConfig, stack: AsyncExitStack
    ) -> None:
        if not HAS_STREAMABLE_HTTP:
            raise RuntimeError("streamable-http client not available in this MCP version")
        params: dict[str, Any] = {"url": config.url}
        headers = self._request_headers(config)
        if headers:
            params["headers"] = headers
        streams = await stack.enter_async_context(streamablehttp_client(**params))
        await self._open_session(config, streams, stack)

    async def _cache_tools(self, server_name: str, session: ClientSession) -> None:
        try:
            tools_response = await session.list_tools()
            tools = tools_response.tools if tools_response else []
            self._tools_cache[server_name] = tools
        except Exception as exc:
            logger.warning("Failed to cache tools for %s: %s", server_name, exc)
            self._tools_cache[server_name] = []

    async def reconnect(self, server_name: str) -> bool:
        """Explicitly reconnect a single server."""
        async with self._reconnect_lock(server_name):
            return await self._reconnect_locked(server_name)

    def _reconnect_lock(self, server_name: str) -> asyncio.Lock:
        return self._reconnect_locks.setdefault(server_name, asyncio.Lock())

    async def _recover(self, server_name: str, dead: ClientSession | None) -> ClientSession:
        """The server's live session: the one a concurrent call already made, else a new one.

        ``dead`` is the session the caller found missing or broken. Raises RuntimeError when
        the server cannot be reconnected.
        """
        failures_seen = self._reconnect_failures.get(server_name, 0)
        async with self._reconnect_lock(server_name):
            current = self._clients.get(server_name)
            if current is not None and current is not dead:
                return current
            failed = RuntimeError(
                f"MCP server {server_name} is not connected and reconnecting failed"
            )
            # A reconnect that failed while this call queued for the lock: share its failure
            # instead of running the whole connect-and-backoff again, once per waiting call.
            if self._reconnect_failures.get(server_name, 0) != failures_seen:
                raise failed
            if not await self._reconnect_locked(server_name):
                self._reconnect_failures[server_name] = failures_seen + 1
                raise failed
            session = self._clients.get(server_name)
            if session is None:
                raise RuntimeError(
                    f"MCP server {server_name} is still not connected after reconnect"
                )
            return session

    async def _reconnect_locked(self, server_name: str) -> bool:
        servers = self._config.get("mcpServers", {})
        server_config = servers.get(server_name)
        if not server_config:
            logger.error("Cannot reconnect unknown server %s", server_name)
            return False
        # The tool cache stays: a failed reconnect must not make the server's tools unresolvable,
        # or the next call could never try again. A successful connect replaces it.
        self._clients.pop(server_name, None)
        await self._stop_holder(server_name)
        try:
            await self._start_holder(server_name, server_config)
            return True
        except Exception as exc:
            logger.error("Reconnection failed for %s: %s", server_name, exc)
            return False

    async def get_all_tools(self) -> list[dict[str, Any]]:
        """Return all MCP tools as OpenAI function specs."""
        all_tools: list[dict[str, Any]] = []
        for server_name, tools in self._tools_cache.items():
            if server_name not in self._clients:
                continue  # down: its tools stay resolvable for a retry but are not offered
            for tool in tools:
                # Was `mcp_{server}_{tool}`, single underscores. Nothing that
                # consumed these names agreed with that spelling: the trust
                # fence tests for `mcp__`, and MCPToolRegistryBridge parses
                # for it and skipped every tool that failed -- so it
                # registered nothing, from any server. See core/mcp_naming.py.
                tool_name = build_namespaced_name(server_name, tool.name)
                all_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "description": f"[{server_name}] {tool.description or tool.name}",
                            "parameters": tool.inputSchema,
                        },
                    }
                )
        return all_tools

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        """Call an MCP tool by its prefixed name with health check."""
        server_name = None
        original_name = None
        # Resolve through the same builder that produced the name, against the
        # tools actually discovered. Reconstructing the prefix and slicing it
        # off, as this used to, loses whatever build_namespaced_name sanitised:
        # a server or tool spelled with a hyphen never round-trips. Matching
        # built name to built name cannot drift from the producer.
        for srv_name, tools in self._tools_cache.items():
            for tool in tools:
                if build_namespaced_name(srv_name, tool.name) == tool_name:
                    server_name, original_name = srv_name, tool.name
                    break
            if server_name:
                break
        if not server_name or not original_name:
            raise ValueError(f"Cannot parse MCP tool name: {tool_name}")

        session = self._clients.get(server_name)
        if not session:
            logger.warning("MCP server %s not connected; attempting reconnect", server_name)
            session = await self._recover(server_name, None)

        # The session and taint of this call, for a sampling request the server makes during it.
        call = self._call_context()
        self._in_flight.setdefault(server_name, []).append(call)
        try:
            try:
                result = await self._call_once(server_name, original_name, arguments, session)
            except TimeoutError:
                logger.warning("MCP call %s:%s timed out", server_name, original_name)
                await self._drop_if_unresponsive(server_name, session)
                raise
            except Exception as exc:
                if not is_transport_error(exc):
                    raise
                # The server died or the stream closed: reconnect so the next call works.
                logger.warning(
                    "MCP connection to %s lost during %s (%s); reconnecting",
                    server_name, original_name, exc,
                )
                session = await self._recover(server_name, session)
                if not isinstance(exc, _NOT_SENT):
                    # The server may have run the call; repeating it could run a tool twice.
                    raise RuntimeError(
                        "connection lost while the call ran; the server was reconnected, "
                        "but the call was not repeated because it may have already run"
                    ) from exc
                result = await self._call_once(server_name, original_name, arguments, session)
        except Exception as exc:
            logger.warning("MCP tool call failed for %s:%s: %s", server_name, original_name, exc)
            raise RuntimeError(f"MCP tool call failed: {exc}") from exc
        finally:
            self._in_flight[server_name].remove(call)

        content: list[str] = []
        if hasattr(result, "content") and result.content:
            for item in result.content:
                if hasattr(item, "text"):
                    content.append(item.text)
                else:
                    content.append(str(item))
        text = "\n".join(content)
        if getattr(result, "isError", False):  # the server says the call failed
            raise RuntimeError(text or f"MCP tool {original_name} returned an error")
        return text or "OK"

    async def _call_once(
        self, server_name: str, tool: str, arguments: dict[str, Any], session: ClientSession
    ) -> Any:
        """One attempt, bounded by the server's call timeout.

        The budget counts only time the server is not waiting on one of our callbacks (a person
        answering an elicitation, a model answering a sampling request).
        """
        timeout = self._call_timeouts.get(server_name, DEFAULT_CALL_TIMEOUT_SECONDS)
        tick = min(_TICK, timeout)
        used = 0.0
        task = asyncio.ensure_future(session.call_tool(tool, arguments))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=tick)
                if done:
                    return task.result()
                if not self._awaiting_reply.get(server_name):
                    used += tick
                if used >= timeout:
                    raise TimeoutError(f"timed out after {timeout}s")
        finally:
            if not task.done():
                task.cancel()

    async def _drop_if_unresponsive(self, server_name: str, session: ClientSession) -> None:
        """After a call timed out: keep the session if the server still answers, else drop it.

        A hung or dead server would otherwise stay in ``_clients`` and time out every call.
        The next call reconnects.
        """
        try:
            await asyncio.wait_for(session.send_ping(), _PING_TIMEOUT)
            return
        except Exception as exc:
            logger.warning(
                "MCP server %s did not answer a ping after a timeout (%s); dropping its session",
                server_name, exc,
            )
        async with self._reconnect_lock(server_name):
            if self._clients.get(server_name) is session:
                self._clients.pop(server_name, None)
                await self._stop_holder(server_name)

    async def cleanup(self) -> None:
        self._stop.set()
        await asyncio.gather(*self._holders.values(), return_exceptions=True)
        self._holders.clear()
        self._stop = asyncio.Event()
        await self._exit_stack.aclose()
        self._clients.clear()
        self._tools_cache.clear()
        self._initialized = False
        self._connection_attempts.clear()
        self._call_timeouts.clear()
        self._reconnect_failures.clear()
        self._awaiting_reply.clear()
        for name in self._registered:
            unregister_server(name)
        self._registered.clear()
