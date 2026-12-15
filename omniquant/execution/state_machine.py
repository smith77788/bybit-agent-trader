"""Cycle lifecycle. Every transition is validated here and persisted atomically by the store."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from ..core.types import ZERO, Category, Side


class CycleState(StrEnum):
    INIT = "INIT"
    LEG1_PENDING = "LEG1_PENDING"
    LEG1_FILLED = "LEG1_FILLED"
    LEG2_HEDGING = "LEG2_HEDGING"
    HEDGED = "HEDGED"
    EXITING = "EXITING"
    EMERGENCY_UNWIND = "EMERGENCY_UNWIND"
    CLOSED = "CLOSED"

    @property
    def final(self) -> bool:
        return self is CycleState.CLOSED

    @property
    def exposed(self) -> bool:
        """States in which the account may hold an unhedged or hedged position of this cycle."""
        return self not in (CycleState.INIT, CycleState.CLOSED)


S = CycleState
TRANSITIONS: dict[CycleState, frozenset[CycleState]] = {
    S.INIT: frozenset({S.LEG1_PENDING, S.CLOSED}),
    S.LEG1_PENDING: frozenset({S.LEG1_FILLED, S.CLOSED, S.EMERGENCY_UNWIND}),
    S.LEG1_FILLED: frozenset({S.LEG2_HEDGING, S.EMERGENCY_UNWIND}),
    S.LEG2_HEDGING: frozenset({S.HEDGED, S.EMERGENCY_UNWIND}),
    S.HEDGED: frozenset({S.EXITING, S.EMERGENCY_UNWIND}),
    S.EXITING: frozenset({S.CLOSED, S.HEDGED, S.EMERGENCY_UNWIND}),
    S.EMERGENCY_UNWIND: frozenset({S.CLOSED}),
    S.CLOSED: frozenset(),
}


class IllegalTransition(RuntimeError):
    pass


def check(src: CycleState, dst: CycleState) -> None:
    if dst not in TRANSITIONS[src]:
        raise IllegalTransition(f"{src} -> {dst} is not allowed")


@dataclass(slots=True)
class Leg:
    index: int
    category: Category
    symbol: str
    side: Side
    target_qty: Decimal                 # exchange units
    multiplier: Decimal = Decimal(1)    # base units per exchange unit
    filled_qty: Decimal = ZERO          # exchange units, signed by side semantics (always ≥ 0)
    avg_price: Decimal = ZERO
    fee_base: Decimal = ZERO            # fee charged in the base coin (reduces delivered base)
    fee_quote: Decimal = ZERO
    exit_filled_qty: Decimal = ZERO

    @property
    def net_base_delta(self) -> Decimal:
        """Signed base exposure currently held by this leg (after base-coin fees and exits)."""
        held = (self.filled_qty - self.exit_filled_qty) * self.multiplier
        if self.side is Side.BUY:
            return held - self.fee_base
        return -held

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        return {k: (str(v) if isinstance(v, Decimal) else (v.value if hasattr(v, "value") else v))
                for k, v in d.items()}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Leg:
        return cls(index=int(d["index"]), category=Category(d["category"]), symbol=d["symbol"], side=Side(d["side"]),
                   target_qty=Decimal(d["target_qty"]), multiplier=Decimal(d.get("multiplier", "1")),
                   filled_qty=Decimal(d.get("filled_qty", "0")), avg_price=Decimal(d.get("avg_price", "0")),
                   fee_base=Decimal(d.get("fee_base", "0")), fee_quote=Decimal(d.get("fee_quote", "0")),
                   exit_filled_qty=Decimal(d.get("exit_filled_qty", "0")))


@dataclass(slots=True)
class Cycle:
    cycle_id: str
    strategy: str
    state: CycleState
    legs: list[Leg]
    trace_id: str
    entry_ev_bps: float = 0.0
    model_version: str = ""
    opened_ms: int = 0
    updated_ms: int = 0
    closed_ms: int = 0
    realized_pnl: Decimal = ZERO
    version: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    def leg(self, index: int) -> Leg:
        for lg in self.legs:
            if lg.index == index:
                return lg
        raise KeyError(index)

    def base_delta(self, base_of: dict[str, str]) -> dict[str, Decimal]:
        """Net base exposure per underlying coin across legs (``base_of`` maps symbol → coin)."""
        out: dict[str, Decimal] = {}
        for lg in self.legs:
            coin = base_of[lg.symbol]
            out[coin] = out.get(coin, ZERO) + lg.net_base_delta
        return out
