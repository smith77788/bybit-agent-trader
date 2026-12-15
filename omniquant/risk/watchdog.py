"""HardRiskWatchdog and Margin & Collateral Guard: an independent loop that only ever reduces risk.

Every ``interval`` the account equity is read from the exchange (never from local state):
  * the UTC-day peak is tracked and persisted; equity ≤ peak × (1 − MAX_DAILY_LOSS_PCT) → Kill-Switch and
    SYSTEM_LOCKED (manual unlock required);
  * maintenance-margin rate ≥ warn → circuit-breaker trip (no new risk) and a proportional cut of every
    hedged cycle; ≥ crit → a deeper cut; free margin below the reserve → no new risk;
  * an equity snapshot (with the engine's net delta) is written for observability.
A failure to read the account for 10 consecutive cycles is itself treated as a breach of the data link and
trips the breaker.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from decimal import Decimal

from ..core.errors import ExchangeError
from ..core.exchange.gateway import ExchangeGateway
from ..core.types import WalletSnapshot
from ..execution.executor import Executor
from ..execution.state_machine import CycleState
from ..execution.store import Store
from ..ops.logging import get
from .circuit_breaker import CircuitBreaker
from .fat_finger import FatFingerGuard
from .killswitch import KillSwitch
from .state import TradingState

log = get(__name__)

MARGIN_TRIP = "margin"
RESERVE_TRIP = "free_margin_reserve"
ACCOUNT_TRIP = "account_unreadable"


def utc_day(ts_s: float) -> int:
    return int(ts_s // 86_400)


class HardRiskWatchdog:
    def __init__(self, gw: ExchangeGateway, store: Store, executor: Executor, kill: KillSwitch, cb: CircuitBreaker,
                 state: TradingState, guard: FatFingerGuard, *, max_daily_loss_pct: float, margin_warn: float,
                 margin_crit: float, reserve: float, interval_ms: int,
                 net_delta_usdt: Callable[[], Decimal] = lambda: Decimal(0),
                 clock: Callable[[], float] = time.time) -> None:
        self.gw, self.store, self.ex, self.kill, self.cb = gw, store, executor, kill, cb
        self.state, self.guard = state, guard
        self.max_loss = Decimal(str(max_daily_loss_pct)) / 100
        self.warn, self.crit, self.reserve = Decimal(str(margin_warn)), Decimal(str(margin_crit)), Decimal(str(reserve))
        self.interval = interval_ms / 1000
        self.net_delta = net_delta_usdt
        self._clock = clock
        self.day = -1
        self.day_peak = Decimal(0)
        self.last: WalletSnapshot | None = None
        self.failures = 0
        self._last_cut = 0.0

    async def load(self) -> None:
        saved = await self.store.get_state("day_peak", {})
        if saved and int(saved.get("day", -1)) == utc_day(self._clock()):
            self.day, self.day_peak = int(saved["day"]), Decimal(saved["peak"])

    async def check_once(self) -> None:
        try:
            w = await self.gw.wallet()
        except ExchangeError as exc:
            self.failures += 1
            log.warning("watchdog_wallet_failed", error=str(exc), streak=self.failures)
            self.cb.set(ACCOUNT_TRIP, self.failures >= 10, "account unreadable")
            return
        self.failures = 0
        self.cb.set(ACCOUNT_TRIP, False)
        self.last = w
        self.guard.set_equity(w.equity)
        now = self._clock()
        today = utc_day(now)
        if today != self.day:
            self.day, self.day_peak = today, w.equity
            await self.store.set_state("day_peak", {"day": today, "peak": str(w.equity)})
        elif w.equity > self.day_peak:
            self.day_peak = w.equity
            await self.store.set_state("day_peak", {"day": today, "peak": str(w.equity)})
        await self.store.equity_snapshot(int(now * 1000), w.equity, w.available, w.maintenance_margin_rate,
                                         w.initial_margin_rate, self.net_delta(), self.day_peak)
        floor = self.day_peak * (1 - self.max_loss)
        if self.day_peak > 0 and w.equity <= floor and not self.state.killing:
            reason = (f"daily drawdown: equity {w.equity:.2f} ≤ {floor:.2f} "
                      f"({self.max_loss * 100:.2f}% below peak {self.day_peak:.2f})")
            await self.kill.trigger(reason)
            return
        await self._margin(w, now)

    async def _margin(self, w: WalletSnapshot, now: float) -> None:
        mmr = w.maintenance_margin_rate
        self.cb.set(MARGIN_TRIP, mmr >= self.warn, f"MMR {mmr:.2%}")
        free = w.available / w.equity if w.equity > 0 else Decimal(0)
        self.cb.set(RESERVE_TRIP, free < self.reserve, f"free margin {free:.1%} < {self.reserve:.0%}")
        if mmr < self.warn or now - self._last_cut < 5.0:
            return
        fraction = Decimal("0.5") if mmr >= self.crit else Decimal("0.25")
        self._last_cut = now
        await self.store.risk_event("MARGIN", "critical" if mmr >= self.crit else "warning",
                                    {"mmr": str(mmr), "cut": str(fraction)})
        await self.ex.alert("critical", "Margin Guard: reducing exposure", {"mmr": f"{mmr:.2%}",
                                                                              "cut": f"{fraction:.0%}"})
        cycles = [c for c in await self.store.open_cycles() if c.state is CycleState.HEDGED]
        await asyncio.gather(*(self.ex.reduce(c, fraction, f"margin guard MMR {mmr:.2%}") for c in cycles),
                             return_exceptions=True)

    async def run(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("watchdog_error", error=str(exc))
            await asyncio.sleep(max(0.0, self.interval - (time.monotonic() - started)))
