"""Reconciliation loop: every ``interval`` compare local cycle state with the exchange and repair drift.

Local truth is the fills of each cycle's orders. Exchange truth is ``/v5/position/list`` (linear) and the
UTA wallet (spot coins). For each linear symbol used by the engine:

    expected_perp = Σ cycles' signed net exposure of that perp leg   (base units)
    actual_perp   = exchange position size                            (base units)

A difference above the dust threshold (valued in USDT) first triggers a refresh of every live order of the
affected cycles (a missed WS event is the common cause). If the difference persists, the perp side is brought
back to the delta-neutral target with a REBALANCE order on the owning cycle (the spot side is the asset
that is actually held, so the hedge follows it). A spot shortfall (coins missing versus local state) is
reported as critical and the owning cycles are force-closed.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

from ..core.errors import ExchangeError
from ..core.exchange.gateway import ExchangeGateway
from ..core.exchange.instruments import InstrumentRegistry
from ..core.ids import parse_order_id
from ..core.types import ZERO, Category, Purpose, Side
from ..execution.executor import Executor
from ..execution.state_machine import Cycle, CycleState
from ..execution.store import LIVE_STATUSES, Store
from ..ops.logging import get

log = get(__name__)

STABLE = (CycleState.HEDGED,)


class Reconciler:
    def __init__(self, gw: ExchangeGateway, store: Store, executor: Executor, registry: InstrumentRegistry,
                 dust_usdt: Decimal, interval_s: float) -> None:
        self.gw, self.store, self.ex, self.registry = gw, store, executor, registry
        self.dust, self.interval = dust_usdt, interval_s
        self.runs = 0
        self.repairs = 0
        self._suspect: dict[str, int] = {}

    async def _expected(self, cycles: list[Cycle]) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
        perp: dict[str, Decimal] = {}
        spot: dict[str, Decimal] = {}
        for c in cycles:
            for leg in c.legs:
                self.ex.refresh_leg(c, leg)
                inst = self.registry.get(leg.category, leg.symbol)
                if leg.category is Category.LINEAR:
                    external = Decimal(str(c.meta.get("external", {}).get(leg.symbol, "0")))
                    perp[leg.symbol] = perp.get(leg.symbol, ZERO) + leg.net_base_delta + external
                else:
                    spot[inst.base] = spot.get(inst.base, ZERO) + leg.net_base_delta
        return perp, spot

    async def _refresh_orders(self, cycles: list[Cycle]) -> None:
        for c in cycles:
            for row in await self.store.orders_for_cycle(c.cycle_id):
                if row["status"] not in LIVE_STATUSES:
                    continue
                st = self.store.order_state(row)
                fresh = await self.gw.get_order(st.category, st.symbol, st.client_order_id)
                if fresh is not None:
                    self.ex.router.events.publish_order(fresh)
                    parsed = parse_order_id(st.client_order_id)
                    if parsed is not None:
                        leg = c.leg(parsed[1])
                        self.ex._track(c.cycle_id, parsed[1], fresh, is_exit=fresh.side is not leg.side)

    async def run_once(self) -> dict[str, Decimal]:
        """Returns the residual mismatch per symbol (USDT) after any repair."""
        self.runs += 1
        cycles = [c for c in await self.store.open_cycles() if c.state in STABLE]
        if not cycles:
            return {}
        expected_perp, expected_spot = await self._expected(cycles)
        positions = {p.symbol: p for p in await self.gw.positions()}
        wallet = await self.gw.wallet()
        mismatches: dict[str, Decimal] = {}
        for symbol, expected in expected_perp.items():
            pos = positions.get(symbol)
            actual = pos.size if pos else ZERO
            price = pos.mark_price if pos and pos.mark_price > 0 else self._price(cycles, symbol)
            diff_usdt = abs(expected - actual) * price
            if diff_usdt > self.dust:
                mismatches[symbol] = diff_usdt
        for coin, expected in expected_spot.items():
            held = wallet.coins.get(coin, ZERO)
            if held + self._coin_step(coin) < expected:
                await self.store.risk_event("RECON", "critical", {"coin": coin, "expected": str(expected),
                                                                  "held": str(held)})
                await self.ex.alert("critical", f"Reconciliation: {coin} spot shortfall",
                                    {"expected": str(expected), "held": str(held)})
                for c in cycles:
                    if any(self.registry.get(lg.category, lg.symbol).base == coin for lg in c.legs):
                        await self.ex.force_close(c, f"spot shortfall {coin}")
        action = "none"
        if mismatches:
            await self._refresh_orders(cycles)
            expected_perp, _ = await self._expected(cycles)
            positions = {p.symbol: p for p in await self.gw.positions()}
            for symbol in list(mismatches):
                pos = positions.get(symbol)
                actual = pos.size if pos else ZERO
                price = pos.mark_price if pos and pos.mark_price > 0 else self._price(cycles, symbol)
                diff = expected_perp.get(symbol, ZERO) - actual
                if abs(diff) * price <= self.dust:
                    mismatches.pop(symbol)
                    continue
                self._suspect[symbol] = self._suspect.get(symbol, 0) + 1
                if self._suspect[symbol] >= 2:     # persisted across two runs → repair
                    await self._repair(cycles, symbol, diff)
                    action = f"rehedge {symbol} {diff}"
                    self._suspect.pop(symbol, None)
        for symbol in [s for s in self._suspect if s not in mismatches]:
            self._suspect.pop(symbol, None)
        await self.store.reconciliation({k: str(v) for k, v in expected_perp.items()},
                                        {k: str(p.size) for k, p in positions.items()},
                                        sum(mismatches.values(), ZERO), action)
        return mismatches

    async def _repair(self, cycles: list[Cycle], symbol: str, diff: Decimal) -> None:
        """Exchange perp exposure differs from local by ``diff`` base units (expected − actual).

        The difference happened outside our orders (ADL, liquidation, manual action), so it is first booked on
        the owning cycle as an external adjustment, then traded back to restore the hedge.
        """
        owner = max((c for c in cycles if any(lg.symbol == symbol and lg.category is Category.LINEAR
                                              for lg in c.legs)),
                    key=lambda c: abs(next(lg for lg in c.legs if lg.category is Category.LINEAR).net_base_delta))
        leg = next(lg for lg in owner.legs if lg.category is Category.LINEAR and lg.symbol == symbol)
        inst = self.registry.get(Category.LINEAR, symbol)
        side = Side.BUY if diff > 0 else Side.SELL
        qty = abs(diff) / inst.multiplier
        self.repairs += 1
        external = owner.meta.setdefault("external", {})
        external[symbol] = str(Decimal(str(external.get(symbol, "0"))) - diff)
        await self.store.risk_event("RECON", "warning", {"symbol": symbol, "diff_base": str(diff)})
        await self.ex.alert("warning", f"Reconciliation re-hedge {symbol}", {"diff_base": str(diff)})
        p = self.ex.params()
        async with self.ex.lock(owner.cycle_id):
            await self.ex._aggressive(owner, leg, side, qty, Purpose.REBALANCE,
                                      self.ex.router.latency.adaptive_timeout_ms(p.hedge_timeout_ms, 30),
                                      p.max_hedge_slippage_bps)
            self.ex.refresh_leg(owner, leg)
            await self.store.save_legs(owner)

    def _price(self, cycles: list[Cycle], symbol: str) -> Decimal:
        for c in cycles:
            for lg in c.legs:
                if lg.symbol == symbol and lg.avg_price > 0:
                    return lg.avg_price
        return Decimal(1)

    def _coin_step(self, coin: str) -> Decimal:
        inst = self.registry.maybe(Category.SPOT, f"{coin}USDT")
        return inst.step if inst else ZERO

    async def run(self) -> None:
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except (ExchangeError, Exception) as exc:
                log.warning("reconciliation_error", error=str(exc))
            await asyncio.sleep(self.interval)
