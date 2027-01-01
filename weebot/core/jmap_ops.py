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


# The presets that ship with the adapter. These names always mean the shipped text: the adapter
# looks for a file of that name in the credentials folder for any other name only, so the two
# sets below can be trusted by name.
BUNDLED_PRESETS: frozenset[str] = frozenset(
    {"list_inbox", "reply", "send_mail", "send_mail_attachment", "send_mail_blob_attachment"}
)
# Deliberately an allowlist of reads rather than a denylist of sends: any other ops_file may
# hold a send.
READ_PRESETS: frozenset[str] = frozenset({"list_inbox"})
# The presets whose only recipient is $TO.
_TO_PRESETS: frozenset[str] = frozenset(
    {"send_mail", "send_mail_attachment", "send_mail_blob_attachment"}
)


def preset_name(ops_file: Any) -> str | None:
    """The bundled preset *ops_file* names (with or without ``.json``), else None."""
    name = str(ops_file or "").strip().removesuffix(".json")
    return name if name in BUNDLED_PRESETS else None


def _fits_a_string(value: Any) -> bool:
    """True when *value*, put between the quotes of a JSON string, stays inside them.

    Every placeholder in a bundled preset stands between quotes. A value that closes them
    adds method calls or recipients of its own.
    """
    try:
        return isinstance(json.loads(f'"{value}"'), str)
    except ValueError:
        return False


def _fills_cleanly(args: Mapping[str, Any]) -> bool:
    values = args.get("vars") or {}
    return isinstance(values, Mapping) and all(_fits_a_string(v) for v in values.values())


def request_sends_mail(args: Mapping[str, Any]) -> bool:
    """True when an atomic_mail call may submit mail (fails closed on anything unreadable).

    register, help and dry runs never send. A preset outside READ_PRESETS is a send, and so is a
    read preset whose variables reach outside their strings; inline ops are judged as the server
    will receive them. EmailSubmission/set is JMAP's only transmit verb; Email/set alone writes a
    draft.
    """
    if args.get("action") != "jmap_request" or args.get("dry_run"):
        return False
    ops_file = str(args.get("ops_file", "")).strip()
    if ops_file:
        return preset_name(ops_file) not in READ_PRESETS or not _fills_cleanly(args)
    return sends_mail(args.get("ops", ""), args.get("vars"))


def request_is_egress(args: Mapping[str, Any]) -> bool:
    """True when an atomic_mail call can carry data out: a send, an upload, or another account.

    Attachments are uploaded before the request runs, whatever it does. A credentials folder
    the caller picks also picks the server: its file names the address every request goes to.
    """
    if args.get("action") != "jmap_request" or args.get("dry_run"):
        return False
    return bool(args.get("attachments") or args.get("credentials_dir")) or request_sends_mail(args)


def mail_recipient(args: Mapping[str, Any]) -> str | None:
    """The one address this call mails, or None when the request does not pin it down.

    Only a bundled preset puts ``$TO`` in the envelope. Inline ops, another file or a variable
    that reaches outside its string can name ``TO`` and mail someone else.
    """
    if args.get("credentials_dir") or not _fills_cleanly(args):
        return None
    if preset_name(args.get("ops_file")) not in _TO_PRESETS:
        return None
    return str((args.get("vars") or {}).get("TO", "")).strip().lower() or None
