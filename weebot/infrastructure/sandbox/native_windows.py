"""NativeWindowsSandbox — Windows-native process execution with resource limits."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from weebot.config.secret_accessor import SecretAccessor
from weebot.core.child_env import build_child_env
from weebot.infrastructure.adapters.platform_encoding import safe_decode
from weebot.application.ports.sandbox_port import (
    SandboxCapability,
    SandboxConfig,
    SandboxPort,
    SandboxResult,
    SandboxType,
    network_allowed,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Child environment builder
# ---------------------------------------------------------------------------

# Allowlisted environment variables for child processes.
# Agents running inside the sandbox should NOT inherit API keys or other
# secrets from the parent process.  Legitimate values must be declared
# via SandboxConfig.env_vars.
_ALLOWLISTED_ENV_VARS: set[str] = {
    "PATH",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PATHEXT",
    "PYTHONPATH",  # allow python path config
}


def sandbox_child_env(
    config: SandboxConfig, extra: dict[str, str] | None = None
) -> dict[str, str]:
    """Build a child process environment from a minimal allowlist.

    Starts from a deny-by-default allowlist (``_ALLOWLISTED_ENV_VARS``),
    adds any ``config.env_vars``, then overlays *extra* on top.  This
    prevents API keys and other secrets from leaking into sandboxed
    child processes.

    When ``config.allow_network`` is False, sets proxy environment
    variables to a dead address as a best-effort network block
    (raw sockets bypass this — full enforcement requires Docker sandbox).

    Args:
        config: Sandbox configuration.
        extra: Optional caller-supplied env vars (e.g. from execute_python).

    Returns:
        A dict suitable for passing as ``env`` to ``asyncio.create_subprocess_exec``.
    """
    env = build_child_env(
        SecretAccessor.environ_view(),
        declared={**config.env_vars, **(extra or {})},
        passthrough=_ALLOWLISTED_ENV_VARS,
        inherit_proxy=False,
    )

    # Network gating: best-effort proxy blockade when network is disabled and
    # this call was not cleared for network (W3.9). Raw sockets bypass it.
    if not network_allowed(config):
        env["HTTP_PROXY"] = "http://127.0.0.1:9"
        env["HTTPS_PROXY"] = "http://127.0.0.1:9"
        env["ALL_PROXY"] = "http://127.0.0.1:9"
        env["NO_PROXY"] = ""
        # Also set lowercase variants for tools that check those
        env["http_proxy"] = "http://127.0.0.1:9"
        env["https_proxy"] = "http://127.0.0.1:9"
        env["all_proxy"] = "http://127.0.0.1:9"
        env["no_proxy"] = ""

    return env


# ---------------------------------------------------------------------------
# Memory monitor (internal)
# ---------------------------------------------------------------------------


def psutil_memory_monitor(
    pid: int, limit_bytes: int, stop_event: threading.Event, killed_flag: list[bool]
) -> None:
    """Background thread: kill the process tree if its total RSS exceeds limit_bytes.

    The tree, not *pid* alone: a venv's python.exe is a launcher and the memory is its
    child's (DA-23). shortcut: pages shared between processes count once per process.
    """
    try:
        import psutil

        proc = psutil.Process(pid)
        while not stop_event.wait(timeout=0.5):
            try:
                tree = [proc, *proc.children(recursive=True)]
            except psutil.NoSuchProcess:
                return
            total = 0
            for process in tree:
                try:
                    total += process.memory_info().rss
                except psutil.Error as exc:  # it ended since the listing
                    logger.debug("not measured: %s", exc)
            if total > limit_bytes:
                killed_flag[0] = True  # before the kill: a reader woken by it checks this
                for process in tree:
                    try:
                        process.kill()
                    except psutil.Error as exc:
                        logger.debug("not killed: %s", exc)
                return
    except Exception:
        pass


def _kill_tree(proc: Any) -> None:
    """Kill *proc* and what it started: a child left behind holds the pipes, and the wait hangs."""
    children: list[Any] = []
    try:
        import psutil

        children = psutil.Process(proc.pid).children(recursive=True)
    except Exception as exc:  # psutil missing, or the process already ended
        logger.debug("no process tree for %s: %s", proc.pid, exc)
    for process in (proc, *children):
        with contextlib.suppress(Exception):
            process.kill()


def spawn_error(exc: Exception) -> str:
    """Why a process did not start, never blank (some exceptions have no message)."""
    return f"Failed to start process: {type(exc).__name__}: {exc}".rstrip(": ")


class NativeWindowsSandbox(SandboxPort):
    """Sandbox implementation using native Windows process execution.

    **SECURITY NOTE:** This is a resource-limit wrapper, not a security
    boundary.  It enforces timeouts, memory limits, and output truncation,
    but it does NOT provide full process isolation (the child shares the
    parent's user account and can access the same filesystem).
    For true isolation, use ``DockerLinuxSandbox``.
    """

    _TRUNCATION_SUFFIX = b"...[truncated]"

    def __init__(self, config: SandboxConfig | None = None) -> None:
        """Initialize the sandbox with optional configuration.

        Args:
            config: Sandbox configuration. Uses defaults if None.
        """
        self._config = config or SandboxConfig()
        self._memory_limit_bytes: int | None = (
            self._config.memory_limit_mb * 1024 * 1024
            if self._config.memory_limit_mb is not None
            else None
        )

    @property
    def sandbox_type(self) -> SandboxType:
        """Return the type of this sandbox."""
        return SandboxType.NATIVE_WINDOWS

    async def is_available(self) -> bool:
        """Check if native Windows execution is available.

        Always returns True on Windows systems.
        """
        return sys.platform == "win32" or shutil.which("powershell") is not None

    def get_capabilities(self) -> set[SandboxCapability]:
        """Return capabilities supported by native Windows execution.

        NOTE: ``NETWORK_ACCESS`` reflects the configured value, not actual
        enforcement level.  Network blocking is best-effort (proxy vars only);
        raw sockets may still work.  Full enforcement requires Docker sandbox.
        """
        capabilities = {SandboxCapability.POWERSHELL, SandboxCapability.FILE_SYSTEM}

        # Check for Python
        if shutil.which("python") or shutil.which("python3"):
            capabilities.add(SandboxCapability.PYTHON)

        # Check for bash (Git Bash, Cygwin, etc.)
        if shutil.which("bash"):
            capabilities.add(SandboxCapability.BASH)

        # Network access is configurable
        if self._config.allow_network:
            capabilities.add(SandboxCapability.NETWORK_ACCESS)

        return capabilities

    async def execute(
        self,
        command: list[str],
        timeout: float | None = None,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        memory_limit_mb: int | None = None,
    ) -> SandboxResult:
        """Execute a command with resource limits.

        Args:
            command: Command list to execute.
            timeout: Timeout in seconds. Uses config default if None.
            cwd: Working directory.
            env: Additional environment variables.
            memory_limit_mb: Optional memory limit override.

        Returns:
            SandboxResult with execution details.
        """
        timeout = timeout or self._config.timeout

        if timeout <= 0:
            return SandboxResult(
                stdout="",
                stderr=f"Invalid timeout {timeout!r}: must be > 0 seconds.",
                returncode=-1,
                elapsed_ms=0.0,
                sandbox_type=self.sandbox_type,
            )

        # Build child environment from minimal allowlist (never inherit secrets)
        merged_env = sandbox_child_env(self._config, env)

        # Determine working directory
        working_dir = cwd or self._config.working_dir

        # Determine memory limit
        limit_bytes = (
            memory_limit_mb * 1024 * 1024
            if memory_limit_mb is not None
            else self._memory_limit_bytes
        )

        t_start = time.monotonic()

        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(working_dir) if working_dir is not None else None,
                env=merged_env,
            )
        except NotImplementedError:
            # This event loop cannot start subprocesses (uvicorn --reload builds a
            # SelectorEventLoop on Windows): wait on the process from a worker thread.
            return await self._execute_in_thread(
                command, timeout, working_dir, merged_env, limit_bytes
            )
        except Exception as e:
            return SandboxResult(
                stdout="",
                stderr=spawn_error(e),
                returncode=-1,
                elapsed_ms=0.0,
                sandbox_type=self.sandbox_type,
            )

        # Optional memory monitor
        stop_event = threading.Event()
        memory_killed: list[bool] = [False]
        monitor_task: asyncio.Task | None = None

        if limit_bytes is not None:
            monitor_task = asyncio.create_task(
                asyncio.to_thread(
                    psutil_memory_monitor, proc.pid, limit_bytes, stop_event, memory_killed
                )
            )

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            _kill_tree(proc)
            # Bounded: a detached grandchild can still hold the pipes open.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=5)
            return self._timed_out(timeout, t_start)
        except asyncio.CancelledError:
            # A cancelled run must not leave its command running until the timeout.
            _kill_tree(proc)
            raise
        finally:
            stop_event.set()
            if monitor_task is not None:
                try:
                    await monitor_task
                except Exception:
                    pass

        return self._finished(stdout_b, stderr_b, proc.returncode, t_start, memory_killed[0])

    async def _execute_in_thread(
        self,
        command: list[str],
        timeout: float,
        working_dir: str | Path | None,
        env: dict[str, str] | None,
        limit_bytes: int | None,
    ) -> SandboxResult:
        """``execute`` for an event loop that cannot spawn processes."""
        started: list[subprocess.Popen] = []
        try:
            return await asyncio.to_thread(
                self._execute_blocking, command, timeout, working_dir, env, limit_bytes, started
            )
        except asyncio.CancelledError:
            # The worker thread cannot be cancelled, but its process can be killed. One
            # not yet started when the cancel came still ends at its timeout.
            for proc in started:
                _kill_tree(proc)
            raise

    def _execute_blocking(
        self,
        command: list[str],
        timeout: float,
        working_dir: str | Path | None,
        env: dict[str, str] | None,
        limit_bytes: int | None,
        started: list[subprocess.Popen],
    ) -> SandboxResult:
        """Start and wait on *command* in a worker thread; the process goes in *started*."""
        t_start = time.monotonic()
        try:
            proc = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(working_dir) if working_dir is not None else None,
                env=env,
            )
        except Exception as e:
            return SandboxResult(
                stdout="",
                stderr=spawn_error(e),
                returncode=-1,
                elapsed_ms=0.0,
                sandbox_type=self.sandbox_type,
            )
        started.append(proc)
        stop_event = threading.Event()
        memory_killed: list[bool] = [False]
        monitor: threading.Thread | None = None
        if limit_bytes is not None:
            monitor = threading.Thread(
                target=psutil_memory_monitor,
                args=(proc.pid, limit_bytes, stop_event, memory_killed),
                daemon=True,
            )
            monitor.start()
        try:
            stdout_b, stderr_b = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            # wait(), not communicate(): kill() ends only this process on Windows, and a
            # child it started can hold the pipes open, so reading them may never end.
            proc.wait()
            return self._timed_out(timeout, t_start)
        finally:
            stop_event.set()
            if monitor is not None:
                monitor.join()

        return self._finished(stdout_b, stderr_b, proc.returncode, t_start, memory_killed[0])

    def _timed_out(self, timeout: float, t_start: float) -> SandboxResult:
        return SandboxResult(
            stdout="",
            stderr=f"Process killed after {timeout:.0f}s timeout.",
            returncode=-1,
            elapsed_ms=(time.monotonic() - t_start) * 1000,
            timed_out=True,
            sandbox_type=self.sandbox_type,
        )

    def _finished(
        self,
        stdout_b: bytes,
        stderr_b: bytes,
        returncode: int | None,
        t_start: float,
        memory_killed: bool,
    ) -> SandboxResult:
        elapsed_ms = (time.monotonic() - t_start) * 1000

        # Truncate output
        stdout_b = self._truncate(stdout_b)
        stderr_b = self._truncate(stderr_b)

        return SandboxResult(
            stdout=safe_decode(stdout_b),
            stderr=safe_decode(stderr_b),
            returncode=returncode if returncode is not None else -1,
            elapsed_ms=elapsed_ms,
            memory_killed=memory_killed,
            sandbox_type=self.sandbox_type,
        )

    async def execute_shell(
        self,
        script: str,
        shell: str = "powershell",
        timeout: float | None = None,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        memory_limit_mb: int | None = None,
    ) -> SandboxResult:
        """Execute a shell script.

        Args:
            script: Shell script to execute.
            shell: Shell type ("powershell", "cmd", "bash").
            timeout: Timeout in seconds.
            cwd: Working directory.
            env: Additional environment variables.
            memory_limit_mb: Optional memory limit override.

        Returns:
            SandboxResult with execution details.
        """
        if shell == "powershell":
            # REFINEMENT: PowerShell's mkdir (New-Item wrapper) doesn't support '-p'.
            # It is recursive by default if using -Force or just multiple levels.
            # We strip '-p ' or ' -p' to prevent "ERROR: A subdirectory or file -p already exists."
            import re

            script = re.sub(r"\bmkdir\s+-p\s+", "mkdir ", script)
            script = re.sub(r"\bmkdir\s+--parents\s+", "mkdir ", script)
            # PowerShell 5.1 writes piped output in the console code page; we
            # decode UTF-8, so every non-ASCII character ("12°C") came back as
            # U+FFFD. Make PowerShell write UTF-8.
            script = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; " + script
            command = ["powershell", "-NoProfile", "-Command", script]
        elif shell == "cmd":
            command = ["cmd", "/c", script]
        elif shell == "bash":
            command = ["bash", "-c", script]
        else:
            return SandboxResult(
                stdout="",
                stderr=f"Unsupported shell: {shell}",
                returncode=-1,
                elapsed_ms=0.0,
                sandbox_type=self.sandbox_type,
            )

        return await self.execute(command, timeout, cwd, env, memory_limit_mb)

    async def execute_python(
        self,
        code: str,
        timeout: float | None = None,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        memory_limit_mb: int | None = None,
    ) -> SandboxResult:
        """Execute Python code.

        Args:
            code: Python code to execute.
            timeout: Timeout in seconds.
            cwd: Working directory.
            env: Additional environment variables.
            memory_limit_mb: Optional memory limit override.

        Returns:
            SandboxResult with execution details.
        """
        python_exe = shutil.which("python") or shutil.which("python3")
        if not python_exe:
            return SandboxResult(
                stdout="",
                stderr="Python executable not found",
                returncode=-1,
                elapsed_ms=0.0,
                sandbox_type=self.sandbox_type,
            )

        command = [python_exe, "-c", code]
        return await self.execute(command, timeout, cwd, env, memory_limit_mb)

    def _truncate(self, data: bytes) -> bytes:
        """Truncate data to max_output_bytes."""
        max_bytes = self._config.max_output_bytes
        if len(data) <= max_bytes:
            return data
        return data[:max_bytes] + self._TRUNCATION_SUFFIX
