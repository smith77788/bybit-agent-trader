"""Order router: the single path from the engine to the exchange.

For every order: system-lock and circuit-breaker gate → fat-finger/anti-loop guard → ledger row committed
(``PendingSubmit``) → priority rate limiter → gateway. A timed-out write is resolved by querying the exchange
with the deterministic client order id; it is never resent.
"""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from ..core.errors import (ExchangeError, OrderRejectedError, RateLimitedError, RetryableError, TradingLockedError,
                           UnknownOrderStateError)
from ..core.exchange.gateway import ExchangeGateway, ExecutionEvents
from ..core.ids import parse_order_id
from ..core.market_data.rate_limiter import RateLimits
from ..core.market_data.time_sync import LatencyTracker
from ..core.types import Category, Fill, OrderRequest, OrderState, OrderStatus, Purpose
from ..ops.logging import get
from ..risk.circuit_breaker import ApiErrorMonitor, CircuitBreaker
from ..risk.fat_finger import FatFingerGuard
from ..risk.state import TradingState
from .store import Store

log = get(__name__)

RESOLVE_ATTEMPTS = 8


class OrderRouter:
    def __init__(self, gw: ExchangeGateway, store: Store, events: ExecutionEvents, limits: RateLimits,
                 guard: FatFingerGuard, cb: CircuitBreaker, state: TradingState, latency: LatencyTracker,
                 api_errors: ApiErrorMonitor | None = None) -> None:
        self.gw, self.store, self.events, self.limits = gw, store, events, limits
        self.guard, self.cb, self.state, self.latency = guard, cb, state, latency
        self.api_errors = api_errors
        self._persist_tasks: set[asyncio.Task[None]] = set()
        events.on_order(self._on_order)
        events.on_fill(self._on_fill)

    # ------------------------------------------------------------------ persistence of stream events
    def _spawn(self, coro) -> None:  # type: ignore[no-untyped-def]
        t = asyncio.get_running_loop().create_task(coro)
        self._persist_tasks.add(t)
        t.add_done_callback(self._persist_tasks.discard)

    def _on_order(self, st: OrderState) -> None:
        if parse_order_id(st.client_order_id) is not None:
            self._spawn(self.store.update_order(st))

    def _on_fill(self, f: Fill) -> None:
        parsed = parse_order_id(f.client_order_id)
        if parsed is not None:
            self._spawn(self.store.record_fill(f, parsed[0]))

    async def flush(self) -> None:
        if self._persist_tasks:
            await asyncio.gather(*list(self._persist_tasks), return_exceptions=True)

    # ------------------------------------------------------------------ gate
    def _gate(self, req: OrderRequest, ref_price: Decimal) -> None:
        if not self.state.allows(req.purpose):
            raise TradingLockedError(f"{req.purpose} blocked: {self.state.lock_reason or 'kill in progress'}")
        if req.purpose in (Purpose.ENTRY, Purpose.QUOTE) and not self.cb.allows_new_risk(req.symbol):
            trips = ", ".join(t.name for t in self.cb.blocks(req.symbol))
            raise TradingLockedError(f"circuit breaker: {trips}")
        self.guard.check(req, ref_price)

    def _record_api(self, ok: bool) -> None:
        if self.api_errors is not None:
            self.api_errors.record(ok)

    # ------------------------------------------------------------------ writes
    async def submit(self, req: OrderRequest, cycle_id: str, leg: int, attempt: int, ref_price: Decimal) -> OrderState:
        self._gate(req, ref_price)
        await self.store.record_order(req, cycle_id, leg, attempt)
        await self.limits.orders.acquire(req.purpose.priority)
        t0 = time.perf_counter()
        try:
            ack = await self.gw.place_order(req)
        except UnknownOrderStateError:
            self._record_api(False)
            unknown = OrderState(req.client_order_id, req.category, req.symbol, req.side, req.qty,
                                 OrderStatus.UNKNOWN, price=req.price)
            await self.store.update_order(unknown)
            return await self.resolve(req.category, req.symbol, req.client_order_id, req)
        except RateLimitedError as exc:
            self._record_api(False)
            self.limits.orders.penalise(exc.retry_after_s)
            rejected = OrderState(req.client_order_id, req.category, req.symbol, req.side, req.qty,
                                  OrderStatus.REJECTED, price=req.price, reject_reason=str(exc))
            await self.store.update_order(rejected)
            self.events.publish_order(rejected)
            raise
        except OrderRejectedError as exc:
            self._record_api(True)
            rejected = OrderState(req.client_order_id, req.category, req.symbol, req.side, req.qty,
                                  OrderStatus.REJECTED, price=req.price, reject_reason=str(exc))
            await self.store.update_order(rejected)
            self.events.publish_order(rejected)
            return rejected
        except ExchangeError:
            self._record_api(False)
            raise
        self.latency.record((time.perf_counter() - t0) * 1000)
        self._record_api(True)
        latest = self.events.latest(req.client_order_id)
        if latest is None or (not latest.status.final and latest.filled_qty <= ack.filled_qty):
            self.events.publish_order(ack)
        return self.events.latest(req.client_order_id) or ack

    async def resolve(self, category: Category, symbol: str, client_order_id: str,
                      req: OrderRequest | None = None) -> OrderState:
        """Find out what happened to an order whose write timed out. Never resends."""
        delay = 0.05
        for _ in range(RESOLVE_ATTEMPTS):
            seen = self.events.latest(client_order_id)
            if seen is not None and seen.status is not OrderStatus.UNKNOWN:
                return seen
            try:
                await self.limits.rest.acquire(Purpose.HEDGE.priority)
                st = await self.gw.get_order(category, symbol, client_order_id)
            except RetryableError:
                st = None
            if st is not None:
                self.events.publish_order(st)
                return self.events.latest(client_order_id) or st
            await asyncio.sleep(delay)
            delay = min(delay * 2, 1.0)
        # The exchange has no record after repeated queries: the request never reached the matching engine.
        row = await self.store.order_row(client_order_id)
        if row is None:
            raise UnknownOrderStateError(f"{client_order_id}: no ledger row and no exchange record")
        gone = self.store.order_state(row)
        gone.status, gone.reject_reason = OrderStatus.REJECTED, "not found after timeout"
        await self.store.update_order(gone)
        self.events.publish_order(gone)
        return gone

    async def amend_price(self, category: Category, symbol: str, client_order_id: str, price: Decimal) -> bool:
        """Re-price a resting order; returns False if the order is no longer amendable."""
        if not self.state.allows(Purpose.QUOTE) and not self.state.allows(Purpose.EXIT):
            return False
        self.guard.note_amend(symbol)
        await self.limits.orders.acquire(Purpose.QUOTE.priority)
        try:
            await self.gw.amend_order(category, symbol, client_order_id, price=price)
        except OrderRejectedError:
            return False
        except UnknownOrderStateError:
            await self.resolve(category, symbol, client_order_id)
            return False
        return True

    async def cancel(self, category: Category, symbol: str, client_order_id: str,
                     purpose: Purpose = Purpose.UNWIND, wait_s: float = 1.0) -> OrderState | None:
        """Cancel and wait until the order is final; returns its final state (``None`` if unknown to all)."""
        await self.limits.orders.acquire(purpose.priority)
        try:
            await self.gw.cancel_order(category, symbol, client_order_id)
        except OrderRejectedError:
            pass                       # already final (filled/cancelled): fetch below
        except UnknownOrderStateError:
            pass
        st = await self.events.wait(client_order_id, wait_s)
        if st is not None and st.status.final:
            return st
        fresh = await self.gw.get_order(category, symbol, client_order_id)
        if fresh is not None:
            self.events.publish_order(fresh)
        return self.events.latest(client_order_id) or fresh
