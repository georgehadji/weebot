"""The suite must not write to the developer's real ~/.weebot (D42, December 2026 defect hunt)."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]


def test_the_suite_has_its_own_home():
    from weebot.core import behavior_tracker

    temp = Path(tempfile.gettempdir()).resolve()
    for path in (Path.home(), behavior_tracker.WEEBOT_DIR, Path(os.path.expanduser("~"))):
        assert temp in path.resolve().parents, path


@pytest.mark.parametrize("touches, code", [(False, 0), (True, 1)])
def test_a_run_that_changes_the_real_folder_fails(tmp_path, touches, code):
    real = tmp_path / "home" / ".weebot"
    real.mkdir(parents=True)
    (real / "jobs.db").write_text("the developer's")
    line = f"Path({str(real / 'jobs.db')!r}).write_text('a test row')" if touches else "pass"
    (tmp_path / "test_x.py").write_text(f"from pathlib import Path\ndef test_x():\n    {line}\n")
    # Its own ini keeps pytest inside this folder; else it also lists the shared temp folder.
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    home = str(tmp_path / "home")
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "-p", "no:cacheprovider"]
        + ["-c", str(tmp_path / "pytest.ini"), str(tmp_path / "test_x.py")],
        cwd=_REPO,
        env={**os.environ, "HOME": home, "USERPROFILE": home},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == code, run.stdout + run.stderr
    assert ("jobs.db" in run.stdout) is touches
