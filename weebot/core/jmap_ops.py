"""A JMAP ops request as the server will receive it (pure), for the egress check and the adapter.

Atomic Mail ops are a JMAP method-call list with ``$NAME`` placeholders the adapter fills in
before sending. The egress check must judge that filled-in request: it used to search the raw
text for "EmailSubmission", so ``Email$S/set`` with ``S=Submission`` sent mail unasked
(audit 2026-10-29 R02). Both sides fill placeholders with :func:`fill_vars`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

VAR_PATTERN = re.compile(r"\$([A-Z][A-Z0-9_]*)")
# JMAP's only transmit verb; Email/set alone writes a draft.
_SEND_METHOD = "emailsubmission/set"


def fill_vars(raw: str, values: Mapping[str, Any]) -> str:
    """*raw* with each ``$NAME`` that *values* holds replaced; any other ``$NAME`` is left."""
    return VAR_PATTERN.sub(
        lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), raw
    )


def method_names(ops: str) -> list[str] | None:
    """The method name of every call in a JMAP ops list, or None when *ops* is not one."""
    try:
        calls = json.loads(ops)
    except (TypeError, ValueError):
        return None
    if not isinstance(calls, list):
        return None
    names: list[str] = []
    for call in calls:
        if not (isinstance(call, list) and call and isinstance(call[0], str)):
            return None
        names.append(call[0])
    return names


def sends_mail(ops: Any, values: Mapping[str, Any] | None) -> bool:
    """True when the filled-in request submits mail, or cannot be read (fail closed)."""
    text = ops if isinstance(ops, str) else json.dumps(ops)
    names = method_names(fill_vars(text, values if isinstance(values, Mapping) else {}))
    return names is None or any(name.lower() == _SEND_METHOD for name in names)


# atomic_mail JMAP presets that only read. Deliberately an allowlist of reads rather than a
# denylist of sends: ops_file resolves absolute and credential-dir-relative paths before falling
# back to bundled presets (adapters/atomicmail/vendor/.../jmap_request.py), so a denylist on the
# send_mail/reply names would be bypassed by writing the same JSON elsewhere.
READ_PRESETS: frozenset[str] = frozenset({"list_inbox"})


def request_sends_mail(args: Mapping[str, Any]) -> bool:
    """True when an atomic_mail call may submit mail (fails closed on anything unreadable).

    register, help and dry runs never send. A preset outside READ_PRESETS is a send; inline
    ops are judged as the server will receive them. EmailSubmission/set is JMAP's only transmit
    verb; Email/set alone writes a draft.
    """
    if args.get("action") != "jmap_request" or args.get("dry_run"):
        return False
    ops_file = str(args.get("ops_file", "")).strip()
    if ops_file:
        return ops_file.removesuffix(".json") not in READ_PRESETS
    return sends_mail(args.get("ops", ""), args.get("vars"))
