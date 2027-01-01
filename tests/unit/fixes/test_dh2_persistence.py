"""Persistence rules every backend shares (D22, D25, D26 of the December 2026 defect hunt)."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from weebot.domain.models.event import MessageEvent
from weebot.domain.models.session import Session
from weebot.infrastructure.persistence._session_tables import SESSION_OWNED
from weebot.infrastructure.persistence.postgresql import _role_stores, connection, state_repo
from weebot.infrastructure.persistence.sqlite_state_repo import SQLiteStateRepository

# Tables with a session column that a delete does not clear through SESSION_OWNED.
NOT_OWNED = {
    "behavioral_rules",  # a learned rule outlives the session it came from
    "event_fts",  # cleared by clear_session_events
    "event_fts_trigram",
    "fts_watermark",
    "session_events",  # PostgreSQL: ON DELETE CASCADE
}


@pytest.fixture
async def repo(tmp_path):
    repo = SQLiteStateRepository(db_path=str(tmp_path / "s.db"))
    yield repo
    await repo.close()


async def _save(repo, sid, user_id):
    session = Session(id=sid, user_id=user_id, agent_id="a")
    await repo.save_session(session.add_event(MessageEvent(role="user", message="find otters")))


async def _search(repo, limit):
    from weebot.interfaces.web.routers import sessions as router

    with patch("weebot.interfaces.web.auth._resolve_user", AsyncMock(return_value="alice")):
        out = await router.search_sessions(
            q="otters", limit=limit, http_request=SimpleNamespace(), state_repo=repo
        )
    return {r["session_id"] for r in out["results"]}


async def test_other_users_matches_do_not_shorten_a_page(repo, monkeypatch):
    monkeypatch.setenv("WEEBOT_ENFORCE_SESSION_OWNERSHIP", "true")
    for i in range(105):
        await _save(repo, f"bob{i}", "bob")
    for i in range(3):
        await _save(repo, f"alice{i}", "alice")
    assert await _search(repo, 3) == {"alice0", "alice1", "alice2"}


async def test_sessions_without_a_user_stay_visible(repo, monkeypatch):
    for sid, user in (("mine", "alice"), ("nobodys", ""), ("bobs", "bob")):
        await _save(repo, sid, user)
    monkeypatch.setenv("WEEBOT_ENFORCE_SESSION_OWNERSHIP", "true")
    assert await _search(repo, 10) == {"mine", "nobodys"}
    monkeypatch.setenv("WEEBOT_ENFORCE_SESSION_OWNERSHIP", "false")
    assert await _search(repo, 10) == {"mine", "nobodys", "bobs"}


def _check_owned(columns: dict[str, set[str]]) -> None:
    with_session = {t for t, cs in columns.items() if any(c.endswith("session_id") for c in cs)}
    assert with_session - {t for t, _ in SESSION_OWNED} - NOT_OWNED == set()
    for table, column in SESSION_OWNED:
        assert column in columns[table], table


async def test_every_sqlite_table_with_a_session_is_listed(repo):
    pool = await repo._get_pool()
    rows = await pool.execute_read("SELECT name FROM sqlite_master WHERE type = 'table'")
    columns = {}
    for (name,) in rows:
        info = await pool.execute_read(f"PRAGMA table_info({name})")
        columns[name] = {c[1] for c in info}
    _check_owned(columns)


def test_every_postgresql_table_with_a_session_is_listed():
    schema = state_repo._SCHEMA + _role_stores.ROLE_SCHEMA
    tables = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", schema, re.S)
    _check_owned({name: set(re.findall(r"\b(\w*session_id) TEXT", body)) for name, body in tables})


def test_nul_characters_do_not_reach_postgresql():
    value = {"a\0": ["b\0c", ("d\0",)], "n": 1}
    assert json.loads(connection._encode_json(value)) == {"a": ["bc", ["d"]], "n": 1}
    # A backslash followed by "u0000" is text, not a NUL: it stays.
    assert json.loads(connection._encode_json({"s": "\\u0000"})) == {"s": "\\u0000"}
    assert "\0" not in state_repo._search_text(Session(id="s", title="a\0b"))
