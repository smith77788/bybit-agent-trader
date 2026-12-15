"""Circuit breaker: a set of named trip conditions; any active trip blocks new risk.

Trips block ENTRY and QUOTE orders (and the strategies' scanning) but never risk-reducing orders. Each
condition is re-evaluated by its monitor; a trip clears automatically once its condition clears.
"""
from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from ..ops.logging import get

log = get(__name__)


@dataclass(frozen=True, slots=True)
class Trip:
    name: str
    detail: str
    since: float
    scope: str = "*"          # "*" = whole engine, otherwise a symbol


TripListener = Callable[[Trip, bool], None]


class CircuitBreaker:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._trips: dict[tuple[str, str], Trip] = {}
        self._clock = clock
        self._listeners: list[TripListener] = []

    def on_change(self, fn: TripListener) -> None:
        self._listeners.append(fn)

    def set(self, name: str, active: bool, detail: str = "", scope: str = "*") -> None:
        key = (name, scope)
        if active and key not in self._trips:
            trip = Trip(name, detail, self._clock(), scope)
            self._trips[key] = trip
            log.warning("circuit_breaker_trip", name=name, scope=scope, detail=detail)
            for fn in self._listeners:
                fn(trip, True)
        elif not active and key in self._trips:
            trip = self._trips.pop(key)
            log.info("circuit_breaker_clear", name=name, scope=scope)
            for fn in self._listeners:
                fn(trip, False)

    def blocks(self, symbol: str | None = None, *, names: tuple[str, ...] | None = None) -> list[Trip]:
        out = []
        for (name, scope), trip in self._trips.items():
            if names is not None and name not in names:
                continue
            if scope == "*" or (symbol is not None and scope == symbol):
                out.append(trip)
        return out

    def allows_new_risk(self, symbol: str | None = None) -> bool:
        return not self.blocks(symbol)

    @property
    def active(self) -> list[Trip]:
        return list(self._trips.values())


# ---------------------------------------------------------------- condition monitors
LATENCY = "latency"
CLOCK_DRIFT = "clock_drift"
VOLATILITY = "volatility"
NEG_FUNDING = "negative_funding_window"
STREAM = "stream_integrity"
API_ERRORS = "api_errors"


def check_latency(cb: CircuitBreaker, p95_ms: float, max_ms: float) -> None:
    bad = math.isfinite(p95_ms) and p95_ms > max_ms
    cb.set(LATENCY, bad, f"p95 RTT {p95_ms:.0f} ms > {max_ms:.0f} ms")


def check_drift(cb: CircuitBreaker, drift_ms: float, max_ms: float) -> None:
    cb.set(CLOCK_DRIFT, not math.isfinite(drift_ms) or drift_ms > max_ms, f"clock drift {drift_ms:.0f} ms")


class VolatilityMonitor:
    """Flags a return whose magnitude exceeds ``k`` rolling standard deviations (per symbol)."""

    def __init__(self, cb: CircuitBreaker, k_sigma: float, window: int = 300, cooldown_s: float = 120.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.cb, self.k, self.window, self.cooldown = cb, k_sigma, window, cooldown_s
        self._last: dict[str, float] = {}
        self._rets: dict[str, deque[float]] = {}
        self._tripped_at: dict[str, float] = {}
        self._clock = clock

    def observe(self, symbol: str, price: float) -> None:
        prev = self._last.get(symbol)
        self._last[symbol] = price
        now = self._clock()
        if symbol in self._tripped_at and now - self._tripped_at[symbol] >= self.cooldown:
            del self._tripped_at[symbol]
            self.cb.set(VOLATILITY, False, scope=symbol)
        if prev is None or prev <= 0 or price <= 0:
            return
        r = math.log(price / prev)
        rets = self._rets.setdefault(symbol, deque(maxlen=self.window))
        if len(rets) >= 30:
            mean = sum(rets) / len(rets)
            sd = math.sqrt(sum((x - mean) ** 2 for x in rets) / (len(rets) - 1))
            if sd > 0 and abs(r - mean) > self.k * sd:
                self._tripped_at[symbol] = now
                self.cb.set(VOLATILITY, True, f"{abs(r - mean) / sd:.1f}σ move", scope=symbol)
        rets.append(r)


def check_negative_funding(cb: CircuitBreaker, symbol: str, funding_rate: float, next_funding_ms: int,
                           now_ms: int, guard_s: int) -> None:
    """Block new carry entries in ``symbol`` shortly before a settlement that would charge the short."""
    within = 0 <= next_funding_ms - now_ms <= guard_s * 1000
    cb.set(NEG_FUNDING, within and funding_rate < 0, f"funding {funding_rate:.6f} settles soon", scope=symbol)


class ApiErrorMonitor:
    """Trips when the share of failed exchange calls in a sliding window exceeds ``max_ratio``."""

    def __init__(self, cb: CircuitBreaker, window: int = 50, max_ratio: float = 0.3) -> None:
        self.cb, self.max_ratio = cb, max_ratio
        self._results: deque[bool] = deque(maxlen=window)

    def record(self, ok: bool) -> None:
        self._results.append(ok)
        if len(self._results) >= 10:
            ratio = self._results.count(False) / len(self._results)
            self.cb.set(API_ERRORS, ratio > self.max_ratio, f"{ratio:.0%} API errors")
