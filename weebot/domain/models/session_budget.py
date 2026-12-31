"""What the human decided about a session's cost limit: one marker in ``context.extra``.

``extra["budget"] = {"grants": n, "refused": bool}``. Each grant is one approval past the hard
limit and allows one more increment of it. It lives in the session, because the answer to a
paused run arrives in a new flow, often in a new process.

Sessions saved before the marker carry ``_budget_grants`` and ``_budget_refused``, so
:func:`budget_state` still reads them. Nothing writes them any more.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

KEY = "budget"
_LEGACY_KEYS = ("_budget_grants", "_budget_refused")


@dataclass(frozen=True)
class BudgetState:
    grants: int = 0
    refused: bool = False

    def allowance(self, hard: float) -> float:
        """The spend allowed now, in USD; 0.0 when *hard* sets no limit."""
        return hard * (1 + self.grants) if hard > 0 else 0.0


class BudgetDecision(Enum):
    ALLOW = "allow"
    ASK = "ask"
    STOP = "stop"


def budget_state(extra: Mapping[str, Any]) -> BudgetState:
    marker = extra.get(KEY)
    if isinstance(marker, Mapping):
        return BudgetState(int(marker.get("grants") or 0), bool(marker.get("refused")))
    return BudgetState(int(extra.get("_budget_grants") or 0), bool(extra.get("_budget_refused")))


def with_grant(extra: Mapping[str, Any]) -> dict[str, Any]:
    """*extra* with one more increment allowed; a yes also ends an earlier refusal."""
    return _with_state(extra, BudgetState(budget_state(extra).grants + 1))


def with_refusal(extra: Mapping[str, Any]) -> dict[str, Any]:
    """*extra* with the user's "no" to more spending; the increments given so far stay."""
    return _with_state(extra, BudgetState(budget_state(extra).grants, refused=True))


def decide_budget(spent: float, hard: float, state: BudgetState) -> BudgetDecision:
    """May the session go on? A refusal counts only at the limit: below it, there is money left."""
    allowance = state.allowance(hard)
    if allowance <= 0 or spent < allowance:
        return BudgetDecision.ALLOW
    return BudgetDecision.STOP if state.refused else BudgetDecision.ASK


def _with_state(extra: Mapping[str, Any], state: BudgetState) -> dict[str, Any]:
    kept = {k: v for k, v in extra.items() if k not in _LEGACY_KEYS}
    return {**kept, KEY: {"grants": state.grants, "refused": state.refused}}
