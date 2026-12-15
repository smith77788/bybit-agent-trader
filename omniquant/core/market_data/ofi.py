"""Multi-level Order Flow Imbalance (Cont, Kukanov & Stoikov 2014; multi-level form of Xu, Gould & Howison).

For level i between consecutive book states n−1 → n:

    e_n^i = 1{P_n^b ≥ P_{n−1}^b}·q_n^b − 1{P_n^b ≤ P_{n−1}^b}·q_{n−1}^b
          − 1{P_n^a ≤ P_{n−1}^a}·q_n^a + 1{P_n^a ≥ P_{n−1}^a}·q_{n−1}^a

OFI at depth L is Σ_{i<L} e^i accumulated over a rolling time window and normalised by the mean depth, so
values are comparable across symbols. A z-score against the recent distribution flags one-sided flow.
"""
from __future__ import annotations

import math
from collections import deque

import numpy as np

MAX_LEVEL = 10
DEPTHS = (1, 3, 5, 10)


class OFITracker:
    def __init__(self, window_ms: int = 10_000, z_window: int = 600) -> None:
        self.window_ms = window_ms
        self._prev: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None
        self._events: deque[tuple[int, np.ndarray]] = deque()
        self._sum = np.zeros(MAX_LEVEL, dtype=np.float64)
        self._depth_sum = 0.0
        self._depth_n = 0
        self._hist: dict[int, deque[float]] = {d: deque(maxlen=z_window) for d in DEPTHS}

    @staticmethod
    def level_contributions(prev_bp: np.ndarray, prev_bs: np.ndarray, prev_ap: np.ndarray, prev_as: np.ndarray,
                            bp: np.ndarray, bs: np.ndarray, ap: np.ndarray, as_: np.ndarray) -> np.ndarray:
        e = (np.where(bp >= prev_bp, bs, 0.0) - np.where(bp <= prev_bp, prev_bs, 0.0)
             - np.where(ap <= prev_ap, as_, 0.0) + np.where(ap >= prev_ap, prev_as, 0.0))
        return e

    def update(self, ts_ms: int, bp: np.ndarray, bs: np.ndarray, ap: np.ndarray, as_: np.ndarray) -> None:
        n = min(len(bp), len(ap), MAX_LEVEL)
        cur = (np.zeros(MAX_LEVEL), np.zeros(MAX_LEVEL), np.zeros(MAX_LEVEL), np.zeros(MAX_LEVEL))
        cur[0][:n], cur[1][:n], cur[2][:n], cur[3][:n] = bp[:n], bs[:n], ap[:n], as_[:n]
        if self._prev is not None:
            e = self.level_contributions(*self._prev, *cur)
            self._events.append((ts_ms, e))
            self._sum += e
        self._prev = cur
        self._depth_sum += float(cur[1].sum() + cur[3].sum()) / (2 * MAX_LEVEL)
        self._depth_n += 1
        cutoff = ts_ms - self.window_ms
        while self._events and self._events[0][0] < cutoff:
            self._sum -= self._events.popleft()[1]
        for d in DEPTHS:
            self._hist[d].append(self.ofi(d))

    def reset(self) -> None:
        self._prev = None
        self._events.clear()
        self._sum[:] = 0.0

    def ofi(self, depth: int) -> float:
        """Rolling integrated OFI over the first ``depth`` levels, normalised by mean level depth."""
        if not 1 <= depth <= MAX_LEVEL:
            raise ValueError("depth out of range")
        mean_depth = self._depth_sum / self._depth_n if self._depth_n else 0.0
        raw = float(self._sum[:depth].sum())
        return raw / mean_depth if mean_depth > 0 else 0.0

    def zscore(self, depth: int) -> float:
        h = self._hist[depth]
        if len(h) < 30:
            return 0.0
        arr = np.fromiter(h, dtype=np.float64)
        sd = float(arr.std())
        return 0.0 if sd == 0 or not math.isfinite(sd) else (float(arr[-1]) - float(arr.mean())) / sd

    def snapshot(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for d in DEPTHS:
            out[f"ofi_{d}"] = self.ofi(d)
            out[f"ofi_z_{d}"] = self.zscore(d)
        return out
