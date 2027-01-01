"""Rows that belong to one session and go when it is deleted, in every backend."""

from __future__ import annotations

# (table, column that names the session). A new table with a session column must be added
# here or to the exceptions in tests/unit/fixes/test_dh2_persistence.py.
SESSION_OWNED = (
    ("session_constraints", "session_id"),
    ("correction_records", "session_id"),
    ("commitments", "source_session_id"),
)
