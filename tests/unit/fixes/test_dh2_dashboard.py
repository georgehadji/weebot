"""The dashboard shows recorded costs per day through the one cost query (D32)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from weebot.application.cqrs.handlers.active_queries import GetCostSummaryHandler
from weebot.application.cqrs.mediator import Mediator
from weebot.application.cqrs.queries import GetCostSummaryQuery
from weebot.infrastructure.event_store import AsyncEventStore
from weebot.infrastructure.persistence.in_memory_state_repo import InMemoryStateRepository
from weebot.interfaces.web.routers import dashboard, ops_router


async def _log(store, when, cost, model="a"):
    row = await store.log_event(
        "s", "llm_call_completed", {}, cost=cost, model=model, tokens_used=10
    )
    pool = await store._get_pool()
    async with pool.acquire_write() as conn:
        await conn.execute(
            "UPDATE events SET timestamp = datetime('now', ?) WHERE id = ?", (when, row)
        )


@pytest.fixture
def store(tmp_path):
    return AsyncEventStore(db_path=str(tmp_path / "events.db"))


async def test_the_window_is_split_by_day_in_order(store):
    await _log(store, "-0 days", 0.1)
    await _log(store, "-0 days", 0.2, model="b")
    await _log(store, "-3 days", 0.4)
    await _log(store, "-9 days", 9.0)
    window = await store.get_cost_window(24 * 7)
    days = list(window["by_day"])
    assert len(days) == 2 and days == sorted(days)
    assert [(round(d["cost"], 6), d["tokens"], d["calls"]) for d in window["by_day"].values()] == [
        (0.4, 10, 1),
        (0.3, 20, 2),
    ]
    assert round(window["total_cost"], 6) == 0.7
    assert round(sum(d["cost"] for d in window["by_day"].values()), 6) == 0.7


def _metrics(store, monkeypatch):
    mediator = Mediator()
    mediator.register_query_handler(GetCostSummaryQuery, GetCostSummaryHandler(store))
    monkeypatch.setattr(dashboard, "current_principal", AsyncMock(return_value="u"))
    app = FastAPI()
    app.state = SimpleNamespace()
    app.include_router(dashboard.router)
    app.dependency_overrides[dashboard.get_state_repo] = InMemoryStateRepository
    app.dependency_overrides[ops_router.get_mediator] = lambda: mediator
    return TestClient(app).get("/dashboard/metrics").json()


async def test_the_page_gets_one_bar_per_day_with_calls(store, monkeypatch):
    await _log(store, "-0 days", 0.1)
    await _log(store, "-3 days", 0.4)
    body = _metrics(store, monkeypatch)
    assert [(d["cost"], d["tokens"]) for d in body["daily_costs"]] == [(0.4, 10), (0.1, 10)]
    assert body["model_usage"] == [{"name": "a", "cost": 0.5, "usage": 2}]


def test_no_calls_means_no_days_and_no_unrecorded_numbers(store, monkeypatch):
    body = _metrics(store, monkeypatch)
    assert body["daily_costs"] == [] and body["total_cost"] == 0
    assert not {"requests_per_minute", "avg_response_time"} & set(body)
