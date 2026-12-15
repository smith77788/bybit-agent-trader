"""Hedge sizing rules, persisted in cycle meta so crash recovery can recompute targets.

``hedge_mode``:
  * ``base``     — delta-neutral in the underlying coin: hedge base units = leg-1 net base units (carry trades);
  * ``notional`` — β-weighted value hedge: hedge notional = β × leg-1 notional (pairs trades).
"""
from __future__ import annotations

from decimal import Decimal

from ..core.math.precision import ceil_to, floor_to, hedge_for_fill
from ..core.types import Instrument, Side
from .state_machine import Cycle, Leg

BASE = "base"
NOTIONAL = "notional"


def leg_net_base(leg: Leg) -> Decimal:
    """Absolute base units held by a leg after base-coin fees and exits."""
    return abs(leg.net_base_delta)


def hedge_target(c: Cycle, leg1: Leg, inst2: Instrument, leg2_price: Decimal | None = None) -> Decimal:
    mode = c.meta.get("hedge_mode", BASE)
    if mode == BASE:
        fee = Decimal(str(c.meta.get("hedge_fee_base", "0")))
        if fee > 0:
            # hedge leg is a spot buy charged in the base coin: gross up so the *net* coins cover leg 1
            return ceil_to(leg_net_base(leg1) / inst2.multiplier / (Decimal(1) - fee), inst2.step)
        qty, _ = hedge_for_fill(inst2, leg_net_base(leg1))
        return qty
    if mode == NOTIONAL:
        beta = Decimal(str(c.meta["beta"]))
        price = leg2_price if leg2_price is not None else Decimal(str(c.meta["leg2_ref_price"]))
        if price <= 0:
            raise ValueError("leg-2 reference price must be positive")
        notional = (leg1.filled_qty - leg1.exit_filled_qty) * leg1.avg_price * abs(beta)
        return floor_to(notional / price, inst2.step)
    raise ValueError(f"unknown hedge mode {mode!r}")


def mirror_exit_qty(c: Cycle, lead: Leg, follow: Leg, inst_f: Instrument) -> Decimal:
    """How much of the follow leg should have been exited given the lead leg's exit progress."""
    if lead.filled_qty <= 0:
        return follow.filled_qty
    if c.meta.get("hedge_mode", BASE) == BASE:
        lead_total = lead.filled_qty * lead.multiplier - (lead.fee_base if lead.side is Side.BUY else 0)
        progress = (lead.exit_filled_qty * lead.multiplier) / lead_total if lead_total > 0 else Decimal(1)
    else:
        progress = lead.exit_filled_qty / lead.filled_qty
    progress = min(progress, Decimal(1))
    return floor_to(follow.filled_qty * progress, inst_f.step)
