"""The suite must not write to the developer's real ~/.weebot (D42, December 2026 defect hunt)."""

import os
import tempfile
from pathlib import Path


def test_the_suite_has_its_own_home():
    from weebot.core import behavior_tracker

    temp = Path(tempfile.gettempdir()).resolve()
    for path in (Path.home(), behavior_tracker.WEEBOT_DIR, Path(os.path.expanduser("~"))):
        assert temp in path.resolve().parents, path
