#!/usr/bin/env python3
"""Restore a Weebot SQLite database from a backup created by ``backup.py``.

Usage:
    # Interactive (prompts before overwriting):
    python scripts/restore.py --backup /backup/weebot_sessions_20260728T120000Z.sqlite \
        --dest /data/weebot_sessions.db

    # Force (no prompt):
    python scripts/restore.py --backup <path> --dest <path> --force

Safety:
    - Requires explicit ``--force`` or interactive confirmation.
    - Verifies the backup's ``PRAGMA integrity_check`` before restoring.
    - The destination database is backed up to ``<dest>.pre-restore-bak`` before
      overwriting, so a mistaken restore is recoverable.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

_SIDECARS = ("-wal", "-shm")


class RestoreError(Exception):
    """The restore failed and the destination still holds its old data."""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Restore Weebot SQLite database from a backup.",
    )
    parser.add_argument(
        "--backup", required=True,
        help="Path to the backup .sqlite file.",
    )
    parser.add_argument(
        "--dest", required=True,
        help="Destination path for the restored database (overwrites!).",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Skip confirmation prompt.",
    )
    return parser.parse_args(argv)


def verify_backup(backup_path: Path) -> bool:
    """Run integrity_check on the backup file.

    Returns False rather than raising on a malformed file: this is the
    interlock that stands between a bad backup and an overwritten database, and
    a caller doing `if not verify_backup(...)` gets an exception through it, not
    a False. `PRAGMA integrity_check` raises DatabaseError once a file is
    damaged badly enough, which is exactly the case the interlock exists for.
    """
    try:
        conn = sqlite3.connect(str(backup_path))
    except sqlite3.DatabaseError:
        return False
    try:
        result = conn.execute("PRAGMA integrity_check;").fetchone()
    except sqlite3.DatabaseError:
        return False
    else:
        return bool(result and result[0] == "ok")
    finally:
        conn.close()


def _pre_restore_path(dest_path: Path) -> Path:
    """Choose a pre-restore filename that cannot clobber an existing one.

    The name used to be a fixed ``<dest>.pre-restore-bak``, which made the
    documented recovery path destroy its own source. Restoring that file back
    over the destination -- the whole point of keeping it -- renamed the
    destination *onto* it first, because the derived name was the same path.
    ``shutil.copy2`` then copied the file that had just been overwritten, so the
    undo returned the very data it was meant to undo and the original was gone,
    under the message "Restore completed successfully."

    The common case keeps the documented name; only a collision diverges.
    """
    base = dest_path.with_suffix(dest_path.suffix + ".pre-restore-bak")
    if not any(path.exists() for path in (base, *(_sidecar(base, sfx) for sfx in _SIDECARS))):
        return base

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = dest_path.with_suffix(dest_path.suffix + f".pre-restore-{stamp}.bak")
    counter = 1
    while candidate.exists():
        candidate = dest_path.with_suffix(dest_path.suffix + f".pre-restore-{stamp}-{counter}.bak")
        counter += 1
    return candidate


def _sidecar(path: Path, suffix: str) -> Path:
    """The ``-wal`` or ``-shm`` file SQLite keeps beside *path*."""
    return path.with_name(path.name + suffix)


def _copy_to_temp(backup_path: Path, dest_path: Path) -> Path:
    """Copy *backup_path* into a checked temporary file beside *dest_path*.

    The SQLite backup API also reads rows that are still in the source's own
    ``-wal``, which a plain file copy leaves behind.
    """
    tmp = dest_path.with_name(f"{dest_path.name}.restore-{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    try:
        source = sqlite3.connect(str(backup_path))
        try:
            target = sqlite3.connect(str(tmp))
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        if not verify_backup(tmp):
            raise RestoreError(f"The copy of {backup_path} failed its integrity check")
    except (sqlite3.DatabaseError, RestoreError) as exc:
        for path in (tmp, *(_sidecar(tmp, suffix) for suffix in _SIDECARS)):
            path.unlink(missing_ok=True)
        if isinstance(exc, RestoreError):
            raise
        raise RestoreError(f"Could not copy {backup_path}: {exc}") from exc
    return tmp


def restore(backup_path: Path, dest_path: Path) -> Path | None:
    """Restore *backup_path* to *dest_path*, creating a .pre-restore-bak first.

    The new file is written and checked before the old one is touched, so a
    failed restore leaves the old database as it was and raises RestoreError.

    The old database moves together with its ``-wal`` and ``-shm``. After a
    crash the ``-wal`` holds the newest rows. Left in place it was replayed onto
    the restored file, which then held the old data again, while the
    .pre-restore-bak had lost those rows.

    Returns the path to the backup of the old destination.
    """
    tmp = _copy_to_temp(backup_path, dest_path)
    had_dest = dest_path.exists()
    pre_bak = _pre_restore_path(dest_path)
    moved: list[tuple[Path, Path]] = []
    try:
        for old, new in [
            (dest_path, pre_bak),
            *((_sidecar(dest_path, sfx), _sidecar(pre_bak, sfx)) for sfx in _SIDECARS),
        ]:
            if old.exists():
                old.rename(new)
                moved.append((old, new))
        tmp.rename(dest_path)
    except OSError as exc:
        for old, new in reversed(moved):
            new.rename(old)
        tmp.unlink(missing_ok=True)
        raise RestoreError(f"Could not replace {dest_path}: {exc}") from exc

    if had_dest:
        print(f"Existing database backed up to: {pre_bak}")
    print(f"Restored: {backup_path} -> {dest_path}")
    return pre_bak if had_dest else None


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    backup_path = Path(args.backup).resolve()
    if not backup_path.exists():
        print(f"ERROR: Backup file not found: {backup_path}", file=sys.stderr)
        return 1

    try:
        dest_path = Path(args.dest).resolve()
    except OSError as exc:
        print(f"ERROR: Invalid destination path: {args.dest} — {exc}", file=sys.stderr)
        return 1

    # Advisory
    print("NOTE: Stop the Weebot server before restoring, then restart it after.")
    print("      A running process holding the old inode won't see the new file.")

    # Verify backup integrity first
    if not verify_backup(backup_path):
        print(f"ERROR: Backup failed integrity check: {backup_path}", file=sys.stderr)
        return 2

    # Confirmation
    if not args.force:
        print(f"About to restore: {backup_path}")
        print(f"Destination:     {dest_path}")
        if dest_path.exists():
            print(f"Current size:    {dest_path.stat().st_size / 1024 / 1024:.1f} MiB")
        confirm = input("Proceed? [y/N] ").strip().lower()
        if confirm != "y":
            print("Restore cancelled.")
            return 0

    try:
        restore(backup_path, dest_path)
    except RestoreError as exc:
        print(f"ERROR: {exc}. The existing database was not changed.", file=sys.stderr)
        return 3
    print("Restore completed successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
