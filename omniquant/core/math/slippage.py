"""L2 depth walk: VWAP, slippage versus the touch and available liquidity for a market-style execution."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol, Sequence


@dataclass(frozen=True, slots=True)
class ExecutionEstimate:
    vwap_price: float          # NaN when nothing is fillable
    slippage_bps: float        # adverse distance of VWAP from the touch, ≥ 0; +inf if not fully fillable
    available_liquidity: float # base quantity available on the walked side (all levels held)
    filled_qty: float

    @property
    def complete(self) -> bool:
        return math.isfinite(self.slippage_bps)


def walk_levels(prices: Sequence[float], sizes: Sequence[float], n: int, target_qty: float,
                is_buy: bool) -> ExecutionEstimate:
    """Walk ``n`` best levels (already sorted best-first) consuming ``target_qty``.

    Slippage is measured against the best price on that side: buying pays above the best ask, selling receives
    below the best bid, both reported as a positive cost in bps.
    """
    if target_qty <= 0:
        raise ValueError("target_qty must be positive")
    available = 0.0
    for i in range(n):
        available += sizes[i]
    if n == 0:
        return ExecutionEstimate(math.nan, math.inf, 0.0, 0.0)
    remaining = target_qty
    notional = 0.0
    for i in range(n):
        take = sizes[i] if sizes[i] < remaining else remaining
        notional += take * prices[i]
        remaining -= take
        if remaining <= 0.0:
            break
    filled = target_qty - max(remaining, 0.0)
    if filled <= 0.0:
        return ExecutionEstimate(math.nan, math.inf, available, 0.0)
    vwap = notional / filled
    touch = prices[0]
    slip = (vwap - touch) / touch * 10_000 if is_buy else (touch - vwap) / touch * 10_000
    if remaining > 1e-12 * target_qty:
        return ExecutionEstimate(vwap, math.inf, available, filled)
    return ExecutionEstimate(vwap, max(slip, 0.0), available, filled)


class DepthSource(Protocol):
    def simulate_execution(self, side_is_buy: bool, target_qty: float) -> ExecutionEstimate: ...

    def mid(self) -> float: ...


def multi_leg_slippage_bps(legs: Sequence[tuple[DepthSource, bool, float]]) -> float:
    """Notional-weighted total slippage across legs, in bps of the *first* leg's notional.

    For a spot/perp carry both legs have equal notional, so this equals the sum of per-leg bps; for unequal
    legs (pairs with β ≠ 1) each leg's cost is scaled by its notional share.
    """
    if not legs:
        raise ValueError("no legs")
    ref_notional = legs[0][2] * legs[0][0].mid()
    if ref_notional <= 0:
        return math.inf
    total_cost = 0.0
    for book, is_buy, qty in legs:
        est = book.simulate_execution(is_buy, qty)
        if not est.complete:
            return math.inf
        total_cost += est.slippage_bps * qty * book.mid()
    return total_cost / ref_notional
