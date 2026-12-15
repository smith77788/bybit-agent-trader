"""In-memory L2 order book with sequence integrity.

Levels live in dicts keyed by price; a sorted top-of-book view is materialised into preallocated numpy arrays
only when the book changed since the last read, so per-tick reads do not allocate.

Integrity (Bybit V5 ``orderbook.{depth}.{symbol}``): a ``snapshot`` resets the book; each ``delta`` must carry
``u == last_u + 1`` and a non-decreasing ``seq``. ``u == 1`` is a service-restart snapshot. Any violation marks
the book ``INVALID`` and raises :class:`SequenceGapError`; the book refuses reads until resynchronised.
"""
from __future__ import annotations

import math
from enum import StrEnum
from typing import Any

import numpy as np

from ..errors import SequenceGapError
from ..math.slippage import ExecutionEstimate, walk_levels


class BookState(StrEnum):
    EMPTY = "EMPTY"
    SYNCED = "SYNCED"
    INVALID = "INVALID"


class L2Book:
    __slots__ = ("symbol", "category", "depth", "state", "u", "seq", "ts_ms", "_bids", "_asks", "_dirty",
                 "_bp", "_bs", "_ap", "_as", "_nb", "_na", "strict_sequence", "updates")

    def __init__(self, category: str, symbol: str, depth: int, *, strict_sequence: bool = True) -> None:
        self.category, self.symbol, self.depth = category, symbol, depth
        self.strict_sequence = strict_sequence
        self._bp = np.zeros(depth, dtype=np.float64)
        self._bs = np.zeros(depth, dtype=np.float64)
        self._ap = np.zeros(depth, dtype=np.float64)
        self._as = np.zeros(depth, dtype=np.float64)
        self._bids: dict[float, float] = {}
        self._asks: dict[float, float] = {}
        self.updates = 0
        self.reset()

    # ------------------------------------------------------------------ mutation
    def reset(self) -> None:
        self._bids.clear()
        self._asks.clear()
        self.u = self.seq = self.ts_ms = 0
        self._nb = self._na = 0
        self._dirty = True
        self.state = BookState.EMPTY

    def invalidate(self) -> None:
        self.reset()
        self.state = BookState.INVALID

    @staticmethod
    def _apply_side(side: dict[float, float], rows: list[Any]) -> None:
        for row in rows:
            price, size = float(row[0]), float(row[1])
            if not (math.isfinite(price) and math.isfinite(size)) or price <= 0 or size < 0:
                raise ValueError(f"invalid level {row!r}")
            if size == 0.0:
                side.pop(price, None)
            else:
                side[price] = size

    def load_snapshot(self, bids: list[Any], asks: list[Any], u: int, seq: int, ts_ms: int) -> None:
        self.reset()
        try:
            self._apply_side(self._bids, bids)
            self._apply_side(self._asks, asks)
        except (ValueError, TypeError, IndexError) as exc:
            self.invalidate()
            raise SequenceGapError(f"{self.symbol}: malformed snapshot: {exc}") from exc
        self.u, self.seq, self.ts_ms = u, seq, ts_ms
        self.state = BookState.SYNCED
        self._check_crossed()

    def apply_delta(self, bids: list[Any], asks: list[Any], u: int, seq: int, ts_ms: int) -> bool:
        """Apply a delta. Returns ``False`` for a stale (already applied) update; raises on a gap."""
        if self.state is not BookState.SYNCED:
            raise SequenceGapError(f"{self.symbol}: delta without a valid snapshot")
        if u <= self.u:
            return False
        if (self.strict_sequence and u != self.u + 1) or seq < self.seq:
            expected = self.u + 1
            self.invalidate()
            raise SequenceGapError(f"{self.symbol}: expected u={expected}, got u={u}")
        try:
            self._apply_side(self._bids, bids)
            self._apply_side(self._asks, asks)
        except (ValueError, TypeError, IndexError) as exc:
            self.invalidate()
            raise SequenceGapError(f"{self.symbol}: malformed delta: {exc}") from exc
        self.u, self.seq, self.ts_ms = u, seq, ts_ms
        self._dirty = True
        self.updates += 1
        self._check_crossed()
        return True

    def apply_message(self, msg: dict[str, Any]) -> bool:
        """Apply a raw Bybit WS orderbook message (``type`` snapshot|delta, ``data`` with b/a/u/seq)."""
        data = msg["data"]
        u, seq, ts = int(data["u"]), int(data.get("seq", 0)), int(msg.get("ts", 0))
        if msg.get("type") == "snapshot" or u == 1:
            self.load_snapshot(data["b"], data["a"], u, seq, ts)
            return True
        return self.apply_delta(data["b"], data["a"], u, seq, ts)

    def _check_crossed(self) -> None:
        self._materialise()
        if self._nb and self._na and self._bp[0] >= self._ap[0]:
            self.invalidate()
            raise SequenceGapError(f"{self.symbol}: crossed book")

    # ------------------------------------------------------------------ reads
    def _materialise(self) -> None:
        if not self._dirty:
            return
        nb = min(len(self._bids), self.depth)
        for i, p in enumerate(sorted(self._bids, reverse=True)[:nb]):
            self._bp[i], self._bs[i] = p, self._bids[p]
        na = min(len(self._asks), self.depth)
        for i, p in enumerate(sorted(self._asks)[:na]):
            self._ap[i], self._as[i] = p, self._asks[p]
        self._nb, self._na, self._dirty = nb, na, False

    def _require(self) -> None:
        if self.state is not BookState.SYNCED:
            raise SequenceGapError(f"{self.symbol}: book is {self.state}")
        self._materialise()
        if not self._nb or not self._na:
            raise SequenceGapError(f"{self.symbol}: one-sided book")

    @property
    def valid(self) -> bool:
        return self.state is BookState.SYNCED

    def best_bid(self) -> float:
        self._require()
        return float(self._bp[0])

    def best_ask(self) -> float:
        self._require()
        return float(self._ap[0])

    def mid(self) -> float:
        self._require()
        return (float(self._bp[0]) + float(self._ap[0])) / 2

    def spread_bps(self) -> float:
        self._require()
        mid = (self._bp[0] + self._ap[0]) / 2
        return float((self._ap[0] - self._bp[0]) / mid * 10_000)

    def levels(self, is_bid: bool, n: int) -> tuple[np.ndarray, np.ndarray]:
        """Read-only views (no copy) of the best ``n`` levels."""
        self._require()
        if is_bid:
            k = min(n, self._nb)
            return self._bp[:k], self._bs[:k]
        k = min(n, self._na)
        return self._ap[:k], self._as[:k]

    def depth_qty(self, is_bid: bool, n: int) -> float:
        _, sizes = self.levels(is_bid, n)
        return float(sizes.sum())

    def simulate_execution(self, side_is_buy: bool, target_qty: float) -> ExecutionEstimate:
        """VWAP, slippage (bps vs touch) and available liquidity for an aggressive order of ``target_qty``."""
        self._require()
        if side_is_buy:
            return walk_levels(self._ap, self._as, self._na, target_qty, True)
        return walk_levels(self._bp, self._bs, self._nb, target_qty, False)

    def imbalance(self, n: int) -> float:
        """Static depth imbalance (bid − ask)/(bid + ask) over ``n`` levels, in [−1, 1]."""
        b, a = self.depth_qty(True, n), self.depth_qty(False, n)
        return (b - a) / (b + a) if b + a > 0 else 0.0
