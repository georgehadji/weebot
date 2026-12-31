"""Turn ids, dashboard, reports, stores: D2, D15, D32-D41 of the December 2026 defect hunt."""

from __future__ import annotations

import importlib
from types import SimpleNamespace as NS
import pytest

pytestmark = pytest.mark.asyncio


async def test_d2_turn_ids_differ_per_run_of_a_step():
    from weebot.application.agents.executor._tool_executor import ToolExecutor
    from weebot.application.models.tool_collection import ToolCollection

    ex = ToolExecutor(tools=ToolCollection())
    ex.set_step_context("step-1", "s")
    a = ex._current_turn_id
    ex.set_step_context("step-1", "s")
    assert ex._current_turn_id != a


async def test_d15_backs_off(monkeypatch):
    import imaplib
    from weebot.interfaces.gateways.email import EmailAdapter

    def boom(*a, **k):
        raise OSError("server down")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", boom)
    a = EmailAdapter.__new__(EmailAdapter)
    a._imap_user = a._imap_password = "x"
    a._imap_server = "h"
    a._trusted_authserv_ids = ()
    with pytest.raises(OSError):
        await a.receive_messages()


async def test_d32_no_invented_numbers(monkeypatch):
    from weebot.interfaces.web.routers import dashboard as d

    async def none(*a, **k):
        return []

    async def who(*a):
        return "u"

    monkeypatch.setattr(d, "all_sessions", none)
    monkeypatch.setattr(d, "current_principal", who)

    class C:
        def get(self, k):
            raise KeyError(k)

    r = await d.get_dashboard_metrics(NS(app=NS(state=NS(container=C()))), None)
    assert r.total_cost == 0 and r.total_tokens == 0 and r.model_usage == []


async def test_d37_self_knowledge(monkeypatch, tmp_path):
    m = importlib.import_module("weebot.interfaces.web.routers.behavior_router")
    monkeypatch.setattr(m.SelfKnowledgeGenerator, "get_content", lambda s: "x")
    assert (await m.get_self_knowledge())["content"] == "x"


async def test_d38_behavior_health(monkeypatch, tmp_path):
    from click.testing import CliRunner
    from weebot.interfaces.cli import behavior_commands as b

    r = CliRunner().invoke(b.doctor, [])
    assert not isinstance(r.exception, AttributeError), repr(r.exception)


async def test_d39_pg_edge():
    from contextlib import asynccontextmanager
    from weebot.domain.models.knowledge_graph import KnowledgeEdge
    from weebot.infrastructure.persistence.postgresql import knowledge_graph as k

    cls = next(
        v
        for v in vars(k).values()
        if isinstance(v, type) and hasattr(v, "add_edge") and v.__module__ == k.__name__
    )

    class Conn:
        async def fetchrow(self, sql, *a):
            return (
                {
                    "source_id": a[0],
                    "target_id": a[1],
                    "relation": a[2],
                    "properties": a[3],
                    "id": "a",
                    "label": "l",
                    "name": "n",
                    "version": 1,
                    "updated_at": __import__("datetime").datetime.now(),
                }
                if len(a) > 1
                else {
                    "id": "a",
                    "properties": {"k": 1},
                    "label": "l",
                    "name": "n",
                    "version": 1,
                    "updated_at": __import__("datetime").datetime.now(),
                }
            )

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield Conn()

    a = cls.__new__(cls)

    async def pool():
        return Pool()

    a._pool = pool
    e = await a.add_edge(
        KnowledgeEdge(source_id="a", target_id="b", relation="r", confidence=0.4, evidence="why")
    )
    assert (e.source_id, e.confidence, e.evidence) == ("a", 0.4, "why")
    assert (await a.snapshot("a")).new_properties == {"k": 1}


async def test_d41_summarize_handler():
    from weebot.application.cqrs.commands import SummarizeCommand
    from weebot.application.cqrs.handlers.summarize_handler import SummarizeHandler

    class L:
        async def chat(self, **k):
            return NS(content="done it", tool_calls=None, usage=None, model="m")

    r = await SummarizeHandler(L()).handle(SummarizeCommand(session_id="s"))
    assert r.success, r.error
