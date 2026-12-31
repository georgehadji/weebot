"""DA-09: a timed-out or cancelled Docker/WSL run is killed. DA-23: the memory limit
counts the process tree. Docker and WSL spawns are mocked."""

from __future__ import annotations

import asyncio
import sys

import pytest

from weebot.application.ports.sandbox_port import SandboxConfig
from weebot.core import process_lifecycle
from weebot.infrastructure.sandbox.docker_linux import DockerLinuxSandbox
from weebot.infrastructure.sandbox.native_windows import NativeWindowsSandbox
from weebot.infrastructure.sandbox.wsl2 import WSL2Sandbox


class _Proc:
    returncode = None
    killed = False
    tree_killed = False

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def communicate(self):
        self.started.set()
        await asyncio.sleep(10)

    async def wait(self):
        return 0

    def kill(self):
        self.killed = True

    def kill_tree(self):
        self.tree_killed = True


def _mocked(monkeypatch, backend):
    """A sandbox whose spawns are recorded; the first one is the command and never ends."""
    spawned: list[tuple[tuple, _Proc]] = []

    async def spawn(*args, **kwargs):
        spawned.append((args, _Proc()))
        return spawned[-1][1]

    async def yes(self):
        return True

    async def image(self):
        return "img"

    cls = DockerLinuxSandbox if backend == "docker" else WSL2Sandbox
    monkeypatch.setattr(cls, "is_available", yes)
    if backend == "docker":
        monkeypatch.setattr(cls, "_resolve_image", image)
        monkeypatch.setattr(cls, "_egress_hosts", lambda self: None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(
        process_lifecycle, "kill_process_tree", lambda proc: (proc.kill_tree(), proc.kill())
    )
    return cls(SandboxConfig()), spawned


def _assert_stopped(backend, spawned):
    (run, client), *rest = spawned
    assert client.killed
    if backend == "docker":
        name = run[run.index("--name") + 1]
        assert rest[0][0][1:] == ("rm", "-f", name)
    else:
        assert client.tree_killed


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["docker", "wsl2"])
async def test_a_timed_out_run_is_killed(monkeypatch, backend):
    sandbox, spawned = _mocked(monkeypatch, backend)

    result = await sandbox.execute(["sleep", "999"], timeout=0.05)

    assert result.timed_out
    _assert_stopped(backend, spawned)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["docker", "wsl2"])
async def test_a_cancelled_run_is_killed(monkeypatch, backend):
    sandbox, spawned = _mocked(monkeypatch, backend)
    task = asyncio.create_task(sandbox.execute(["sleep", "999"], timeout=30))
    while not spawned:
        await asyncio.sleep(0)
    await spawned[0][1].started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    _assert_stopped(backend, spawned)


@pytest.mark.asyncio
async def test_the_memory_limit_counts_child_processes():
    pytest.importorskip("psutil")
    grow = "x = b'x' * 400_000_000; import time; time.sleep(20)"
    parent = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {grow!r}])"

    result = await NativeWindowsSandbox(SandboxConfig()).execute(
        [sys.executable, "-c", parent], timeout=15, memory_limit_mb=120
    )

    assert result.memory_killed and not result.timed_out
