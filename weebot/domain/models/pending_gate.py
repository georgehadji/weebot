"""Which gate a waiting session is paused at: one marker in ``context.extra`` (audit M5, T14).

A flow pauses for a human at a *gate*: plan review, product clarification, the inbound-mail and
constraint gates, tool approval. The reply is routed by which gate it was, so the marker is
``extra["pending_gate"] = {"kind": ...}``. It used to be three unrelated keys
(``plan_pending_approval``, ``_product_gate_pending``, ``_user_gate_pending``) that the router
read in a fixed priority order.

Sessions saved before the marker carry those keys, so :func:`pending_gate` still reads them and
:func:`without_gate` clears them too. Nothing writes them any more.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

KEY = "pending_gate"

PLAN_APPROVAL = "plan_approval"
PRODUCT_CLARIFICATION = "product_clarification"
# The user gates (what ``_user_gate_pending`` held): the answer is an approve/decline.
TOOL_APPROVAL = "tool_approval"
INBOUND_MAIL = "inbound_mail"
CONSTRAINT = "constraint"

_LEGACY_KEYS = ("_product_gate_pending", "plan_pending_approval", "_user_gate_pending")


def pending_gate(extra: Mapping[str, Any]) -> str | None:
    """The kind of gate the session is waiting at, or None.

    The marker wins; otherwise the legacy flags are read in the order the router always used
    (product gate, plan approval, then a user gate).
    """
    gate = extra.get(KEY)
    if isinstance(gate, Mapping) and gate.get("kind"):
        return str(gate["kind"])
    if extra.get("_product_gate_pending"):
        return PRODUCT_CLARIFICATION
    if extra.get("plan_pending_approval"):
        return PLAN_APPROVAL
    legacy = extra.get("_user_gate_pending")
    return str(legacy) if legacy else None


def with_gate(extra: Mapping[str, Any], kind: str) -> dict[str, Any]:
    """*extra* with the session paused at *kind* (and no legacy flag left to disagree)."""
    return {**without_gate(extra), KEY: {"kind": kind}}


def without_gate(extra: Mapping[str, Any]) -> dict[str, Any]:
    """*extra* with no gate pending, legacy flags included."""
    return {k: v for k, v in extra.items() if k != KEY and k not in _LEGACY_KEYS}
