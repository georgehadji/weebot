"""Trigger tests for the defect hunt: each asserts the CORRECT behaviour, so a failure is the defect."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from weebot.application.agents.planner import PlannerAgent
from weebot.core import output_path as op
from weebot.domain.models.event import PlanEvent
from weebot.domain.models.plan import Plan, PlanStatus, Step, StepStatus


# ── D1: output_path resolves a relative path against the process CWD ─────────────────────────
def test_d1_a_relative_output_path_is_under_the_project_root_whatever_the_cwd(monkeypatch):
    root = op._PROJECT_ROOT
    monkeypatch.chdir(root / "weebot")  # any subdirectory of the project
    got = Path(op.output_path("Output/deps/file.txt"))
    assert got == root / "Output" / "deps" / "file.txt"


# ── D2: a replacement that reuses the failed step's id is dropped by Plan.merge ───────────────
class _Llm:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    async def chat(self, *args, **kwargs):
        return SimpleNamespace(content=json.dumps(self._payload), usage=None, tool_calls=None)


@pytest.mark.asyncio
async def test_d2_the_rewritten_step_that_reuses_the_failed_steps_id_survives_the_update():
    plan = Plan(
        title="t",
        steps=[
            Step(id="s1", description="Install dependencies", status=StepStatus.COMPLETED),
            Step(id="s2", description="Run the build with tool A", status=StepStatus.FAILED,
                 result="tool A is not installed"),
            Step(id="s3", description="Publish the artefact", status=StepStatus.PENDING),
        ],
    )
    revised = {
        "title": "t",
        "steps": [
            {"id": "s1", "description": "Install dependencies", "status": "completed"},
            # The planner sees the old ids in the plan it is given and rewrites s2 in place.
            {"id": "s2", "description": "Run the build with tool B instead", "status": "pending"},
            {"id": "s3", "description": "Publish the artefact", "status": "pending"},
        ],
    }
    planner = PlannerAgent(llm=_Llm(revised), model="x/y")
    events = [e async for e in planner.update_plan(plan, plan.steps[1], failure_context="boom")]
    updated = [e for e in events if isinstance(e, PlanEvent) and e.status == PlanStatus.UPDATED]
    assert updated, [type(e).__name__ for e in events]
    merged = Plan.model_validate(updated[-1].plan)
    assert any("tool B" in s.description for s in merged.steps), [
        (s.id, s.description, s.status.value) for s in merged.steps
    ]


# ── Attempts to break the D2 fix ─────────────────────────────────────────────────────────────
def _plan(*steps: Step) -> Plan:
    return Plan(title="t", steps=list(steps))


def test_d2_a_re_added_done_step_with_the_same_id_and_text_is_still_dropped():
    old = _plan(Step(id="s1", description="Install dependencies", status=StepStatus.COMPLETED))
    new = _plan(Step(id="s1", description="Install dependencies"))
    assert [s.id for s in old.merge(new).steps] == ["s1"]


def test_d2_two_rewrites_that_reuse_one_done_id_get_distinct_ids():
    old = _plan(Step(id="s2", description="Run build with A", status=StepStatus.FAILED))
    new = _plan(Step(id="s2", description="Run build with B"), Step(id="s2", description="Run lint"))
    ids = [s.id for s in old.merge(new).steps]
    assert len(ids) == 3 and len(set(ids)) == 3


def test_d2_a_step_with_a_fresh_id_keeps_its_id():
    old = _plan(Step(id="s1", description="A", status=StepStatus.COMPLETED))
    new = _plan(Step(id="s9", description="B"))
    assert [s.id for s in old.merge(new).steps] == ["s1", "s9"]


def test_d1_an_absolute_path_inside_the_root_and_one_outside_behave_as_before(monkeypatch, tmp_path):
    root = op._PROJECT_ROOT
    monkeypatch.chdir(tmp_path)
    inside = str(root / "Output" / "a.txt")
    assert Path(op.output_path(inside)) == Path(inside)
    with pytest.raises(ValueError):
        op.output_path(str(tmp_path / "x.txt"))
    with pytest.raises(ValueError):
        op.output_path("Output/../../x.txt")
    # and from an unrelated cwd a relative path still lands under the root
    assert Path(op.output_path("Output/a.txt")) == root / "Output" / "a.txt"
