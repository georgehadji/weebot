"""One writer for the file editor (D7, December 2026 defect hunt)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from weebot.tools.file_editor import StrReplaceEditorTool, _write_atomic


@pytest.fixture
def editor(tmp_path):
    tool = StrReplaceEditorTool()
    tool._workspace = tmp_path
    return tool


@pytest.mark.parametrize(
    "name, ending", [("run.sh", b"\n"), ("a.py", b"\n"), ("run.bat", b"\r\n"), ("RUN.CMD", b"\r\n")]
)
def test_a_new_file_gets_its_own_line_ending_on_every_system(editor, tmp_path, name, ending):
    assert not editor._create(tmp_path / name, "one\ntwo\n").error
    assert (tmp_path / name).read_bytes() == b"one" + ending + b"two" + ending


def test_a_large_new_file_follows_the_same_rule(editor, tmp_path):
    assert not editor._write_large(tmp_path / "a.md", "one\ntwo\n").error
    assert (tmp_path / "a.md").read_bytes() == b"one\ntwo\n"


def test_crlf_from_the_model_is_not_doubled(tmp_path):
    f = tmp_path / "a.bat"
    f.write_bytes(b"old\r\n")
    _write_atomic(f, "one\r\ntwo\n")
    assert f.read_bytes() == b"one\r\ntwo\r\n"


def test_a_failed_write_leaves_the_file_and_no_rubbish(tmp_path, monkeypatch):
    f = tmp_path / "a.txt"
    f.write_bytes(b"old\n")

    def _refuse(self, target):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "replace", _refuse)
    with pytest.raises(PermissionError):
        _write_atomic(f, "new\n")
    assert f.read_bytes() == b"old\n" and os.listdir(tmp_path) == ["a.txt"]


def test_a_neighbour_named_tmp_survives_an_edit(editor, tmp_path):
    f, other = tmp_path / "a.txt", tmp_path / "a.txt.tmp"
    f.write_bytes(b"old\n")
    other.write_bytes(b"mine\n")
    _write_atomic(f, "new\n")
    assert other.read_bytes() == b"mine\n"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no execute bit")
def test_an_edited_script_stays_executable(tmp_path):
    f = tmp_path / "run.sh"
    f.write_bytes(b"echo a\n")
    f.chmod(0o755)
    _write_atomic(f, "echo b\n")
    assert f.stat().st_mode & 0o777 == 0o755
