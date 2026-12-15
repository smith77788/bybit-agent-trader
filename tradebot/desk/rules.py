"""Bybit adaptation of @51bodila's desk/laws.py and desk/rules.py. MIT, see LICENSE.

Instead of Yahoo ADV we cap participation in recent completed Bybit bars. No model
input may raise a hard limit. A 2 ATR stop gap is a stress scenario, not a bound.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

ORDER = {"NO-GO": 0, "GO SMALLER": 1, "GO": 2}


class EntryError(ValueError):
    """A last-moment risk check rejected the order before submission."""


def combine(rule_verdict, model_verdict):
    if rule_verdict not in ORDER or model_verdict not in ORDER:
        return "NO-GO"
    return min(rule_verdict, model_verdict, key=ORDER.get)


def continuous(bars, step):
    return len(bars) >= 20 and step > 0 and all(
        all(math.isfinite(v) for v in (b.open, b.high, b.low, b.close, b.volume))
        and b.volume >= 0 and 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
        and (not i or b.ts - bars[i-1].ts == step) for i, b in enumerate(bars))


def fresh(ts, step, max_age_min):
    """At most one closed interval old. Re-check after slow model/exchange calls."""
    age = time.time() * 1000 - (ts + step)
    return 0 <= age < step and age <= max_age_min * 60_000


@dataclass(frozen=True)
class Limit:
    qty: float
    loss: float
    gap: float
    participation: float
    verdict: str


def limit(bars, qty, entry, stop, atr, equity, fee_bps, risk_pct, instrument):
    if (len(bars) < 20 or not all(math.isfinite(x) and x > 0 for x in
                                (qty, entry, stop, atr, equity, risk_pct)) or
            not math.isfinite(fee_bps) or fee_bps < 0):
        return None
    if any(not math.isfinite(b.volume) or b.volume < 0 for b in bars[-20:]):
        return None
    volume = sum(b.volume for b in bars[-20:]) / 20
    if not math.isfinite(volume) or volume <= 0 or bars[-1].volume <= 0:
        return None
    per_unit = abs(entry - stop) + (entry + stop) * fee_bps / 10000
    gap = per_unit + 2 * atr * (1 + fee_bps / 10000)
    if per_unit <= 0:
        return None
    cap = min(qty, volume * .01, equity * risk_pct / 100 / per_unit, equity * .03 / gap)
    size = instrument.round_qty(cap)
    if size <= 0 or size < instrument.min_qty or size * entry < instrument.min_notional:
        return None
    return Limit(size, size * per_unit, size * gap, size / volume * 100,
                 "GO SMALLER" if size < qty else "GO")
