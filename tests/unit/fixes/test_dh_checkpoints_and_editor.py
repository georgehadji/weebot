"""Checkpoints, rewind and file_editor: defects D1-D9 of the December 2026 defect hunt."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import os
from datetime import UTC, datetime, timedelta
import pytest
from weebot.tools.file_editor import StrReplaceEditorTool
from weebot.application.services.patch_matching import apply_patch
from weebot.infrastructure.checkpoints.shadow_git import ShadowGitCheckpointAdapter
from weebot.application.use_cases.rewind_session import RewindSession
from weebot.domain.models.event import MessageEvent
from weebot.domain.models.session import Session, SessionStatus
from weebot.infrastructure.persistence.in_memory_state_repo import InMemoryStateRepository

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ws(tmp_path):
    r = tmp_path / "ws"
    r.mkdir()
    (r / "a.txt").write_bytes(b"one\n")
    return r


@pytest.fixture
def cp(tmp_path):
    return ShadowGitCheckpointAdapter(tmp_path / "cp")


def _ed():
    return StrReplaceEditorTool()


async def test_insert_after_last_line_without_newline(ws):
    f = ws / "x.txt"
    f.write_bytes(b"alpha")
    _ed()._insert(f, 1, "beta")
    assert f.read_text().splitlines() == ["alpha", "beta"], f.read_bytes()


async def test_edit_keeps_lf(ws):
    f = ws / "x.sh"
    f.write_bytes(b"#!/bin/sh\necho a\necho b\n")
    _ed()._str_replace(f, "echo a", "echo c")
    assert f.read_bytes() == b"#!/bin/sh\necho c\necho b\n"


async def test_edit_keeps_crlf(ws):
    f = ws / "x.bat"
    f.write_bytes(b"echo a\r\necho b\r\n")
    _ed()._str_replace(f, "echo a", "echo c")
    assert f.read_bytes() == b"echo c\r\necho b\r\n"


async def test_ws_normalized_indent():
    text = "def f():\n    x  =  1\n    return x\n"
    out = apply_patch(text, "    x = 1", "    x = 2")
    print(out)
    assert out.text == "def f():\n    x = 2\n    return x\n"


async def test_restore_with_nested_repo(cp, ws):
    ref = await cp.snapshot(session_id="s", turn_id="t1", root=ws, reason="r")
    (ws / "a.txt").write_bytes(b"two\n")
    sub = ws / "cloned"
    sub.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "x",
        "GIT_AUTHOR_EMAIL": "x@x",
        "GIT_COMMITTER_NAME": "x",
        "GIT_COMMITTER_EMAIL": "x@x",
    }
    (sub / "f").write_text("x")
    for a in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
        subprocess.run(["git", *a], cwd=sub, env=env, check=True)
    await cp.restore(ref)
    assert (ws / "a.txt").read_bytes() == b"one\n"


async def test_restore_empty_nested_repo_checkpoint(cp, ws):
    sub = ws / "newproj"
    sub.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=sub, check=True)
    assert await cp.snapshot(session_id="s", turn_id="t1", root=ws, reason="r") is not None


async def test_restore_byte_exact_with_gitattributes(cp, ws):
    (ws / ".gitattributes").write_bytes(b"* text=auto\n")
    (ws / "lf.sh").write_bytes(b"a\nb\n")
    (ws / "crlf.bat").write_bytes(b"a\r\nb\r\n")
    ref = await cp.snapshot(session_id="s", turn_id="t1", root=ws, reason="r")
    (ws / "lf.sh").write_bytes(b"zz\n")
    (ws / "crlf.bat").write_bytes(b"zz\r\n")
    await cp.restore(ref)
    assert (ws / "lf.sh").read_bytes() == b"a\nb\n" and (
        ws / "crlf.bat"
    ).read_bytes() == b"a\r\nb\r\n", ((ws / "lf.sh").read_bytes(), (ws / "crlf.bat").read_bytes())


@pytest.mark.skipif(sys.platform != "win32", reason="win")
async def test_locked_file_does_not_disable_checkpoints(cp, ws):
    import ctypes
    from ctypes import wintypes

    (ws / "locked.bin").write_bytes(b"x")
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    h = k.CreateFileW(str(ws / "locked.bin"), 0x80000000, 0, None, 3, 0, None)
    try:
        ref = await cp.snapshot(session_id="s", turn_id="t1", root=ws, reason="r")
    finally:
        k.CloseHandle(wintypes.HANDLE(h))
    assert ref is not None


async def test_restore_over_cap_has_undo(tmp_path, ws):
    cp = ShadowGitCheckpointAdapter(tmp_path / "cp", max_files=3)
    ref = await cp.snapshot(session_id="s", turn_id="t1", root=ws, reason="r")
    for i in range(5):
        (ws / f"user{i}.txt").write_text("precious")
    rep = await cp.restore(ref)
    assert rep.undo_ref is not None or not rep.removed, rep


async def _rewind_case(cp, ws, first_turn_id, second_turn_id, first_changes):
    await cp.snapshot(session_id="s1", turn_id=first_turn_id, root=ws, reason="bash")
    if first_changes:
        (ws / "a.txt").write_bytes(b"after turn one\n")
    await asyncio.sleep(1.1)
    second = datetime.now(UTC)
    before = (ws / "a.txt").read_bytes()
    await asyncio.sleep(1.1)
    await cp.snapshot(session_id="s1", turn_id=second_turn_id, root=ws, reason="file_editor")
    (ws / "a.txt").write_bytes(b"after turn two\n")
    s = Session(
        id="s1",
        user_id="u",
        status=SessionStatus.COMPLETED,
        events=[
            MessageEvent(role="user", message="first", timestamp=second - timedelta(seconds=30)),
            MessageEvent(role="user", message="second", timestamp=second),
        ],
    )
    repo = InMemoryStateRepository()
    await repo.save_session(s)
    res = await RewindSession(repo, checkpoints=cp).rewind("s1", 1)
    assert (ws / "a.txt").read_bytes() == before, (res.files_changed, (ws / "a.txt").read_bytes())


async def test_rewind_when_step_id_repeats(cp, ws):
    await _rewind_case(cp, ws, "step-1@a", "step-1@b", True)


async def test_rewind_after_turn_that_changed_nothing(cp, ws):
    await _rewind_case(cp, ws, "step-1", "step-9", False)


async def test_rewind_control(cp, ws):
    await _rewind_case(cp, ws, "step-1", "step-9", True)


async def test_locked_then_restore_keeps_the_unsaved_file(cp, ws):
    """A file the checkpoint could not read is neither deleted nor rolled back."""
    sub = ws / "newproj"
    sub.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=sub, check=True)
    ref = await cp.snapshot(session_id="s", turn_id="t1", root=ws, reason="r")
    (sub / "work.txt").write_text("mine")
    (ws / "a.txt").write_bytes(b"two\n")
    rep = await cp.restore(ref)
    assert (sub / "work.txt").exists() and (ws / "a.txt").read_bytes() == b"one\n", (ref, rep)


async def test_added_symlink_does_not_take_its_target(cp, ws):
    ref = await cp.snapshot(session_id="s", turn_id="t1", root=ws, reason="r")
    try:
        (ws / "link").symlink_to(ws / "a.txt")
    except OSError:
        pytest.skip("no symlink right")
    await cp.restore(ref)
    assert (ws / "a.txt").exists() and not (ws / "link").is_symlink()


async def test_ws_normalized_multiline_and_plain():
    out = apply_patch(
        "def f():\n    x  =  1\n    y = 2\n", "    x = 1\n    y = 2\n", "    x = 3\n    y = 4\n"
    )
    assert out.text == "def f():\n    x = 3\n    y = 4\n", out
    assert apply_patch("a  b\n", "a b", "c").text == "c\n"
