"""Kill-Switch: cancel everything, flatten every position at market, convert the account to USDT, lock.

Order of operations (each step continues even if a previous one partly failed):
  1. ``killing`` flag — every non-KILL order is refused by the router from this instant;
  2. cancel all open orders on spot and linear;
  3. force-close every open cycle with taker orders (both legs concurrently per cycle);
  4. close any remaining linear position on the account (reduce-only market);
  5. sell every non-USDT spot balance that is tradeable against USDT;
  6. persist SYSTEM_LOCKED — trading resumes only after an explicit operator unlock.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal

from ..core.errors import ExchangeError
from ..core.exchange.gateway import ExchangeGateway
from ..core.exchange.instruments import InstrumentRegistry
from ..core.ids import CycleIdFactory, order_id
from ..core.math.precision import floor_to
from ..core.types import Category, OrderRequest, OrderType, Purpose, Side
from ..execution.executor import AlertFn, Executor
from ..execution.router import OrderRouter
from ..execution.store import Store
from ..ops.logging import get
from .state import TradingState

log = get(__name__)

LOCK_KEY = "SYSTEM_LOCKED"


@dataclass(slots=True)
class KillReport:
    reason: str
    cancelled: list[str] = field(default_factory=list)
    cycles_closed: list[str] = field(default_factory=list)
    positions_closed: list[str] = field(default_factory=list)
    coins_sold: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.errors


async def lock_system(store: Store, state: TradingState, reason: str) -> None:
    state.locked, state.lock_reason = True, reason
    await store.set_state(LOCK_KEY, {"locked": True, "reason": reason})


async def unlock_system(store: Store, state: TradingState, operator: str) -> None:
    state.locked, state.lock_reason, state.killing = False, "", False
    await store.set_state(LOCK_KEY, {"locked": False, "reason": "", "unlocked_by": operator})
    await store.risk_event("UNLOCK", "info", {"operator": operator})


async def load_lock(store: Store, state: TradingState) -> None:
    saved = await store.get_state(LOCK_KEY, {"locked": False})
    state.locked, state.lock_reason = bool(saved.get("locked")), str(saved.get("reason", ""))


class KillSwitch:
    def __init__(self, gw: ExchangeGateway, router: OrderRouter, executor: Executor, store: Store,
                 registry: InstrumentRegistry, state: TradingState, alert: AlertFn) -> None:
        self.gw, self.router, self.ex, self.store = gw, router, executor, store
        self.registry, self.state, self.alert = registry, state, alert
        self._ids = CycleIdFactory()
        self._running = asyncio.Lock()

    async def trigger(self, reason: str) -> KillReport:
        async with self._running:
            report = KillReport(reason)
            self.state.killing = True
            await lock_system(self.store, self.state, f"kill: {reason}")
            await self.store.risk_event("KILL", "critical", {"reason": reason})
            log.critical("kill_switch", reason=reason)
            for cat in (Category.LINEAR, Category.SPOT):
                try:
                    await self.gw.cancel_all(cat)
                    report.cancelled.append(cat.value)
                except ExchangeError as exc:
                    report.errors.append(f"cancel_all {cat}: {exc}")
            cycles = await self.store.open_cycles()
            results = await asyncio.gather(*(self.ex.force_close(c, f"kill: {reason}", Purpose.KILL) for c in cycles),
                                           return_exceptions=True)
            for c, res in zip(cycles, results):
                if isinstance(res, BaseException):
                    report.errors.append(f"cycle {c.cycle_id}: {res}")
                else:
                    report.cycles_closed.append(c.cycle_id)
            await self._close_residual_positions(report)
            await self._sell_coins(report)
            await self.alert("critical", "Kill-Switch executed", {
                "reason": reason, "cycles": len(report.cycles_closed), "positions": report.positions_closed,
                "coins": report.coins_sold, "errors": report.errors})
            return report

    async def _market(self, category: Category, symbol: str, side: Side, qty: Decimal, ref: Decimal,
                      tag: str) -> None:
        cid = order_id(self._ids.new("k"), 0, Purpose.KILL, 0)
        req = OrderRequest(cid, category, symbol, side, OrderType.MARKET, qty, Purpose.KILL,
                           reduce_only=category is Category.LINEAR)
        await self.router.submit(req, f"kill-{tag}", 0, 0, ref)

    async def _close_residual_positions(self, report: KillReport) -> None:
        try:
            positions = await self.gw.positions()
        except ExchangeError as exc:
            report.errors.append(f"positions: {exc}")
            return
        for pos in positions:
            if pos.size == 0:
                continue
            inst = self.registry.maybe(Category.LINEAR, pos.symbol)
            qty = abs(pos.size) / (inst.multiplier if inst else Decimal(1))
            if inst is not None:
                qty = floor_to(qty, inst.step)
            side = Side.SELL if pos.size > 0 else Side.BUY
            try:
                await self._market(Category.LINEAR, pos.symbol, side, qty, pos.mark_price, "pos")
                report.positions_closed.append(pos.symbol)
            except Exception as exc:   # keep going: one stuck symbol must not stop the rest
                report.errors.append(f"close {pos.symbol}: {exc}")

    async def _sell_coins(self, report: KillReport) -> None:
        try:
            wallet = await self.gw.wallet()
        except ExchangeError as exc:
            report.errors.append(f"wallet: {exc}")
            return
        tickers = {}
        try:
            tickers = {t.symbol: t for t in await self.gw.tickers(Category.SPOT)}
        except ExchangeError as exc:
            report.errors.append(f"tickers: {exc}")
        for coin, bal in wallet.coins.items():
            if coin == "USDT" or bal <= 0:
                continue
            inst = self.registry.maybe(Category.SPOT, f"{coin}USDT")
            if inst is None or not inst.trading:
                continue
            qty = floor_to(min(bal, inst.max_qty), inst.step)
            tk = tickers.get(inst.symbol)
            ref = tk.bid if tk else Decimal(0)
            if qty < inst.min_qty or (ref > 0 and qty * ref < inst.min_notional):
                continue   # dust the exchange will not trade
            try:
                await self._market(Category.SPOT, inst.symbol, Side.SELL, qty, ref, "coin")
                report.coins_sold.append(coin)
            except Exception as exc:
                report.errors.append(f"sell {coin}: {exc}")
