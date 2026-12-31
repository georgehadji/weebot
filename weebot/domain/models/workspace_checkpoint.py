"""Workspace checkpoint value objects (H5).

A checkpoint is a point-in-time copy of the workspace's files, taken before an agent turn that
may change them, so the change can be undone. It is not a flow checkpoint (``CheckpointPort``
saves the plan) and not drift detection (``WorkspaceSnapshotPort`` only compares).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class CheckpointRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    session_id: str
    turn_id: str
    tree_sha: str
    root: str  # the workspace directory this checkpoint copies
    created_at: datetime
    file_count: int = Field(ge=0)
    reason: str = ""
    # Files git could not read (locked by another program): not saved, so never restored.
    skipped: tuple[str, ...] = ()


class RestoreReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    restored: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    # Differ from the checkpoint, or may, but were left as they are: no saved copy, or a folder.
    untouched: tuple[str, ...] = ()
    # The checkpoint taken just before restoring, so the restore can be undone.
    undo_ref: CheckpointRef | None = None

    @property
    def changed(self) -> int:
        return len(self.restored) + len(self.removed)


@dataclass(frozen=True)
class RestorePlan:
    """What a restore will do, decided before it touches a file."""

    write: tuple[str, ...] = ()
    delete: tuple[str, ...] = ()
    untouched: tuple[str, ...] = ()


def plan_restore(
    changes: Iterable[tuple[str, str]], *, unsaved: Collection[str], undeletable: Collection[str]
) -> RestorePlan:
    """Decide the restore from *changes*: ``(git status, path)`` from the checkpoint to now.

    ``A`` was added since, so it goes; anything else comes back. An *unsaved* path has no copy
    here or in the undo, so neither is allowed; an *undeletable* one is a folder or outside.
    """
    write: list[str] = []
    delete: list[str] = []
    untouched: list[str] = []
    for status, path in changes:
        if path in unsaved or (status == "A" and path in undeletable):
            untouched.append(path)
        else:
            (delete if status == "A" else write).append(path)
    return RestorePlan(tuple(write), tuple(delete), tuple(untouched))
