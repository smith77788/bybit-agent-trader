"""Time Sync Daemon and latency estimator.

Every ``interval_s`` the server clock is sampled; the offset is estimated NTP-style as
``server − (t_send + t_recv)/2``. Round-trip times of every exchange call feed a rolling window used for
latency-aware timeouts (p95) and the circuit breaker.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable

import numpy as np

from ...ops.logging import get

log = get(__name__)

ServerTimeFn = Callable[[], Awaitable[int]]
DriftListener = Callable[[float], None]


def wall_ms() -> float:
    return time.time_ns() / 1_000_000


class LatencyTracker:
    def __init__(self, window: int = 512) -> None:
        self._rtts: deque[float] = deque(maxlen=window)

    def record(self, rtt_ms: float) -> None:
        if rtt_ms >= 0:
            self._rtts.append(rtt_ms)

    def percentile(self, q: float) -> float:
        if not self._rtts:
            return float("nan")
        return float(np.percentile(np.fromiter(self._rtts, dtype=np.float64), q))

    @property
    def p50(self) -> float:
        return self.percentile(50)

    @property
    def p95(self) -> float:
        return self.percentile(95)

    @property
    def samples(self) -> int:
        return len(self._rtts)

    def adaptive_timeout_ms(self, spec_ms: int, safety_ms: int) -> int:
        """max(spec, 2·p95 + safety): never tighter than physically achievable from this host."""
        p95 = self.p95
        if p95 != p95:   # NaN: no samples yet
            return spec_ms
        return max(spec_ms, int(2 * p95 + safety_ms))


class TimeSync:
    def __init__(self, server_time: ServerTimeFn, interval_s: float = 30.0, latency: LatencyTracker | None = None,
                 clock_ms: Callable[[], float] = wall_ms) -> None:
        self._server_time = server_time
        self.interval_s = interval_s
        self.latency = latency or LatencyTracker()
        self._clock = clock_ms
        self.offset_ms = 0.0
        self.last_sync_ms = 0.0
        self.synced = False
        self._listeners: list[DriftListener] = []

    def on_drift(self, fn: DriftListener) -> None:
        self._listeners.append(fn)

    @property
    def drift_ms(self) -> float:
        return abs(self.offset_ms)

    def server_now_ms(self) -> int:
        return int(self._clock() + self.offset_ms)

    async def sample(self) -> float:
        t0 = self._clock()
        server = await self._server_time()
        t1 = self._clock()
        self.latency.record(t1 - t0)
        self.offset_ms = server - (t0 + t1) / 2
        self.last_sync_ms = t1
        self.synced = True
        for fn in self._listeners:
            fn(self.drift_ms)
        return self.offset_ms

    async def run(self) -> None:
        while True:
            try:
                await self.sample()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.synced = False
                log.warning("time_sync_failed", error=str(exc))
                for fn in self._listeners:
                    fn(float("inf"))
            await asyncio.sleep(self.interval_s)
