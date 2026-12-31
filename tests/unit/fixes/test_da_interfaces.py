"""Defect audit 2026-12-31: MCP composites, the OpenAI-compatible API and the email gateway."""

from __future__ import annotations

import asyncio
import email
import json
import types
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from weebot.application.ports.event_bus_port import EventBusPort
from weebot.application.ports.idempotency_port import IdempotencyPort
from weebot.application.ports.state_repo_port import StateRepositoryPort
from weebot.application.ports.task_runner_port import TaskRunnerPort
from weebot.domain.models.composite_tool import CompositeToolSpec, SubToolCall
from weebot.domain.models.event import DoneEvent, ErrorEvent, SessionPresenceEvent
from weebot.domain.models.session import Session, SessionStatus
from weebot.domain.models.tool_result import ToolResult
from weebot.infrastructure.adapters.composite_tool_executor import CompositeToolExecutor
from weebot.infrastructure.persistence.idempotency_store import SQLiteIdempotencyStore
from weebot.interfaces.gateways.email import _sender_authenticated
from weebot.interfaces.web.routers import openai_compat
from weebot.interfaces.web.routers import sessions as sessions_routes
from weebot.mcp.composite_tools import DEFAULT_COMPOSITE_TOOLS


# -- MCP composites (DA-01, DA-14, DA-26) -----------------------------------


def _server(monkeypatch, search_output: str):
    from weebot.mcp.server import WeebotMCPServer
    from weebot.tools.python_tool import PythonExecuteTool
    from weebot.tools.web_search import WebSearchTool

    python = AsyncMock(return_value=ToolResult(output="ran"))
    monkeypatch.setattr(PythonExecuteTool, "execute", python)
    monkeypatch.setattr(
        WebSearchTool, "execute", AsyncMock(return_value=ToolResult(output=search_output))
    )
    return WeebotMCPServer(), python


def _workspace(monkeypatch, root):
    """The file editor only accepts paths inside its workspace."""
    from weebot.tools import file_editor

    real = file_editor.PathValidator
    monkeypatch.setattr(file_editor, "PathValidator", lambda: real(root))
    monkeypatch.setattr(file_editor, "WORKSPACE_ROOT", root)


def _call(server, name: str, args: dict):
    res = asyncio.run(server.mcp.call_tool(name, args))
    return res.isError, "\n".join(c.text for c in res.content)


def test_composite_templates_use_only_variables_that_get_substituted():
    """A variable is a captured output, or the whole value of the argument of the same name."""
    for spec in DEFAULT_COMPOSITE_TOOLS:
        captured: set[str] = set()
        for step in spec.sub_tools:
            assert step.tool_name not in ("bash", "python_execute")
            for key, value in step.arguments.items():
                if "${" in value:
                    assert value == "${" + key + "}" or value[2:-1] in captured, (spec.name, key)
            if step.capture_output_as:
                captured.add(step.capture_output_as)


@pytest.mark.parametrize(
    "arguments,runtime_args",
    [({"code": "print('${x}')"}, {}), ({"code": "pass"}, {"code": "caller text"})],
)
async def test_executor_refuses_to_put_text_into_code(arguments, runtime_args):
    first, code = AsyncMock(), AsyncMock()
    spec = CompositeToolSpec(
        name="demo",
        description="d",
        sub_tools=[
            SubToolCall(tool_name="a", arguments={}, capture_output_as="x"),
            SubToolCall(tool_name="python_execute", arguments=arguments),
        ],
    )

    result = await CompositeToolExecutor({"a": first, "python_execute": code}).execute(
        spec, runtime_args
    )

    assert not result.success
    first.assert_not_called()
    code.assert_not_called()


async def test_a_callers_value_is_passed_through_unchanged():
    edit = AsyncMock(return_value=ToolResult(output="ok"))
    spec = CompositeToolSpec(
        name="demo",
        description="d",
        sub_tools=[
            SubToolCall(tool_name="a", arguments={}, capture_output_as="x"),
            SubToolCall(tool_name="edit", arguments={"new_str": "${new_str}"}),
        ],
    )
    read = AsyncMock(return_value=ToolResult(output="captured"))

    await CompositeToolExecutor({"a": read, "edit": edit}).execute(spec, {"new_str": "${x}"})

    edit.assert_awaited_once_with(new_str="${x}")


def test_search_results_come_back_whole_and_reach_no_interpreter(monkeypatch):
    results = "\n".join(f"{i}. http://site{i}.test/ snippet" for i in range(20))
    server, python = _server(monkeypatch, results)

    is_error, text = _call(server, "research_and_summarize", {"query": "q"})

    assert not is_error
    assert "site19.test" in text
    python.assert_not_called()


def test_a_failed_composite_step_is_an_error_with_its_reason(monkeypatch, tmp_path):
    _workspace(monkeypatch, tmp_path)
    server, _ = _server(monkeypatch, "x")

    is_error, text = _call(
        server,
        "analyze_and_edit",
        {"path": str(tmp_path / "missing.py"), "old_str": "a", "new_str": "b"},
    )

    assert is_error
    assert "missing.py" in text


def test_a_successful_edit_is_applied(monkeypatch, tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("alpha\n", encoding="utf-8")
    _workspace(monkeypatch, tmp_path)
    server, _ = _server(monkeypatch, "x")

    is_error, text = _call(
        server, "analyze_and_edit", {"path": str(target), "old_str": "alpha", "new_str": "beta"}
    )

    assert not is_error, text
    assert target.read_text(encoding="utf-8") == "beta\n"


async def test_an_error_result_without_text_is_still_an_error():
    from mcp.types import CallToolResult

    handler = AsyncMock(return_value=CallToolResult(content=[], isError=True))
    spec = CompositeToolSpec(
        name="demo", description="d", sub_tools=[SubToolCall(tool_name="a", arguments={})]
    )

    assert not (await CompositeToolExecutor({"a": handler}).execute(spec)).success


# -- MCP resource and transport (DA-42, DA-27) ------------------------------


def test_state_resource_lists_a_real_session():
    from weebot.mcp.resources import build_state_json

    class Repo:
        async def list_sessions(self, **kw):
            return [] if kw.get("offset") else [Session(id="s1", user_id="u", agent_id="a")]

    data = json.loads(build_state_json(Repo()))

    assert data["status"] != "error", data
    assert data["sessions"][0]["session_id"] == "s1", data


async def test_remote_sse_accepts_its_own_host():
    from weebot.mcp.server import WeebotMCPServer

    server = WeebotMCPServer(api_key="k")
    server.mcp.run_sse_async = AsyncMock()  # nothing is bound
    await server.run_sse(host="0.0.0.0", port=8765)  # noqa: S104
    client = TestClient(server.mcp.sse_app(), base_url="http://192.168.1.20:8765")
    url = "/messages/?session_id=" + "0" * 32

    assert client.post(url, json={}, headers={"Authorization": "Bearer k"}).status_code != 421
    assert client.post(url, json={}).status_code == 401


# -- OpenAI-compatible API (DA-24, DA-25) -----------------------------------


class _Repo:
    def __init__(self):
        self.sessions: dict[str, Session] = {}

    async def load_session(self, i):
        return self.sessions.get(i)

    async def create_session(self, s):
        return self.sessions.setdefault(s.id, s) is s

    async def save_session(self, s):
        self.sessions[s.id] = s

    async def save_session_if_unchanged(self, s, _):
        self.sessions[s.id] = s
        return True


class _Bus:
    def __init__(self):
        self.handlers, self.seen = [], []

    def subscribe(self, h):
        self.handlers.append(h)

    def unsubscribe(self, h):
        self.handlers.remove(h)

    async def publish(self, e):
        self.seen.append(e)
        for h in list(self.handlers):
            await h(e)


def _api(tmp_path, monkeypatch):
    monkeypatch.setenv("WEEBOT_API_KEY", "k")
    repo, bus = _Repo(), _Bus()
    ports = {
        StateRepositoryPort: repo,
        EventBusPort: bus,
        IdempotencyPort: SQLiteIdempotencyStore(str(tmp_path / "i.db")),
    }
    app = FastAPI()
    app.state.container = types.SimpleNamespace(get=ports.__getitem__)
    app.include_router(openai_compat.router)
    calls: list[str] = []

    async def fake_dispatch(request, session, text, state_repo, **kw):
        calls.append(text)
        running = session.model_copy(update={"status": SessionStatus.RUNNING})
        await state_repo.save_session(running)
        return types.SimpleNamespace(session=running, verb="start")

    monkeypatch.setattr(sessions_routes, "_dispatch_input", fake_dispatch)
    monkeypatch.setattr(openai_compat, "_persona_ids", lambda: [])
    http = TestClient(app, headers={"Authorization": "Bearer k"})
    return http, repo, bus, calls


def test_a_retried_run_with_a_session_id_dispatches_once(tmp_path, monkeypatch):
    http, _, _, calls = _api(tmp_path, monkeypatch)
    body = {"input": "send the invoice", "session_id": "job-1"}
    headers = {"Idempotency-Key": "abc"}

    first = http.post("/v1/runs", json=body, headers=headers)
    again = http.post("/v1/runs", json=body, headers=headers)

    assert first.status_code == again.status_code == 200
    assert first.json()["id"] == again.json()["id"] == "job-1"
    assert calls == ["send the invoice"]


def test_stopping_a_run_publishes_the_presence_that_ends_its_streams(tmp_path, monkeypatch):
    http, repo, bus, _ = _api(tmp_path, monkeypatch)
    http.post("/v1/runs", json={"input": "x", "session_id": "r1"})

    async def cancel(run_id):
        session = await repo.load_session(run_id)
        await repo.save_session(session.model_copy(update={"status": SessionStatus.CANCELLED}))

    ports = {EventBusPort: bus, TaskRunnerPort: types.SimpleNamespace(cancel_session=cancel)}
    ports[StateRepositoryPort] = repo
    http.app.state.container = types.SimpleNamespace(get=ports.__getitem__)

    assert http.post("/v1/runs/r1/stop").status_code == 200
    assert [(e.about_session_id, e.status) for e in bus.seen] == [("r1", "cancelled")]


async def test_a_cancelled_presence_ends_the_tap():
    bus = _Bus()
    tap = openai_compat._Tap(bus, "s1")
    await bus.publish(SessionPresenceEvent(about_session_id="s1", status="running"))
    await bus.publish(SessionPresenceEvent(about_session_id="other", status="failed"))
    await bus.publish(SessionPresenceEvent(about_session_id="s1", status="cancelled"))

    events = await asyncio.wait_for(_drain(tap), 3)

    assert [type(e) for e in events] == [ErrorEvent, DoneEvent]
    assert events[1].status == "failed"


async def _drain(tap):
    return [e async for e in tap.events()]


async def test_a_crashed_run_ends_the_reply():
    """Real TaskRunner and a flow that raises: no terminal event of its own."""
    from weebot.application.services.task_runner import TaskRunner

    class BoomFlow:
        _event_bus = None

        async def run(self, prompt):
            yield ErrorEvent(session_id="s1", error="no LLM key")
            raise RuntimeError("provider down")

        async def teardown(self):
            pass

    bus = _Bus()
    runner = TaskRunner(state_repo=_Repo(), event_bus=bus, max_session_retries=0)
    tap = openai_compat._Tap(bus, "s1")
    session = Session(id="s1", user_id="u", agent_id="a", context={"last_prompt": "hi"})
    await runner.start_session(session, lambda s: BoomFlow())

    events = await asyncio.wait_for(_drain(tap), 3)

    assert isinstance(events[-1], DoneEvent) and events[-1].status == "failed"


# -- email sender authentication (DA-19) ------------------------------------


def _authenticated(results: str) -> bool:
    raw = f"Authentication-Results: mx.google.com; {results}\r\nFrom: boss@good.com\r\n\r\nhi"
    return _sender_authenticated(
        email.message_from_string(raw), "boss@good.com", frozenset({"mx.google.com"})
    )


@pytest.mark.parametrize(
    "results",
    [
        "dkim=pass header.i=@good.com header.s=s header.b=a",
        "dkim=pass header.i=news@good.com header.s=s",
        "dkim=pass header.i=@mail.good.com header.d=mail.good.com",
        "dkim=pass (2048-bit key; unprotected) header.d=good.com",
        "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=good.com",
    ],
)
def test_an_aligned_pass_authenticates(results):
    assert _authenticated(results)


@pytest.mark.parametrize(
    "results",
    [
        "dkim=pass header.i=good.com@other.test header.s=s",
        'dkim=pass header.i="good.com"@other.test',
        "dkim=pass header.d=good.com; dmarc=fail header.from=good.com",
        "dmarc=pass header.from=good.com.other.test",
        "spf=pass smtp.mailfrom=dkim=pass.header.d=good.com@other.test",
        'spf=pass smtp.mailfrom="x; dmarc=pass header.from=good.com"@other.test',
    ],
)
def test_anything_else_does_not_authenticate(results):
    assert not _authenticated(results)
