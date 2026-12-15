"""Exchange gateway contract used by execution, risk and strategies.

Order writes are asynchronous acknowledgements: the authoritative order and fill state arrives through the
private stream and is dispatched by :class:`ExecutionEvents`. A write that times out raises
:class:`UnknownOrderStateError` and must be resolved with :meth:`ExchangeGateway.get_order`, never resent.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from decimal import Decimal
from typing import Protocol

from ..math.fees import FeeRate
from ..market_data.sequence_guard import RestSnapshot
from ..types import (Category, Fill, Instrument, OrderRequest, OrderState, PositionSnapshot, TickerSnapshot,
                     WalletSnapshot)


class ExchangeGateway(Protocol):
    async def server_time_ms(self) -> int: ...

    async def instruments(self, category: Category) -> list[Instrument]: ...

    async def tickers(self, category: Category) -> list[TickerSnapshot]: ...

    async def orderbook(self, category: Category, symbol: str, depth: int) -> RestSnapshot: ...

    async def fee_rates(self, category: Category) -> dict[str, FeeRate]: ...

    async def wallet(self) -> WalletSnapshot: ...

    async def positions(self) -> list[PositionSnapshot]: ...

    async def spot_borrow_hourly_rate(self, coin: str) -> Decimal: ...

    async def place_order(self, req: OrderRequest) -> OrderState: ...

    async def amend_order(self, category: Category, symbol: str, client_order_id: str, *,
                          price: Decimal | None = None, qty: Decimal | None = None) -> None: ...

    async def cancel_order(self, category: Category, symbol: str, client_order_id: str) -> None: ...

    async def cancel_all(self, category: Category, symbol: str | None = None) -> None: ...

    async def get_order(self, category: Category, symbol: str, client_order_id: str) -> OrderState | None: ...

    async def open_orders(self, category: Category) -> list[OrderState]: ...

    async def recent_fills(self, category: Category, client_order_id: str) -> list[Fill]: ...


OrderListener = Callable[[OrderState], None]
FillListener = Callable[[Fill], None]


class ExecutionEvents:
    """Fan-out of private-stream order/fill events plus awaitable waits for a specific order."""

    def __init__(self) -> None:
        self._order_listeners: list[OrderListener] = []
        self._fill_listeners: list[FillListener] = []
        self._latest: dict[str, OrderState] = {}
        self._waiters: dict[str, list[asyncio.Event]] = {}

    def on_order(self, fn: OrderListener) -> None:
        self._order_listeners.append(fn)

    def on_fill(self, fn: FillListener) -> None:
        self._fill_listeners.append(fn)

    def latest(self, client_order_id: str) -> OrderState | None:
        return self._latest.get(client_order_id)

    def publish_order(self, st: OrderState) -> None:
        prev = self._latest.get(st.client_order_id)
        if prev is not None and prev.status.final and not st.status.final:
            return    # out-of-order stale update after a final state
        if prev is not None and st.filled_qty < prev.filled_qty:
            return    # never move filled quantity backwards
        self._latest[st.client_order_id] = st
        for fn in self._order_listeners:
            fn(st)
        for ev in self._waiters.get(st.client_order_id, []):
            ev.set()

    def publish_fill(self, f: Fill) -> None:
        for fn in self._fill_listeners:
            fn(f)

    async def wait(self, client_order_id: str, timeout_s: float) -> OrderState | None:
        """Wait for the next update of ``client_order_id`` (or return at once if it is already final)."""
        cur = self._latest.get(client_order_id)
        if cur is not None and cur.status.final:
            return cur
        ev = asyncio.Event()
        self._waiters.setdefault(client_order_id, []).append(ev)
        try:
            await asyncio.wait_for(ev.wait(), timeout_s)
        except (TimeoutError, asyncio.TimeoutError):
            pass
        finally:
            lst = self._waiters.get(client_order_id, [])
            if ev in lst:
                lst.remove(ev)
            if not lst:
                self._waiters.pop(client_order_id, None)
        return self._latest.get(client_order_id)

    def forget(self, client_order_id: str) -> None:
        self._latest.pop(client_order_id, None)
