"""Whoever stops a program stops what that program started (wave 1, section F).

Each case swaps the program for one that starts a child of its own. The child writes to a file
until it is killed, so a file that keeps growing means a process was left running.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

import pytest

from weebot.core.process_lifecycle import communicate_or_kill, kill_process_tree

_CHILD = """
import sys, time
end = time.time() + 30
while time.time() < end:
    with open(sys.argv[1], "a") as f:
        f.write(".")
    time.sleep(0.05)
open(sys.argv[1], "a").write("ended by itself")
"""
_PARENT = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]])
time.sleep(30)
"""


@pytest.fixture
def beat(tmp_path):
    return tmp_path / "beat"


@pytest.fixture
def argv(beat):
    return [sys.executable, "-c", _PARENT, _CHILD, str(beat)]


def _wait_for(beat):
    end = time.monotonic() + 20
    while not (beat.exists() and beat.stat().st_size):
        assert time.monotonic() < end, "the child never started"
        time.sleep(0.05)


async def _started(beat):
    await asyncio.to_thread(_wait_for, beat)


def _assert_dead(beat):
    time.sleep(0.3)
    size = beat.stat().st_size
    time.sleep(0.6)
    assert beat.stat().st_size == size, "the child is still running"
    assert "ended by itself" not in beat.read_text(), "the call hung until the child ended"


def test_kill_process_tree_ends_the_child(argv, beat):
    proc = subprocess.Popen(argv, start_new_session=True)
    _wait_for(beat)
    kill_process_tree(proc)
    assert proc.wait(timeout=5) is not None
    _assert_dead(beat)


def test_a_process_in_our_own_group_is_killed_without_us(beat):
    """Not started in its own session: the group signal must not reach the caller's group."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    kill_process_tree(proc)
    assert proc.wait(timeout=5) is not None


def test_a_stuck_taskkill_still_ends_the_process(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("taskkill is Windows only")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

    def stuck(cmd, **kwargs):
        assert kwargs["timeout"] <= 10
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", stuck)
    kill_process_tree(proc)
    assert proc.wait(timeout=5) is not None


def test_a_finished_process_is_left_alone(monkeypatch):
    """Its PID may belong to another program by now."""
    proc = subprocess.Popen([sys.executable, "-c", ""], start_new_session=True)
    proc.wait()
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("taskkill ran"))
    kill_process_tree(proc)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["timeout", "cancel"])
async def test_communicate_or_kill(argv, beat, how):
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, start_new_session=True
    )
    await _started(beat)
    call = asyncio.create_task(communicate_or_kill(proc, 0.1 if how == "timeout" else 30))
    if how == "timeout":
        with pytest.raises(TimeoutError):
            await call
    else:
        await asyncio.sleep(0.1)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert proc.returncode is not None
    _assert_dead(beat)


async def _youtube(monkeypatch, tmp_path):
    from weebot.tools import youtube_download_tool as mod

    monkeypatch.setattr(mod, "_DOWNLOAD_TIMEOUT_SEC", 3)
    return await mod.YouTubeDownloadTool._run_yoinks("node", tmp_path, "u", tmp_path, False)


async def _installer(monkeypatch, tmp_path):
    from weebot.config.tool_config import ToolConfig
    from weebot.tools import tool_installer as mod

    monkeypatch.setattr(mod, "_TIMEOUT_S", 3)
    monkeypatch.setattr(mod.ToolInstaller, "_command", lambda *a: ["x"])
    tool = mod.ToolInstaller()
    tool.set_config(ToolConfig(auto_install_tools=True))
    return await tool.execute(source="pypi", package="x")


async def _moli(monkeypatch, tmp_path):
    from weebot.tools import moli_fetch as mod

    monkeypatch.setattr(mod, "_KILL_SLACK_S", 2)
    monkeypatch.setattr(mod, "_binary", lambda config: "moli")
    return await mod.MoliFetchTool().execute(url="https://example.com", timeout_ms=1000)


async def _agent_reach(monkeypatch, tmp_path):
    from weebot.tools import agent_reach as mod

    monkeypatch.setattr(mod, "_TIMEOUT_S", 3)
    monkeypatch.setattr(mod, "validate", lambda command: (["x"], None))
    monkeypatch.setattr(mod, "_resolve", lambda *a: "x")
    monkeypatch.setattr(mod, "_launcher", lambda *a: (["x"], None))
    return await mod.AgentReachTool().execute(command="x")


async def _remotion(monkeypatch, tmp_path):
    from weebot.tools import remotion_video as mod

    monkeypatch.setattr(mod, "_TIMEOUT_S", 3)
    (tmp_path / "node_modules" / "@remotion" / "renderer").mkdir(parents=True)
    monkeypatch.setattr(mod, "_host_dir", lambda config: tmp_path)
    monkeypatch.setattr(mod.shutil, "which", lambda name: "node")
    try:
        return await mod.RemotionVideoTool()._render({"action": "still"})
    except mod._RemotionError as exc:
        return exc


@pytest.mark.asyncio
@pytest.mark.parametrize("run", [_youtube, _installer, _moli, _agent_reach, _remotion])
async def test_a_tool_that_times_out(monkeypatch, tmp_path, argv, beat, run):
    spawn = asyncio.create_subprocess_exec
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **k: spawn(*argv, **k))
    result = await run(monkeypatch, tmp_path)
    assert "timed out" in str(result).lower()
    await _started(beat)
    _assert_dead(beat)


@pytest.mark.asyncio
async def test_a_language_server_that_does_not_answer(monkeypatch, tmp_path, argv, beat):
    from weebot.infrastructure.lsp import client as mod

    server = mod.LspClient(argv, tmp_path, dict(os.environ))
    starting = asyncio.create_task(server.start())
    await _started(beat)
    starting.cancel()
    await server.close()
    _assert_dead(beat)


@pytest.mark.asyncio
async def test_the_browser_server_when_its_api_does_not_answer(monkeypatch, tmp_path, argv, beat):
    from weebot.tools import camofox_browser as mod

    spawn = asyncio.create_subprocess_exec
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **k: spawn(*argv, **k))
    monkeypatch.setattr(mod, "_server_script", lambda config: tmp_path / "server.js")
    monkeypatch.setattr(mod.shutil, "which", lambda name: "node")
    monkeypatch.setattr(mod.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(mod, "_SERVER", None)
    starting = asyncio.create_task(mod._ensure_server(None))
    await _started(beat)
    starting.cancel()
    await asyncio.to_thread(mod._stop_server)
    _assert_dead(beat)


@pytest.mark.asyncio
async def test_a_kernel_ends_what_its_code_started(tmp_path, beat):
    from weebot.application.ports.sandbox_port import SandboxConfig
    from weebot.infrastructure.sandbox.native_kernel import NativeKernel

    kernel = NativeKernel(SandboxConfig(working_dir=tmp_path))
    handle = await kernel.start("s")
    args = f"[sys.executable, '-c', {_CHILD!r}, {str(beat)!r}]"
    code = f"import subprocess, sys\nsubprocess.Popen({args})"
    await kernel.exec(handle, code, 20)
    await _started(beat)
    await kernel.stop(handle)
    _assert_dead(beat)
