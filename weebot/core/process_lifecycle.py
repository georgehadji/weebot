"""Teardown for child processes, in one place.

This module exists because the knowledge did not travel. `latex_compiler`
already learned — the hard way, and wrote it down — that `proc.kill()` reaches
only the direct child and that a post-kill `communicate()` blocks forever on a
pipe an orphaned grandchild still holds. Two hundred lines away,
`qmd_integration/mcp_client.py` called `terminate()` with no `wait()` at all
and left a defunct entry per cycle, and assigned a second child to a local so
nothing could reach it.

One rule written twice drifts; one rule written once and imported does not.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import subprocess

logger = logging.getLogger(__name__)

# Long enough for a cooperative child to flush and exit, short enough that
# shutdown does not appear to hang.
DEFAULT_REAP_TIMEOUT_S = 5.0


def reap_process(
    proc: subprocess.Popen | None,
    *,
    timeout: float = DEFAULT_REAP_TIMEOUT_S,
) -> int | None:
    """Stop *proc* and collect its exit status. Returns the code, or None.

    ``terminate()`` on its own is not enough, and the difference is visible:

        after terminate() with no wait():   Z    sleep
        after wait():                       (gone)

    A terminated child stays in state ``Z`` — defunct, holding a PID — until
    the parent reaps it. In a long-lived agent process that is one leaked
    entry per start/stop cycle.

    Escalates to ``kill()`` if the child does not honour SIGTERM within
    *timeout*, closes the pipes so no descriptor is left behind, and never
    raises: teardown that throws leaves the *rest* of the teardown undone,
    which is how a single stuck child strands a browser and a temp directory
    with it.
    """
    if proc is None:
        return None

    if proc.poll() is None:
        try:
            proc.terminate()
        except (ProcessLookupError, OSError):
            logger.debug("Process %s was already gone at terminate().", proc.pid, exc_info=True)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning(
                "Process %s ignored SIGTERM after %.1fs; killing it.", proc.pid, timeout
            )
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                logger.debug("Process %s exited between wait() and kill().", proc.pid, exc_info=True)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                logger.error("Process %s survived SIGKILL; leaving it.", proc.pid)
        except Exception:  # pragma: no cover - defensive
            logger.debug("Reaping process %s failed.", proc.pid, exc_info=True)

    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None and not stream.closed:
            try:
                stream.close()
            except Exception:
                logger.debug("Closing a pipe of process %s failed.", proc.pid, exc_info=True)

    return proc.returncode


def kill_process_tree(proc: subprocess.Popen | asyncio.subprocess.Process) -> None:
    """Kill *proc* and every descendant it spawned. Blocks for up to a few seconds on Windows.

    ``proc.kill()`` alone only terminates the direct child (e.g. latexmk);
    grandchildren (xelatex, biber, pygmentize) survive, keep the stdout/stderr
    pipes open, and a post-kill ``communicate()`` blocks forever waiting for
    EOF on a pipe an orphan still holds.

    Start the child with ``start_new_session=True`` (Windows ignores it). On POSIX the
    descendants are found by that session's process group, whose id is the child's PID;
    without it there is no such group, and only the child itself is killed.
    """
    if os.name == "nt":
        if proc.returncode is not None:
            return  # the PID may belong to another program by now
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=DEFAULT_REAP_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("taskkill failed for %s; its children may live on: %s", proc.pid, exc)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError) as exc:
            logger.debug("No process group to kill for %s: %s", proc.pid, exc)
    if proc.returncode is None:
        with contextlib.suppress(OSError):  # it is already gone
            proc.kill()


async def communicate_or_kill(
    proc: asyncio.subprocess.Process, timeout: float, stdin: bytes | None = None
) -> tuple[bytes, bytes]:
    """``proc.communicate()``, ending *proc* and its descendants on a timeout or a cancel.

    Raises ``TimeoutError`` or ``CancelledError`` as ``asyncio.wait_for`` does.
    """
    try:
        return await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError):
        await kill_tree_and_wait(proc)
        raise


async def kill_tree_and_wait(proc: asyncio.subprocess.Process) -> None:
    """``kill_process_tree`` off the event loop, then collect the exit status."""
    await asyncio.to_thread(kill_process_tree, proc)
    # Bounded: a detached descendant can still hold the pipes open.
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=DEFAULT_REAP_TIMEOUT_S)
