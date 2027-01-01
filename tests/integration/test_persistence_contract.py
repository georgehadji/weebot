"""One contract per persistence port, run against each backend (D39).

The PostgreSQL runs need a test database: set ``WEEBOT_PG_DSN`` and use ``-m external``.
"""

from __future__ import annotations

import os
import uuid

import pytest

from weebot.domain.models.commitment import Commitment
from weebot.domain.models.event import MessageEvent
from weebot.domain.models.knowledge_graph import KnowledgeEdge, KnowledgeNode
from weebot.domain.models.session import Session
from weebot.domain.models.session_constraint import SessionConstraint

BACKENDS = [
    "sqlite",
    pytest.param(
        "postgresql",
        marks=[
            pytest.mark.external,
            pytest.mark.skipif(not os.environ.get("WEEBOT_PG_DSN"), reason="no WEEBOT_PG_DSN"),
        ],
    ),
]


@pytest.fixture
def uid():
    """A prefix that keeps the rows of one test apart in a shared database."""
    return uuid.uuid4().hex[:12]


@pytest.mark.parametrize("backend", BACKENDS)
class TestStateRepositoryContract:
    @pytest.fixture
    async def repo(self, backend, tmp_path):
        if backend == "sqlite":
            from weebot.infrastructure.persistence.sqlite_state_repo import SQLiteStateRepository

            repo = SQLiteStateRepository(db_path=str(tmp_path / "s.db"))
            yield repo
            await repo.close()
        else:
            from weebot.infrastructure.persistence.postgresql.state_repo import (
                PostgreSQLStateRepository,
            )

            yield PostgreSQLStateRepository()

    async def _save(self, repo, sid, user_id, text):
        session = Session(id=sid, user_id=user_id, agent_id="a", title=text)
        await repo.save_session(session.add_event(MessageEvent(role="user", message=text)))

    async def test_a_session_round_trips(self, repo, uid):
        await self._save(repo, uid, "u", "hello")
        loaded = await repo.load_session(uid)
        assert (loaded.user_id, loaded.title, loaded.events[0].message) == ("u", "hello", "hello")
        await repo.delete_session(uid)
        assert await repo.load_session(uid) is None

    async def test_a_nul_character_does_not_stop_a_save(self, repo, uid):
        await self._save(repo, uid, "u", "a\0b")
        loaded = await repo.load_session(uid)
        assert loaded.events[0].message.replace("\0", "") == "ab"
        await repo.delete_session(uid)

    async def test_search_keeps_to_one_user(self, repo, uid):
        word = f"otter{uid}"
        owners = {f"{uid}{i}": "bob" for i in range(5)} | {f"{uid}a": "alice", f"{uid}n": ""}
        for sid, user in owners.items():
            await self._save(repo, sid, user, word)
        found = await repo.search_sessions(word, limit=2, user_id="alice")
        assert {r["session_id"] for r in found} == {f"{uid}a", f"{uid}n"}
        assert all(0 <= r["score"] <= 1 for r in found)
        assert len(await repo.search_sessions(word, limit=20)) == len(owners)
        for sid in owners:
            await repo.delete_session(sid)

    async def test_a_delete_takes_what_the_session_recorded(self, repo, uid):
        await self._save(repo, uid, "u", "hello")
        await repo.save_session_constraint(uid, SessionConstraint(text="no emails"))
        await repo.save_commitment(Commitment(uid, "I will report", "", source_session_id=uid))
        await repo.delete_session(uid)
        assert await repo.list_active_session_constraints(uid) == []
        assert uid not in {c.source_session_id for c in await repo.list_commitments()}


@pytest.mark.parametrize("backend", BACKENDS)
class TestKnowledgeGraphContract:
    @pytest.fixture
    def graph(self, backend, tmp_path):
        if backend == "sqlite":
            from weebot.infrastructure.persistence.sqlite_knowledge_graph import (
                SQLiteKnowledgeGraph,
            )

            return SQLiteKnowledgeGraph(db_path=str(tmp_path / "kg.db"))
        from weebot.infrastructure.persistence.postgresql.knowledge_graph import (
            PostgreSQLKnowledgeGraph,
        )

        return PostgreSQLKnowledgeGraph()

    async def _pair(self, graph, uid):
        for name in ("a", "b"):
            await graph.upsert_node(
                KnowledgeNode(
                    id=uid + name,
                    label="fact",
                    name=uid + name,
                    properties={"k": name},
                    source_session_id=uid,
                )
            )

    async def test_nodes_round_trip_and_count_versions(self, graph, uid):
        await self._pair(graph, uid)
        # KnowledgeGraphService merges the properties before it saves.
        both = {"k": "a", "x": "1"}
        merged = await graph.upsert_node(
            KnowledgeNode(id=uid + "a", label="fact", name=uid + "a", properties=both)
        )
        assert merged.properties == both and merged.version == 2
        assert (await graph.get_node(uid + "a")).properties == merged.properties
        assert (await graph.snapshot(uid + "a")).new_properties == merged.properties
        assert await graph.get_node(uid + "missing") is None
        assert await graph.delete_by_session_id(uid) >= 1
        assert await graph.get_node(uid + "b") is None

    async def test_an_edge_keeps_its_evidence_and_is_saved_once(self, graph, uid):
        await self._pair(graph, uid)
        edge = KnowledgeEdge(source_id=uid + "a", target_id=uid + "b", relation="uses")
        await graph.add_edge(edge)
        stored = await graph.add_edge(edge.model_copy(update={"confidence": 0.4, "evidence": "w"}))
        assert (stored.confidence, stored.evidence) == (0.4, "w")
        around = await graph.get_neighbors(uid + "a")
        assert [e["relation"] for e in around["edges"]] == ["uses"]
        assert uid + "b" in {n["id"] for n in around["nodes"]}
        await graph.delete_by_session_id(uid)
