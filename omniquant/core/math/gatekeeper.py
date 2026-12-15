"""Strict EV gatekeeper.

    Net_EV = E[Alpha] − Σ Fees_roundtrip − Σ Slippage_L2 − BorrowCost  >  Min_Threshold_Bps

Every term is in basis points of the position's gross notional. A trade is admitted only when the inequality
holds and every input is finite; a missing or non-finite input is a rejection, never a zero.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

HOUR_MS = 3_600_000


@dataclass(frozen=True, slots=True)
class EvBreakdown:
    expected_alpha_bps: float
    fees_bps: float
    slippage_bps: float
    borrow_bps: float
    threshold_bps: float
    notes: tuple[str, ...] = field(default=())

    @property
    def net_ev_bps(self) -> float:
        return self.expected_alpha_bps - self.fees_bps - self.slippage_bps - self.borrow_bps

    @property
    def admitted(self) -> bool:
        terms = (self.expected_alpha_bps, self.fees_bps, self.slippage_bps, self.borrow_bps, self.threshold_bps)
        return all(math.isfinite(t) for t in terms) and self.net_ev_bps > self.threshold_bps


def evaluate(expected_alpha_bps: float, fees_bps: float, slippage_bps: float, borrow_bps: float,
             threshold_bps: float, notes: tuple[str, ...] = ()) -> EvBreakdown:
    if fees_bps < 0 and math.isfinite(fees_bps):
        notes = (*notes, "net maker rebate")
    if slippage_bps < 0 or borrow_bps < 0:
        raise ValueError("slippage and borrow costs cannot be negative")
    return EvBreakdown(expected_alpha_bps, fees_bps, slippage_bps, borrow_bps, threshold_bps, notes)


def fundings_in_window(next_funding_ms: int, interval_min: int, now_ms: int, entry_latency_ms: int,
                       horizon_ms: int) -> int:
    """Number of funding settlements a position opened now will be held through within ``horizon_ms``.

    A settlement counts only if the hedge can be complete before it (``now + entry_latency < settlement``).
    """
    if interval_min <= 0 or horizon_ms <= 0:
        return 0
    step = interval_min * 60_000
    t = next_funding_ms
    while t <= now_ms + entry_latency_ms:
        t += step
    end = now_ms + horizon_ms
    return 0 if t > end else 1 + (end - t) // step


def funding_alpha_bps(rate_per_interval: float, persistence_prob: float, k_intervals: int,
                      captured_intervals: int) -> float:
    """Expected funding income for a short-perp/long-spot carry.

    ``persistence_prob`` is the model's P(funding stays above break-even for all ``k`` intervals). Assuming a
    constant per-interval survival ``q = p^(1/k)``, the i-th captured settlement is received with probability
    ``q^i`` (the first, already accrued rate, with probability 1). The expectation is discounted accordingly.
    """
    if not 0.0 <= persistence_prob <= 1.0 or k_intervals <= 0:
        raise ValueError("invalid persistence inputs")
    if captured_intervals <= 0 or rate_per_interval <= 0:
        return 0.0
    q = persistence_prob ** (1.0 / k_intervals)
    expected_count = sum(q ** i for i in range(captured_intervals))
    return rate_per_interval * 10_000 * expected_count


def annualised_pct(rate_per_interval: float, interval_min: int) -> float:
    if interval_min <= 0:
        return 0.0
    return rate_per_interval * (525_600 / interval_min) * 100


def borrow_cost_bps(hourly_rate: float, borrowed_fraction: float, holding_ms: int) -> float:
    """Interest on the borrowed share of notional over the holding period (UTA spot margin)."""
    if hourly_rate < 0 or not 0.0 <= borrowed_fraction <= 1.0:
        raise ValueError("invalid borrow inputs")
    return hourly_rate * borrowed_fraction * (holding_ms / HOUR_MS) * 10_000
