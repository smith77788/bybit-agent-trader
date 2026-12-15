"""Token-bucket rate limiting with strict priority.

Separate pools exist for REST requests and WebSocket order operations. Waiters are served from a priority
heap: a KILL/UNWIND/HEDGE request is always granted before any queued ENTRY or informational request, even
if the latter has waited longer.
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from collections.abc import Callable

INFO_PRIORITY = 9


class TokenBucket:
    def __init__(self, rate_per_s: float, burst: float, clock: Callable[[], float] = time.monotonic) -> None:
        if rate_per_s <= 0 or burst <= 0:
            raise ValueError("rate and burst must be positive")
        self.rate, self.burst, self._clock = rate_per_s, burst, clock
        self.tokens = burst
        self._ts = clock()

    def _refill(self) -> None:
        now = self._clock()
        self.tokens = min(self.burst, self.tokens + (now - self._ts) * self.rate)
        self._ts = now

    def try_take(self, n: float = 1.0) -> bool:
        self._refill()
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False

    def wait_time(self, n: float = 1.0) -> float:
        self._refill()
        return 0.0 if self.tokens >= n else (n - self.tokens) / self.rate

    def penalise(self, seconds: float) -> None:
        """Exchange said we are rate limited: drain and push the bucket into debt for ``seconds``."""
        self._refill()
        self.tokens = min(self.tokens, 0.0) - seconds * self.rate


class PriorityRateLimiter:
    def __init__(self, bucket: TokenBucket) -> None:
        self.bucket = bucket
        self._heap: list[tuple[int, int, asyncio.Future[None]]] = []
        self._counter = itertools.count()
        self._wakeup: asyncio.TimerHandle | None = None

    @property
    def queued(self) -> int:
        return sum(1 for _, _, f in self._heap if not f.done())

    async def acquire(self, priority: int = INFO_PRIORITY) -> None:
        if not self._heap and self.bucket.try_take():
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (priority, next(self._counter), fut))
        self._dispatch()
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.bucket.tokens += 1.0     # granted but abandoned: give the token back
            raise

    def _dispatch(self) -> None:
        if self._wakeup is not None:
            self._wakeup.cancel()       # no-op when this call *is* the timer firing
            self._wakeup = None
        while self._heap:
            _, _, fut = self._heap[0]
            if fut.done():
                heapq.heappop(self._heap)
                continue
            if not self.bucket.try_take():
                break
            heapq.heappop(self._heap)
            fut.set_result(None)
        if self._heap and self._wakeup is None:
            delay = max(self.bucket.wait_time(), 0.001)
            self._wakeup = asyncio.get_running_loop().call_later(delay, self._dispatch)

    def penalise(self, seconds: float) -> None:
        self.bucket.penalise(seconds)


class RateLimits:
    """Bybit V5 defaults: 600 req / 5 s per IP for REST; order endpoints ~10-20 req/s per UID."""

    def __init__(self, rest_per_s: float = 100.0, rest_burst: float = 50.0,
                 order_per_s: float = 10.0, order_burst: float = 10.0) -> None:
        self.rest = PriorityRateLimiter(TokenBucket(rest_per_s, rest_burst))
        self.orders = PriorityRateLimiter(TokenBucket(order_per_s, order_burst))
