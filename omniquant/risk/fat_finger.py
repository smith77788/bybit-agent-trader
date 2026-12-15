"""Anti-loop and fat-finger guard applied to every outgoing order.

* Notional cap per order: min(equity × ``max_single_order_equity_frac``, optional absolute cap). Book-depth
  caps are applied at sizing time by the strategies (they need the book).
* Frequency caps per symbol on a sliding 60 s window: ENTRY orders ≤ ``max_entries``; every other action
  except KILL ≤ ``max_actions``. KILL orders are never throttled — the kill switch must always get through.
"""
from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from decimal import Decimal

from ..core.types import OrderRequest, Purpose


class FatFingerError(RuntimeError):
    pass


class FatFingerGuard:
    def __init__(self, max_entries_per_min: int, max_actions_per_min: int, equity_frac: float,
                 abs_cap_usdt: Decimal = Decimal(0), clock: Callable[[], float] = time.monotonic) -> None:
        self.max_entries, self.max_actions = max_entries_per_min, max_actions_per_min
        self.equity_frac = Decimal(str(equity_frac))
        self.abs_cap = abs_cap_usdt
        self.equity = Decimal(0)
        self._clock = clock
        self._entries: dict[str, deque[float]] = {}
        self._actions: dict[str, deque[float]] = {}

    def set_equity(self, equity: Decimal) -> None:
        self.equity = equity

    @property
    def max_order_usdt(self) -> Decimal:
        cap = self.equity * self.equity_frac
        if self.abs_cap > 0:
            cap = min(cap, self.abs_cap)
        return cap

    def _window(self, store: dict[str, deque[float]], symbol: str) -> deque[float]:
        q = store.setdefault(symbol, deque())
        cutoff = self._clock() - 60.0
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def check(self, req: OrderRequest, ref_price: Decimal) -> None:
        """Raise :class:`FatFingerError` if the order must not be sent; records it otherwise.

        ``ref_price`` is quoted per exchange unit of the instrument, so notional is ``qty × ref_price``.
        """
        if req.purpose is Purpose.KILL:
            return
        notional = req.qty * ref_price
        risk_increasing = req.purpose in (Purpose.ENTRY, Purpose.QUOTE)
        if risk_increasing and notional > self.max_order_usdt:
            raise FatFingerError(f"{req.symbol}: order {notional:.2f} USDT > cap {self.max_order_usdt:.2f}")
        if not risk_increasing and self.equity > 0 and notional > self.equity * 2:
            raise FatFingerError(f"{req.symbol}: {req.purpose} notional {notional:.2f} exceeds 2× equity")
        if req.purpose is Purpose.ENTRY:
            q = self._window(self._entries, req.symbol)
            if len(q) >= self.max_entries:
                raise FatFingerError(f"{req.symbol}: {self.max_entries} entries/min reached")
            q.append(self._clock())
        else:
            q = self._window(self._actions, req.symbol)
            if len(q) >= self.max_actions:
                raise FatFingerError(f"{req.symbol}: {self.max_actions} actions/min reached")
            q.append(self._clock())

    def note_amend(self, symbol: str) -> None:
        q = self._window(self._actions, symbol)
        if len(q) >= self.max_actions:
            raise FatFingerError(f"{symbol}: {self.max_actions} actions/min reached")
        q.append(self._clock())
