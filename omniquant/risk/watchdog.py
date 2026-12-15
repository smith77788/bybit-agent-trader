"""HardRiskWatchdog and Margin & Collateral Guard: an independent loop that only ever reduces risk.

Risk is measured on *risk equity*, not on raw mark-to-market equity:

    risk_equity = wallet equity − unrealised MTM of fully hedged (base-neutral) cycles

A hedged carry position's mark-to-market moves with the spot/perp basis, which is noise that reverts while the
hedge holds; reacting to it would realise fees and a temporary loss for nothing. Its real risks (lost hedge,
margin) are watched separately below. The reference is a persisted **high-water mark** (never reset daily), so
a profitable day that gives some back does not count as a loss.

Graduated response (fractions of the high-water mark), each level clearing itself on recovery:

  * CAUTION    dd ≥ ``pause``      → no new entries; open cycles keep running.        clears at dd < ``pause_resume``
  * DEFENSIVE  dd ≥ ``defensive``  → also close directional (non-hedged) strategies.   clears at dd < ``defensive_resume``
                                                                                      held for ``cooldown``
  * HARD STOP  dd ≥ ``hard``       → Kill-Switch + SYSTEM_LOCKED (manual unlock).

Catastrophe triggers, independent of drawdown, also go straight to the Kill-Switch: an unhedged net delta above
``max_unhedged`` × equity for longer than ``unhedged_grace``. Margin rate ≥ warn trips the breaker and cuts
hedged cycles proportionally (deeper at crit); free margin below the reserve blocks new risk. 10 consecutive
failures to read the account trip the breaker.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import IntEnum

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


class Level(IntEnum):
    NORMAL = 0
    CAUTION = 1
    DEFENSIVE = 2
    HARD = 3


CAUTION_TRIP = "drawdown_caution"
HWM_KEY = "risk_hwm"
LEVEL_KEY = "risk_level"

DefensiveHook = Callable[[bool, str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class LadderParams:
    pause: Decimal = Decimal("0.005")
    pause_resume: Decimal = Decimal("0.0025")
    defensive: Decimal = Decimal("0.015")
    defensive_resume: Decimal = Decimal("0.0075")
    hard: Decimal = Decimal("0.03")
    cooldown_s: float = 3600.0
    max_unhedged: Decimal = Decimal("0.05")
    unhedged_grace_s: float = 60.0

    @classmethod
    def from_pct(cls, pause: float, defensive: float, hard: float, cooldown_s: float, max_unhedged: float,
                 unhedged_grace_s: float) -> LadderParams:
        d = Decimal
        return cls(d(str(pause)) / 100, d(str(pause)) / 200, d(str(defensive)) / 100, d(str(defensive)) / 200,
                   d(str(hard)) / 100, cooldown_s, d(str(max_unhedged)), unhedged_grace_s)


class HardRiskWatchdog:
    def __init__(self, gw: ExchangeGateway, store: Store, executor: Executor, kill: KillSwitch, cb: CircuitBreaker,
                 state: TradingState, guard: FatFingerGuard, *, ladder: LadderParams, margin_warn: float,
                 margin_crit: float, reserve: float, interval_ms: int,
                 net_delta_usdt: Callable[[], Decimal] = lambda: Decimal(0),
                 hedged_mtm_usdt: Callable[[], Decimal] = lambda: Decimal(0),
                 on_defensive: DefensiveHook | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.gw, self.store, self.ex, self.kill, self.cb = gw, store, executor, kill, cb
        self.state, self.guard = state, guard
        self.p = ladder
        self.warn, self.crit, self.reserve = Decimal(str(margin_warn)), Decimal(str(margin_crit)), Decimal(str(reserve))
        self.interval = interval_ms / 1000
        self.net_delta = net_delta_usdt
        self.hedged_mtm = hedged_mtm_usdt
        self.on_defensive = on_defensive
        self._clock = clock
        self.hwm = Decimal(0)
        self.level = Level.NORMAL
        self.drawdown = Decimal(0)
        self.risk_equity = Decimal(0)
        self.last: WalletSnapshot | None = None
        self.failures = 0
        self._last_cut = 0.0
        self._recovered_since: float | None = None
        self._unhedged_since: float | None = None

    async def load(self) -> None:
        saved = await self.store.get_state(HWM_KEY, {})
        if saved:
            self.hwm = Decimal(str(saved.get("hwm", "0")))
        lvl = int(await self.store.get_state(LEVEL_KEY, 0) or 0)
        if lvl in (Level.CAUTION, Level.DEFENSIVE):
            # re-assert the restrictions that were active before the restart
            await self._set_level(Level(lvl), "restored after restart", persist=False)

    async def rebase(self, reason: str) -> None:
        """Reset the high-water mark to current risk equity (operator action, e.g. after a withdrawal)."""
        self.hwm = self.risk_equity
        await self.store.set_state(HWM_KEY, {"hwm": str(self.hwm), "reason": reason})
        await self.store.risk_event("HWM_REBASE", "warning", {"hwm": str(self.hwm), "reason": reason})
        if self.level in (Level.CAUTION, Level.DEFENSIVE):
            await self._set_level(Level.NORMAL, f"rebase: {reason}")

    async def _set_level(self, new: Level, why: str, persist: bool = True) -> None:
        old = self.level
        self.level = new
        if persist:
            await self.store.set_state(LEVEL_KEY, int(new))
        self.cb.set(CAUTION_TRIP, new >= Level.CAUTION, why)
        if (new >= Level.DEFENSIVE) != (old >= Level.DEFENSIVE) or not persist:
            if self.on_defensive is not None and new != Level.HARD:
                await self.on_defensive(new >= Level.DEFENSIVE, why)
        if new != old:
            await self.store.risk_event("RISK_LEVEL", "critical" if new >= Level.DEFENSIVE else "warning",
                                        {"from": old.name, "to": new.name, "why": why})
            await self.ex.alert("warning" if new < Level.DEFENSIVE else "critical",
                                f"Risk level {old.name} → {new.name}", {"why": why})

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
        self.risk_equity = w.equity - self.hedged_mtm()
        if self.risk_equity > self.hwm:
            self.hwm = self.risk_equity
            await self.store.set_state(HWM_KEY, {"hwm": str(self.hwm)})
        net_delta = self.net_delta()
        await self.store.equity_snapshot(int(now * 1000), w.equity, w.available, w.maintenance_margin_rate,
                                         w.initial_margin_rate, net_delta, self.hwm)
        if self.state.killing:
            return
        # ---- catastrophe: the hedge is not holding
        if w.equity > 0 and abs(net_delta) > self.p.max_unhedged * w.equity:
            self._unhedged_since = self._unhedged_since or now
            if now - self._unhedged_since >= self.p.unhedged_grace_s:
                await self._set_level(Level.HARD, f"unhedged delta {net_delta:.2f} USDT")
                await self.kill.trigger(f"unhedged net delta {net_delta:.2f} USDT for "
                                        f"{now - self._unhedged_since:.0f}s")
                return
        else:
            self._unhedged_since = None
        # ---- drawdown ladder
        self.drawdown = (1 - self.risk_equity / self.hwm) if self.hwm > 0 else Decimal(0)
        dd = self.drawdown
        if dd >= self.p.hard:
            await self._set_level(Level.HARD, f"drawdown {dd:.2%} ≥ {self.p.hard:.2%}")
            await self.kill.trigger(f"hard stop: risk equity {self.risk_equity:.2f} is {dd:.2%} below the "
                                    f"high-water mark {self.hwm:.2f}")
            return
        if dd >= self.p.defensive:
            self._recovered_since = None
            if self.level < Level.DEFENSIVE:
                await self._set_level(Level.DEFENSIVE, f"drawdown {dd:.2%}")
        elif self.level == Level.DEFENSIVE:
            if dd < self.p.defensive_resume:
                self._recovered_since = self._recovered_since or now
                if now - self._recovered_since >= self.p.cooldown_s:
                    await self._set_level(Level.CAUTION if dd >= self.p.pause_resume else Level.NORMAL,
                                          f"recovered to {dd:.2%} for {self.p.cooldown_s:.0f}s")
                    self._recovered_since = None
            else:
                self._recovered_since = None
        elif dd >= self.p.pause and self.level < Level.CAUTION:
            await self._set_level(Level.CAUTION, f"drawdown {dd:.2%}")
        elif self.level == Level.CAUTION and dd < self.p.pause_resume:
            await self._set_level(Level.NORMAL, f"recovered to {dd:.2%}")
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
