"""Defect hunt 2027-01-01, D10: a learned skill in daily use is not archived as unused."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

from weebot.application.agents.executor._prompt_builder import build_step_context
from weebot.application.services.skill_curator import SkillCurator
from weebot.application.skills.skill_registry import SkillRegistry


async def _answer(**_):
    return SimpleNamespace(content="ARCHIVE\nunused")


@pytest.mark.parametrize("trust, kept", [("trusted", True), ("candidate", False)])
async def test_only_a_skill_whose_uses_are_recorded_can_be_archived(
    tmp_path, monkeypatch, trust, kept
):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".weebot" / "skills"
    path = root / "my-skill" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: my-skill\ndescription: d\nmetadata:\n  trust: {trust}\n---\nbody", "utf-8")
    old = time.time() - 100 * 86400
    os.utime(path, (old, old))

    async def retrieve(*_, **__):
        return [
            SimpleNamespace(skill_name="my-skill", score=0.9, trust=trust, content_preview="body")
        ]

    used: list[str] = []
    prompt = await build_step_context(
        "tidy", skill_retriever=SimpleNamespace(retrieve=retrieve), skills_used=used
    )
    assert "my-skill" in prompt  # the step used it
    assert used == ([] if trust == "trusted" else ["my-skill"])  # only a candidate leaves a trace

    await SkillCurator(
        SkillRegistry(search_paths=[root]), SimpleNamespace(chat=_answer), cheap_model="m"
    ).run_curation()

    assert path.exists() is kept
