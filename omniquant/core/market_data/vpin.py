"""VPIN (Easley, López de Prado & O'Hara 2012) over volume-synchronised buckets.

Trades are classified by aggressor (Bybit ``publicTrade`` reports the taker side ``S``). Each bucket holds
exactly ``V`` quote-currency volume; a trade that overflows a bucket is split across buckets.

    VPIN = Σ_{τ=1..n} |V_τ^S − V_τ^B| / (n · V)
"""
from __future__ import annotations

from collections import deque


class VPIN:
    def __init__(self, bucket_volume: float, window: int = 50) -> None:
        if bucket_volume <= 0 or window <= 0:
            raise ValueError("bucket volume and window must be positive")
        self.V = bucket_volume
        self.window = window
        self._buckets: deque[float] = deque(maxlen=window)   # |S − B| per completed bucket
        self._buy = 0.0
        self._sell = 0.0

    def add_trade(self, quote_volume: float, taker_is_buy: bool) -> int:
        """Add a trade; returns the number of buckets completed by it."""
        if quote_volume <= 0:
            return 0
        completed = 0
        remaining = quote_volume
        while remaining > 0:
            room = self.V - (self._buy + self._sell)
            take = remaining if remaining < room else room
            if taker_is_buy:
                self._buy += take
            else:
                self._sell += take
            remaining -= take
            if self._buy + self._sell >= self.V - 1e-9:
                self._buckets.append(abs(self._sell - self._buy))
                self._buy = self._sell = 0.0
                completed += 1
        return completed

    @property
    def ready(self) -> bool:
        return len(self._buckets) == self.window

    @property
    def value(self) -> float:
        """VPIN in [0, 1]; computed over completed buckets (fewer than ``window`` while warming up)."""
        n = len(self._buckets)
        return sum(self._buckets) / (n * self.V) if n else 0.0

    @property
    def buckets(self) -> int:
        return len(self._buckets)
