"""Shadow-git workspace checkpoints (H5).

Each workspace gets its own git directory under ``base_dir`` and the real directory as the work
tree, so the user's own ``.git`` is never read or written. A checkpoint is a commit of
``add -A`` (``.gitignore`` respected) pointed at by ``refs/weebot/<session>/<n>``; its subject is a
one-line JSON record of what the checkpoint is. Git runs with fixed argv, ``shell=False``, a
timeout and the allowlisted child environment (H1).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from weebot.application.ports.workspace_checkpoint_port import WorkspaceCheckpointPort
from weebot.config.secret_accessor import SecretAccessor
from weebot.core.child_env import build_child_env
from weebot.domain.models.workspace_checkpoint import CheckpointRef, RestoreReport, plan_restore

logger = logging.getLogger(__name__)

_MAX_DIFF_CHARS = 200_000
_MAX_SKIPPED = 50  # unreadable paths a checkpoint may leave out before it is refused
DEFAULT_CHECKPOINT_DIR = Path.home() / ".weebot" / "checkpoints"
_IDENTITY = {
    "GIT_AUTHOR_NAME": "weebot",
    "GIT_AUTHOR_EMAIL": "weebot@localhost",
    "GIT_COMMITTER_NAME": "weebot",
    "GIT_COMMITTER_EMAIL": "weebot@localhost",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}
_FORMAT = "%(refname)%09%(objectname)%09%(tree)%09%(committerdate:unix)%09%(contents:subject)"


class _GitError(RuntimeError):
    pass


def _safe(session_id: str) -> str:
    """A ref-name-safe form of a session id; distinct ids stay distinct."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]|\.\.", "_", session_id).strip(".") or "s"
    if cleaned == session_id and not cleaned.endswith(".lock"):
        return cleaned
    return f"{cleaned}-{hashlib.sha1(session_id.encode()).hexdigest()[:8]}"


def _taken_at(meta: dict, committed: str) -> datetime:
    """When the checkpoint was taken. Git keeps whole seconds, so the record carries the time;
    one from before it did counts as the end of its second, so a turn begun in it still finds it.
    """
    if at := meta.get("at"):
        return datetime.fromisoformat(at)
    return datetime.fromtimestamp(int(committed), UTC) + timedelta(microseconds=999_999)


def _undeletable(root: Path, rel: str) -> bool:
    """A folder (git lists a nested repository as one path), or a path that leaves *root*."""
    # The link itself, not what it points at.
    target = (root / rel).parent.resolve() / Path(rel).name
    return root not in target.parents or (target.is_dir() and not target.is_symlink())


class ShadowGitCheckpointAdapter(WorkspaceCheckpointPort):
    def __init__(
        self,
        base_dir: Path,
        *,
        max_files: int = 20_000,
        max_bytes: int = 500 * 1024 * 1024,
        keep_per_session: int = 50,
        timeout_s: int = 60,
    ) -> None:
        self._base = Path(base_dir)
        self._git = shutil.which("git")
        self._max_files, self._max_bytes = max_files, max_bytes
        self._keep, self._timeout = keep_per_session, timeout_s
        self._lock = threading.Lock()
        self._last_turn: dict[str, str] = {}
        self._warned: set[str] = set()

    # ── git plumbing ───────────────────────────────────────────────

    def _gitdir(self, root: Path) -> Path:
        return self._base / hashlib.sha1(str(root).encode()).hexdigest()[:16]

    def _run(self, gitdir: Path, root: Path | None, *args: str, stdin: bytes | None = None) -> str:
        declared = {**_IDENTITY, "GIT_DIR": str(gitdir)}
        if root is not None:
            declared["GIT_WORK_TREE"] = str(root)
        env = build_child_env(SecretAccessor.environ_view(), declared=declared, inherit_proxy=False)
        proc = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            [self._git, *args],
            cwd=root or gitdir,
            env=env,
            input=stdin,
            capture_output=True,
            timeout=self._timeout,
            shell=False,
        )
        if proc.returncode != 0:
            raise _GitError(proc.stderr.decode("utf-8", "replace").strip()[:300])
        return proc.stdout.decode("utf-8", "replace")

    def _init(self, root: Path) -> Path:
        gd = self._gitdir(root)
        if not (gd / "HEAD").exists():
            gd.mkdir(parents=True, exist_ok=True)
            self._run(gd, root, "init", "-q")
            for key, value in (
                ("core.autocrlf", "false"),
                ("gc.auto", "0"),
                ("core.quotepath", "off"),
            ):
                self._run(gd, root, "config", key, value)
        # Store bytes as they are: the workspace's own .gitattributes must not convert them.
        attributes = gd / "info" / "attributes"
        if not attributes.exists():
            attributes.parent.mkdir(exist_ok=True)
            attributes.write_text("* -text -ident -filter -working-tree-encoding\n", "utf-8")
        return gd

    def _add(self, gd: Path, root: Path) -> tuple[str, ...]:
        """Stage the workspace. Returns the paths git could not read, which it leaves out."""
        try:
            self._run(gd, root, "add", "-A", "--ignore-errors")
            return ()
        except _GitError as exc:
            left = self._run(gd, root, "ls-files", "-m", "-o", "--exclude-standard", "-z")
            skipped = tuple(sorted({n for n in left.split("\0") if n}))
            if not 0 < len(skipped) <= _MAX_SKIPPED:
                raise
            self._warn_once(f"skip:{skipped}", f"file checkpoint without {skipped[:5]}: {exc}")
            return skipped

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            logger.warning(message)

    def _over_caps(self, gd: Path, root: Path) -> tuple[int, str | None]:
        listing = self._run(gd, root, "ls-files", "-co", "--exclude-standard", "-z")
        names = [n for n in listing.split("\0") if n]
        if len(names) > self._max_files:
            return len(names), f"{len(names)} files (cap {self._max_files})"
        total = 0
        for name in names:
            try:
                total += (root / name).stat().st_size
            except OSError:
                continue  # vanished or unreadable; git add --ignore-errors skips it too
            if total > self._max_bytes:
                return len(names), f"over {self._max_bytes // (1024 * 1024)} MB"
        return len(names), None

    def _refs(self, gd: Path, session: str | None = None) -> list[CheckpointRef]:
        prefix = f"refs/weebot/{_safe(session)}/" if session else "refs/weebot/"
        out = self._run(gd, None, "for-each-ref", "--sort=-refname", f"--format={_FORMAT}", prefix)
        refs = []
        for line in out.splitlines():
            name, _sha, tree, ts, subject = line.split("\t", 4)
            try:
                meta = json.loads(subject)
            except ValueError:
                logger.debug("checkpoint %s has no JSON subject; skipped", name)
                continue
            refs.append(
                CheckpointRef(
                    id=name.removeprefix("refs/weebot/"),
                    session_id=meta.get("session", ""),
                    turn_id=meta.get("turn", ""),
                    tree_sha=tree,
                    root=meta.get("root", ""),
                    created_at=_taken_at(meta, ts),
                    file_count=int(meta.get("files", 0)),
                    reason=meta.get("reason", ""),
                    skipped=tuple(meta.get("skipped", ())),
                )
            )
        return refs

    def _all_gitdirs(self) -> list[Path]:
        if not self._base.is_dir():
            return []
        return [d for d in self._base.iterdir() if (d / "HEAD").exists()]

    # ── operations (sync; the port methods run them in a thread) ────

    def _snapshot(
        self, session_id: str, turn_id: str, root: Path, reason: str, *, force: bool = False
    ) -> CheckpointRef | None:
        if self._git is None:
            self._warn_once("nogit", "file checkpoints disabled: git is not on PATH")
            return None
        with self._lock:
            if not force and self._last_turn.get(session_id) == turn_id:
                return None
            self._last_turn[session_id] = turn_id
            root = root.resolve()
            gd = self._init(root)
            count, over = self._over_caps(gd, root)
            if over and not force:  # a restore deletes files, so it always needs its undo
                self._warn_once(f"cap:{session_id}", f"file checkpoints skipped for {root}: {over}")
                return None
            skipped = self._add(gd, root)
            tree = self._run(gd, root, "write-tree").strip()
            existing = self._refs(gd, session_id)
            if existing and (existing[0].tree_sha, existing[0].skipped) == (tree, skipped):
                if force:
                    return existing[0]
                # Nothing changed, but this turn starts here too: a rewind looks for the first
                # checkpoint taken after the turn began, so the newest one gets the time of now.
                name = f"refs/weebot/{existing[0].id}"
                meta = json.loads(self._run(gd, None, "log", "-1", "--format=%s", name))
                subject = json.dumps({**meta, "at": datetime.now(UTC).isoformat()})
                commit = self._run(gd, root, "commit-tree", tree, "-m", subject).strip()
                self._run(gd, None, "update-ref", name, commit)
                return None
            meta = {
                "at": datetime.now(UTC).isoformat(),
                "reason": reason[:200],
                "turn": turn_id,
                "files": count,
                "root": str(root),
                "session": session_id,
                "skipped": skipped,
            }
            parent: tuple[str, ...] = ()
            if existing:
                head = self._run(gd, None, "rev-parse", f"refs/weebot/{existing[0].id}").strip()
                parent = ("-p", head)
            commit = self._run(
                gd, root, "commit-tree", tree, *parent, "-m", json.dumps(meta)
            ).strip()
            n = int(existing[0].id.rsplit("/", 1)[1]) + 1 if existing else 1
            self._run(gd, None, "update-ref", f"refs/weebot/{_safe(session_id)}/{n:06d}", commit)
            for old in existing[self._keep - 1 :]:
                self._run(gd, None, "update-ref", "-d", f"refs/weebot/{old.id}")
            return self._refs(gd, session_id)[0]

    def _list(self, session_id: str, limit: int) -> list[CheckpointRef]:
        found = [r for gd in self._all_gitdirs() for r in self._refs(gd, session_id)]
        return sorted(found, key=lambda r: r.created_at, reverse=True)[:limit]

    def _diff(self, ref: CheckpointRef, paths: Sequence[str]) -> str:
        root = Path(ref.root)
        gd = self._init(root)
        self._add(gd, root)
        now = self._run(gd, root, "write-tree").strip()
        tail = ["--", *paths] if paths else []
        return self._run(gd, root, "diff-tree", "-p", "--no-color", ref.tree_sha, now, *tail)[
            :_MAX_DIFF_CHARS
        ]

    def _restore(self, ref: CheckpointRef, paths: Sequence[str]) -> RestoreReport:
        root = Path(ref.root).resolve()
        turn = f"restore-{ref.id}-{datetime.now(UTC).timestamp()}"
        undo = self._snapshot(ref.session_id, turn, root, f"before restore of {ref.id}", force=True)
        with self._lock:
            gd = self._init(root)
            unsaved = {*self._add(gd, root), *ref.skipped}  # no saved copy to go back to
            now = self._run(gd, root, "write-tree").strip()
            tail = ["--", *paths] if paths else []
            listing = self._run(
                gd, root, "diff-tree", "-r", "--name-status", "-z", ref.tree_sha, now, *tail
            )
            tokens = listing.split("\0")
            pairs = zip(tokens[0::2], tokens[1::2], strict=False)
            changes = [(s, p) for s, p in pairs if s]
            plan = plan_restore(
                changes,
                unsaved=unsaved,
                undeletable={p for s, p in changes if s == "A" and _undeletable(root, p)},
            )
            for rel in plan.delete:
                (root / rel).unlink(missing_ok=True)
            if plan.write:
                self._run(gd, root, "read-tree", ref.tree_sha)
                names = "\0".join(plan.write).encode()
                self._run(gd, root, "checkout-index", "-f", "-z", "--stdin", stdin=names)
        # A file git cannot read now shows no change; without a path filter it is named too.
        untouched = {*plan.untouched, *(() if paths else unsaved)}
        return RestoreReport(
            restored=plan.write,
            removed=plan.delete,
            untouched=tuple(sorted(untouched)),
            undo_ref=undo,
        )

    def _delete_refs(self, gd: Path, refs: list[CheckpointRef]) -> int:
        for r in refs:
            self._run(gd, None, "update-ref", "-d", f"refs/weebot/{r.id}")
        return len(refs)

    def _gc(self, days: int) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        total = 0
        with self._lock:
            for gd in self._all_gitdirs():
                old = [r for r in self._refs(gd) if r.created_at < cutoff]
                if old:
                    total += self._delete_refs(gd, old)
                    self._run(gd, None, "gc", "--prune=now", "-q")
        return total

    def _delete_session(self, session_id: str) -> int:
        with self._lock:
            self._last_turn.pop(session_id, None)
            return sum(
                self._delete_refs(gd, self._refs(gd, session_id)) for gd in self._all_gitdirs()
            )

    # ── port ───────────────────────────────────────────────────────

    async def snapshot(
        self, *, session_id: str, turn_id: str, root: Path, reason: str
    ) -> CheckpointRef | None:
        try:
            return await asyncio.to_thread(self._snapshot, session_id, turn_id, root, reason)
        except (_GitError, OSError, subprocess.SubprocessError):
            logger.warning("file checkpoint failed for session %s", session_id, exc_info=True)
            return None

    async def list(self, session_id: str, limit: int = 50) -> list[CheckpointRef]:
        return await asyncio.to_thread(self._list, session_id, limit)

    async def diff(self, ref: CheckpointRef, *, paths: Sequence[str] = ()) -> str:
        return await asyncio.to_thread(self._diff, ref, paths)

    async def restore(self, ref: CheckpointRef, *, paths: Sequence[str] = ()) -> RestoreReport:
        return await asyncio.to_thread(self._restore, ref, paths)

    async def gc(self, *, older_than_days: int) -> int:
        return await asyncio.to_thread(self._gc, older_than_days)

    async def delete_session(self, session_id: str) -> int:
        return await asyncio.to_thread(self._delete_session, session_id)
