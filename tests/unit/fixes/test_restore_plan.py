"""Restore decides before it deletes, and a rewind compares exact times (wave 1, section A)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from weebot.application.use_cases.rewind_session import RewindSession
from weebot.domain.models.event import MessageEvent, StepEvent
from weebot.domain.models.pending_gate import pending_gate
from weebot.domain.models.session import Session, SessionStatus
from weebot.domain.models.workspace_checkpoint import RestorePlan, plan_restore
from weebot.infrastructure.checkpoints import shadow_git
from weebot.infrastructure.checkpoints.shadow_git import ShadowGitCheckpointAdapter
from weebot.infrastructure.persistence.in_memory_state_repo import InMemoryStateRepository


@pytest.mark.parametrize(
    ("changes", "unsaved", "undeletable", "plan"),
    [
        ([], (), (), RestorePlan()),
        ([("A", "new")], (), (), RestorePlan(delete=("new",))),
        ([("M", "a"), ("D", "b"), ("T", "c")], (), (), RestorePlan(write=("a", "b", "c"))),
        ([("A", "new"), ("M", "a")], ("new", "a"), (), RestorePlan(untouched=("new", "a"))),
        ([("A", "repo"), ("A", "x")], (), ("repo",), RestorePlan((), ("x",), ("repo",))),
        ([("M", "was_a_file")], (), ("was_a_file",), RestorePlan(write=("was_a_file",))),
    ],
)
def test_plan_restore(changes, unsaved, undeletable, plan):
    assert plan_restore(changes, unsaved=unsaved, undeletable=undeletable) == plan


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "a.txt").write_bytes(b"one\n")
    return root


@pytest.fixture
def cp(tmp_path):
    return ShadowGitCheckpointAdapter(tmp_path / "cp")


async def _snap(cp, ws, turn):
    return await cp.snapshot(session_id="s", turn_id=turn, root=ws, reason="r")


@pytest.mark.asyncio
async def test_a_restore_names_the_folder_it_left(cp, ws):
    ref = await _snap(cp, ws, "t1")
    nested = ws / "repo"
    nested.mkdir()
    (nested / "w.txt").write_text("w")
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    for args in (("init", "-q"), ("add", "."), (*identity, "commit", "-qm", "x")):
        subprocess.run(["git", *args], cwd=nested, check=True)
    (ws / "new.txt").write_text("n")
    report = await cp.restore(ref)
    assert report.removed == ("new.txt",) and (nested / "w.txt").exists()
    assert [p.rstrip("/") for p in report.untouched] == ["repo"]


@pytest.mark.asyncio
async def test_a_turn_is_found_by_its_exact_time(cp, ws, monkeypatch):
    """Three turns inside one second: whole seconds could not tell them apart."""
    clock = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock

    monkeypatch.setattr(shadow_git, "datetime", Clock)
    events = []
    for n in range(1, 4):
        clock += timedelta(milliseconds=100)
        events.append(MessageEvent(role="user", message=f"turn {n}", timestamp=clock))
        clock += timedelta(milliseconds=100)
        assert await _snap(cp, ws, f"t{n}")
        (ws / "a.txt").write_bytes(f"after {n}\n".encode())
    repo = InMemoryStateRepository()
    await repo.save_session(Session(id="s", status=SessionStatus.COMPLETED, events=events))
    await RewindSession(state_repo=repo, checkpoints=cp).rewind("s", 1)
    assert (ws / "a.txt").read_bytes() == b"after 2\n"


@pytest.mark.asyncio
async def test_a_turn_that_changed_nothing_moves_only_the_time(cp, ws):
    first = await _snap(cp, ws, "t1")
    now = datetime.now(UTC)
    assert await _snap(cp, ws, "t2") is None
    (again,) = await cp.list("s")
    assert first.created_at <= now <= again.created_at
    assert again.model_copy(update={"created_at": first.created_at}) == first


def test_a_checkpoint_without_the_time_counts_as_the_end_of_its_second():
    second = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)
    stamp = str(int(second.timestamp()))
    assert second < shadow_git._taken_at({}, stamp) < second + timedelta(seconds=1)
    exact = second.replace(microsecond=123_456)
    assert shadow_git._taken_at({"at": exact.isoformat()}, stamp) == exact


def test_rewound_to_drops_the_question_with_the_turn():
    events = [
        MessageEvent(role="user", message="hi"),
        MessageEvent(role="user", message="do it"),
        StepEvent(step_id="1", description="d", status="running"),
    ]
    session = Session(id="s", status=SessionStatus.WAITING, events=events).with_pending_gate(
        "tool_approval", _tool_approval_pending={"fingerprint": "abc"}, kept="yes"
    )
    back = session.rewound_to(events[:1])
    assert pending_gate(back.context.extra) is None
    assert back.context.extra == {"kept": "yes"} and back.status is SessionStatus.CANCELLED
    assert session.context.extra["_tool_approval_pending"]  # the original is not changed
    assert session.rewound_to(events).status is SessionStatus.WAITING
