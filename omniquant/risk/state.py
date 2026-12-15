"""Process-wide trading state shared by the router and every risk loop."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..core.types import Purpose

RISK_REDUCING = frozenset({Purpose.KILL, Purpose.UNWIND, Purpose.EXIT, Purpose.HEDGE, Purpose.REBALANCE})


@dataclass(slots=True)
class TradingState:
    """``locked`` is SYSTEM_LOCKED: only risk-reducing orders pass until an operator unlocks."""

    locked: bool = False
    lock_reason: str = ""
    killing: bool = False
    paused_strategies: set[str] = field(default_factory=set)

    def allows(self, purpose: Purpose) -> bool:
        if self.killing:
            return purpose is Purpose.KILL
        if self.locked:
            return purpose in RISK_REDUCING
        return True
