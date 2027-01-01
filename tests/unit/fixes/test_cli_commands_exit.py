"""A command that opened the database must still end its process.

aiosqlite worker threads are not daemon threads. `health`, `costs`, `list-projects` and
`export` left their pool open, so each printed its result and then never returned.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]

# The model ping is the only network call of `health`, and it is not what is tested here.
_RUN = """
import sys
from unittest.mock import AsyncMock, patch
from cli.main import cli
with patch("weebot.core.model_health.check_default_model", AsyncMock(return_value=True)):
    cli(sys.argv[1:])
"""


@pytest.mark.parametrize(
    "args", [["health"], ["costs"], ["list-projects"], ["export", "none"]], ids=lambda a: a[0]
)
def test_the_process_ends(args, tmp_path):
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "WEEBOT_SESSIONS_DB": str(tmp_path / "sessions.db"),
        "PYTHONPATH": str(_ROOT),
        "OPENROUTER_API_KEY": "sk-or-test",
    }
    done = subprocess.run(
        [sys.executable, "-c", _RUN, *args],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    assert done.returncode == 0, done.stderr[-2000:]
