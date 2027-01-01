"""Defect hunt 2027-01-01, D3, D7-D9: memory writes, workflow memory, SVG output."""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from weebot.application.services.workflow_memory import AgentWorkflowMemory, WorkflowTemplate
from weebot.infrastructure.persistence.filesystem_memory import FileSystemMemoryAdapter
from weebot.tools.image_gen_tool import ImageGenTool
from weebot.tools.persistent_memory import PersistentMemoryTool

# -- D3 -----------------------------------------------------------------------


def _memory_tool(memory) -> PersistentMemoryTool:
    tool = PersistentMemoryTool(memory=memory)

    async def no_salience(*_):
        return None

    object.__setattr__(tool, "_track_salience", no_salience)
    return tool


async def test_memory_entries_added_together_are_all_kept(tmp_path):
    tool = _memory_tool(FileSystemMemoryAdapter(tmp_path))

    results = await asyncio.gather(
        *(tool.execute(action="add", file="user", entry=f"fact {i}") for i in range(8))
    )

    assert not any(r.is_error for r in results)
    saved = await FileSystemMemoryAdapter(tmp_path).read_entries("user")
    assert sorted(saved) == [f"fact {i}" for i in range(8)]


async def test_two_tools_on_one_memory_keep_each_others_entries(tmp_path):
    memory = FileSystemMemoryAdapter(tmp_path)
    one, two = _memory_tool(memory), _memory_tool(memory)

    await asyncio.gather(
        one.execute(action="add", entry="from one"), two.execute(action="add", entry="from two")
    )

    saved = await FileSystemMemoryAdapter(tmp_path).read_entries("agent")
    assert sorted(saved) == ["from one", "from two"]


def test_one_memory_serves_more_than_one_event_loop(tmp_path):
    """The CLI runs several ``asyncio.run`` calls on one container."""
    tool = _memory_tool(FileSystemMemoryAdapter(tmp_path))

    async def add(prefix):
        calls = (tool.execute(action="add", entry=f"{prefix}{i}") for i in range(3))
        return await asyncio.gather(*calls)

    results = asyncio.run(add("a")) + asyncio.run(add("b"))

    assert not any(r.is_error for r in results)
    saved = asyncio.run(FileSystemMemoryAdapter(tmp_path).read_entries("agent"))
    assert sorted(saved) == ["a0", "a1", "a2", "b0", "b1", "b2"]


async def test_mixed_edits_made_together_are_all_kept(tmp_path):
    memory = FileSystemMemoryAdapter(tmp_path)
    await memory.write_entries("agent", ["old", "gone"])
    tool = _memory_tool(memory)

    await asyncio.gather(
        tool.execute(action="replace", match="old", entry="new"),
        tool.execute(action="remove", match="gone"),
        tool.execute(action="add", entry="added"),
    )

    assert await memory.read_entries("agent") == ["new", "added"]


# -- D7 -----------------------------------------------------------------------


async def test_merging_workflows_keeps_the_success_rate_a_rate():
    awm = AgentWorkflowMemory(llm=None)
    for _ in range(4):
        await awm.store(
            WorkflowTemplate("build marketing website", ["scaffold", "style"], success_rate=1.0)
        )

    (template,) = awm.get_all()
    assert template.success_rate == pytest.approx(1.0)


async def test_merging_workflows_averages_the_success_rate():
    awm = AgentWorkflowMemory(llm=None)
    await awm.store(WorkflowTemplate("build marketing website", ["a", "b"], success_rate=1.0))
    await awm.store(WorkflowTemplate("build marketing website", ["a", "b"], success_rate=0.5))
    assert awm.get_all()[0].success_rate == pytest.approx(0.75)
    await awm.store(WorkflowTemplate("build marketing website", ["a", "b"], success_rate=0.75))
    assert awm.get_all()[0].success_rate == pytest.approx(0.75)


def test_a_stored_rate_above_one_is_repaired_on_load():
    stored = WorkflowTemplate("t", ["a", "b"], success_rate=2.5).to_dict()
    assert WorkflowTemplate.from_dict(stored).success_rate == 1.0
    assert WorkflowTemplate.from_dict({**stored, "success_rate": 0.5}).success_rate == 0.5


# -- D8 and D9 ----------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("weebot.core.output_path._PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("REPLICATE_API_TOKEN", raising=False)
    return tmp_path


@pytest.mark.parametrize(
    "params",
    [
        {"kind": "hero", "title": "Salt & Pepper"},
        {"kind": "hero", "title": "a < b"},
        {"kind": "svg", "prompt": "a cat & a mouse"},
        {"kind": "svg", "title": "t", "prompt": "logo", "primary_color": '"red"'},
    ],
)
async def test_a_template_image_is_valid_svg(workspace, params):
    target = workspace / "Output" / "images" / "x.svg"

    result = await ImageGenTool().execute(output_path=str(target), **params)

    assert not result.is_error, result.error
    ET.fromstring(target.read_text(encoding="utf-8"))


async def test_the_placeholder_image_is_written_to_a_new_folder(workspace):
    target = workspace / "Output" / "new" / "photo.png"

    result = await ImageGenTool().execute(
        kind="openrouter", prompt="a red barn", output_path=str(target)
    )

    assert not result.is_error and result.data["is_placeholder"]
    assert Path(result.data["path"]).exists()
