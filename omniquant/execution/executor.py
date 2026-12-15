"""Zero leg-risk execution of multi-leg market-neutral cycles.

Entry (two legs):
  1. LEG1_PENDING — Chase-Limit on the less liquid leg: a maker limit pegged to the best price on our side,
     re-priced every ``chase_step`` while unfilled, for at most ``chase_max``.
  2. LEG1_FILLED — the instant the private stream reports the fill, the hedge leg is sent (LEG2_HEDGING) as
     IOC limit orders capped at a slippage budget, sized to the *actual* fill (net of base-coin fees).
  3. If the hedge is not complete within the (latency-adaptive) hedge timeout → EMERGENCY_UNWIND: every
     open exposure of the cycle is flattened at market and an alert is raised.

Exit: Passive Maker Exit on the primary leg, each fill immediately mirrored on the other leg with IOC; the
engine falls back to taker only when a risk limit is violated or the exit deadline passes.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal

from ..core.errors import ExchangeError, TradingLockedError
from ..core.exchange.instruments import InstrumentRegistry
from ..core.ids import order_id
from ..core.market_data.orderbook import L2Book
from ..core.market_data.sequence_guard import SequenceGuard
from ..core.math.precision import base_step, floor_to, round_price
from ..core.types import (ZERO, Category, Instrument, OrderRequest, OrderState, OrderStatus, OrderType, Purpose,
                          Side, TimeInForce)
from ..ops.logging import get, trace
from ..risk.fat_finger import FatFingerError
from .router import OrderRouter
from .state_machine import Cycle, CycleState, Leg
from .store import Store

log = get(__name__)

AlertFn = Callable[[str, str, dict[str, object]], Awaitable[None]]
UNWIND_ATTEMPTS = 6


@dataclass(frozen=True, slots=True)
class ExecParams:
    chase_step_ms: int
    chase_max_ms: int
    hedge_timeout_ms: int
    max_hedge_slippage_bps: float = 15.0
    exit_deadline_s: float = 600.0
    exit_requote_ms: int = 500


@dataclass(slots=True)
class LegFills:
    """Live accounting of one leg from its orders' latest states."""

    entry: dict[str, OrderState] = field(default_factory=dict)
    exit: dict[str, OrderState] = field(default_factory=dict)


class Executor:
    def __init__(self, router: OrderRouter, store: Store, books: SequenceGuard, registry: InstrumentRegistry,
                 params: Callable[[], ExecParams], alert: AlertFn) -> None:
        self.router, self.store, self.books, self.registry = router, store, books, registry
        self.params, self.alert = params, alert
        self._fills: dict[str, dict[int, LegFills]] = {}
        self._attempts: dict[tuple[str, int, Purpose], int] = {}
        self._cycle_locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ helpers
    def lock(self, cycle_id: str) -> asyncio.Lock:
        return self._cycle_locks.setdefault(cycle_id, asyncio.Lock())

    def _next_attempt(self, cycle_id: str, leg: int, purpose: Purpose) -> int:
        key = (cycle_id, leg, purpose)
        n = self._attempts.get(key, -1) + 1
        self._attempts[key] = n
        return n

    def seed_attempts(self, cycle_id: str, rows: list[dict[str, object]]) -> None:
        """After a restart, continue attempt numbering above anything already in the ledger."""
        from ..core.ids import parse_order_id
        for row in rows:
            parsed = parse_order_id(str(row["client_order_id"]))
            if parsed is None:
                continue
            _, leg, purpose, attempt = parsed
            key = (cycle_id, leg, purpose)
            self._attempts[key] = max(self._attempts.get(key, -1), attempt)

    def _book(self, inst: Instrument) -> L2Book:
        return self.books.book(inst.category.value, inst.symbol)

    def _inst(self, leg: Leg) -> Instrument:
        return self.registry.get(leg.category, leg.symbol)

    def _leg_fills(self, cycle_id: str, index: int) -> LegFills:
        return self._fills.setdefault(cycle_id, {}).setdefault(index, LegFills())

    def _track(self, cycle_id: str, leg: int, st: OrderState, is_exit: bool) -> None:
        lf = self._leg_fills(cycle_id, leg)
        (lf.exit if is_exit else lf.entry)[st.client_order_id] = st

    def refresh_leg(self, c: Cycle, leg: Leg) -> None:
        """Recompute a leg's filled quantity, VWAP and fees from the latest state of each of its orders."""
        lf = self._leg_fills(c.cycle_id, leg.index)
        inst = self._inst(leg)
        for cid in list(lf.entry):
            latest = self.router.events.latest(cid)
            if latest is not None:
                lf.entry[cid] = latest
        for cid in list(lf.exit):
            latest = self.router.events.latest(cid)
            if latest is not None:
                lf.exit[cid] = latest
        qty = sum((s.filled_qty for s in lf.entry.values()), ZERO)
        value = sum((s.filled_qty * s.avg_price for s in lf.entry.values()), ZERO)
        fee_base = sum((s.cum_fee for s in lf.entry.values() if s.fee_ccy == inst.base), ZERO)
        fee_quote = sum((s.cum_fee for s in (*lf.entry.values(), *lf.exit.values()) if s.fee_ccy != inst.base), ZERO)
        leg.filled_qty = qty
        leg.avg_price = value / qty if qty > 0 else ZERO
        leg.fee_base = fee_base
        leg.fee_quote = fee_quote
        leg.exit_filled_qty = sum((s.filled_qty for s in lf.exit.values()), ZERO)

    async def _send(self, c: Cycle, leg: Leg, side: Side, qty: Decimal, purpose: Purpose, *, order_type: OrderType,
                    price: Decimal | None, tif: TimeInForce, ref_price: Decimal) -> OrderState:
        inst = self._inst(leg)
        attempt = self._next_attempt(c.cycle_id, leg.index, purpose)
        req = OrderRequest(order_id(c.cycle_id, leg.index, purpose, attempt), inst.category, inst.symbol, side,
                           order_type, qty, purpose, price, tif,
                           reduce_only=inst.category is Category.LINEAR and purpose in (
                               Purpose.EXIT, Purpose.UNWIND, Purpose.KILL))
        st = await self.router.submit(req, c.cycle_id, leg.index, attempt, ref_price)
        self._track(c.cycle_id, leg.index, st, is_exit=side is not leg.side)
        return st

    # ------------------------------------------------------------------ entry
    async def open_cycle(self, c: Cycle, hedge_qty: Callable[[Cycle, Leg, Instrument], Decimal]) -> Cycle:
        """Run a two-leg cycle from INIT to HEDGED (or CLOSED / EMERGENCY_UNWIND→CLOSED)."""
        if len(c.legs) != 2:
            raise ValueError("open_cycle handles two-leg cycles; use run_sequence for more legs")
        async with self.lock(c.cycle_id):
            with trace(c.trace_id, cycle_id=c.cycle_id, strategy=c.strategy):
                await self.store.create_cycle(c)
                await self.store.transition(c, CycleState.LEG1_PENDING, "chase-limit start")
                leg1, leg2 = c.legs
                try:
                    await self._chase(c, leg1)
                except (TradingLockedError, FatFingerError) as exc:
                    await self._abort_or_unwind(c, f"gate refused leg1: {exc}")
                    return c
                self.refresh_leg(c, leg1)
                inst1 = self._inst(leg1)
                if leg1.filled_qty < inst1.min_qty:
                    if leg1.filled_qty == 0:
                        await self.store.transition(c, CycleState.CLOSED, "leg1 not filled within chase window")
                    else:
                        await self._emergency_unwind(c, "leg1 partial fill below hedgeable size")
                    return c
                await self.store.transition(c, CycleState.LEG1_FILLED, f"leg1 filled {leg1.filled_qty}")
                inst2 = self._inst(leg2)
                target = hedge_qty(c, leg1, inst2)
                leg2.target_qty = target
                if target < inst2.min_qty:
                    await self._emergency_unwind(c, "hedge below minimum size")
                    return c
                await self.store.transition(c, CycleState.LEG2_HEDGING, f"hedge {target}")
                hedged = await self._hedge(c, leg2, target)
                self.refresh_leg(c, leg2)
                if not hedged:
                    await self._emergency_unwind(c, "hedge not complete within timeout")
                    return c
                await self.store.transition(c, CycleState.HEDGED, f"hedged {leg2.filled_qty}")
                log.info("cycle_hedged", leg1=str(leg1.filled_qty), leg2=str(leg2.filled_qty))
                return c

    async def _chase(self, c: Cycle, leg: Leg) -> None:
        p = self.params()
        inst = self._inst(leg)
        book = self._book(inst)
        deadline = time.monotonic() + p.chase_max_ms / 1000
        is_buy = leg.side is Side.BUY
        cid: str | None = None
        price = ZERO
        while True:
            self.refresh_leg(c, leg)
            remaining = leg.target_qty - leg.filled_qty
            if remaining < inst.min_qty:
                break
            if not self.books.is_tradeable(inst.category.value, inst.symbol):
                break
            best = Decimal(str(book.best_bid() if is_buy else book.best_ask()))
            best = round_price(best, inst.tick, passive_side_buy=is_buy)
            if cid is None:
                price = best
                st = await self._send(c, leg, leg.side, floor_to(remaining, inst.step), Purpose.ENTRY,
                                      order_type=OrderType.LIMIT, price=price, tif=TimeInForce.POST_ONLY,
                                      ref_price=price)
                cid = st.client_order_id
                if st.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED):
                    cid = None                      # post-only would have crossed: re-peg next round
            elif best != price:
                if await self.router.amend_price(inst.category, inst.symbol, cid, best):
                    price = best
            if time.monotonic() >= deadline:
                break
            if cid is not None:
                st2 = await self.router.events.wait(cid, p.chase_step_ms / 1000)
                if st2 is not None and st2.status.final:
                    self._track(c.cycle_id, leg.index, st2, is_exit=False)
                    cid = None
            else:
                await asyncio.sleep(p.chase_step_ms / 1000)
        if cid is not None:
            final = await self.router.cancel(inst.category, inst.symbol, cid, Purpose.ENTRY)
            if final is not None:
                self._track(c.cycle_id, leg.index, final, is_exit=False)

    async def _aggressive(self, c: Cycle, leg: Leg, side: Side, qty: Decimal, purpose: Purpose,
                          timeout_ms: int, slippage_bps: float) -> Decimal:
        """IOC-limit (capped) sweeps until ``qty`` is done or ``timeout_ms`` passes. Returns filled qty."""
        inst = self._inst(leg)
        book = self._book(inst)
        deadline = time.monotonic() + timeout_ms / 1000
        done = ZERO
        while qty - done >= inst.min_qty or (purpose is not Purpose.ENTRY and qty - done >= inst.step):
            remaining = floor_to(qty - done, inst.step)
            if remaining <= 0:
                break
            if self.books.is_tradeable(inst.category.value, inst.symbol):
                touch = Decimal(str(book.best_ask() if side is Side.BUY else book.best_bid()))
                factor = Decimal(1) + Decimal(str(slippage_bps)) / 10_000 * side.sign
                cap = round_price(touch * factor, inst.tick, passive_side_buy=side is Side.SELL)
                st = await self._send(c, leg, side, remaining, purpose, order_type=OrderType.LIMIT, price=cap,
                                      tif=TimeInForce.IOC, ref_price=touch)
            else:
                # no trustworthy book: a market order is the only way to bound the time at risk
                ref = leg.avg_price if leg.avg_price > 0 else Decimal(1)
                st = await self._send(c, leg, side, remaining, purpose, order_type=OrderType.MARKET, price=None,
                                      tif=TimeInForce.IOC, ref_price=ref)
            if not st.status.final:
                left = max(deadline - time.monotonic(), 0.05)
                st = await self.router.events.wait(st.client_order_id, left) or st
            if not st.status.final:
                fin = await self.router.cancel(inst.category, inst.symbol, st.client_order_id, purpose)
                st = fin or st
            self._track(c.cycle_id, leg.index, st, is_exit=side is not leg.side)
            done += st.filled_qty
            if time.monotonic() >= deadline:
                break
        return done

    async def _hedge(self, c: Cycle, leg: Leg, target: Decimal) -> bool:
        p = self.params()
        timeout = self.router.latency.adaptive_timeout_ms(p.hedge_timeout_ms, 30)
        try:
            await self._aggressive(c, leg, leg.side, target, Purpose.HEDGE, timeout, p.max_hedge_slippage_bps)
        except (ExchangeError, TradingLockedError, FatFingerError) as exc:
            log.error("hedge_failed", error=str(exc))
        self.refresh_leg(c, leg)
        inst = self._inst(leg)
        return target - leg.filled_qty < inst.min_qty and (target - leg.filled_qty) * inst.multiplier < base_step(inst)

    # ------------------------------------------------------------------ unwind / exit
    async def _abort_or_unwind(self, c: Cycle, reason: str) -> None:
        for leg in c.legs:
            self.refresh_leg(c, leg)
        if all(leg.filled_qty == 0 for leg in c.legs) and c.state is CycleState.LEG1_PENDING:
            await self.store.transition(c, CycleState.CLOSED, reason)
        else:
            await self._emergency_unwind(c, reason)

    async def _flatten_leg(self, c: Cycle, leg: Leg, purpose: Purpose) -> bool:
        inst = self._inst(leg)
        for _ in range(UNWIND_ATTEMPTS):
            self.refresh_leg(c, leg)
            held = self.held_qty(leg)
            qty = floor_to(abs(held), inst.step)
            if qty < inst.min_qty:
                return True
            # a two-sided (market-making) leg can be net short of its nominal side: then buy back
            direction = leg.side.opposite if held > 0 else leg.side
            try:
                await self._aggressive(c, leg, direction, qty, purpose, 2000, 200.0)
            except (ExchangeError, FatFingerError, TradingLockedError) as exc:
                log.error("unwind_leg_error", symbol=inst.symbol, error=str(exc))
                await asyncio.sleep(0.1)
        self.refresh_leg(c, leg)
        return floor_to(abs(self.held_qty(leg)), inst.step) < inst.min_qty

    def chain_balances(self, c: Cycle) -> dict[str, Decimal]:
        """Net coin amounts produced by a conversion chain's fills (fees in the received coin deducted)."""
        out: dict[str, Decimal] = {}
        for leg in c.legs:
            self.refresh_leg(c, leg)
            inst = self._inst(leg)
            lf = self._leg_fills(c.cycle_id, leg.index)
            for st in (*lf.entry.values(), *lf.exit.values()):
                if st.filled_qty == 0:
                    continue
                base_amt = st.filled_qty * inst.multiplier
                quote_amt = st.filled_qty * st.avg_price
                sign = 1 if st.side is Side.BUY else -1
                out[inst.base] = out.get(inst.base, ZERO) + sign * base_amt
                out[inst.quote] = out.get(inst.quote, ZERO) - sign * quote_amt
                fee_ccy = st.fee_ccy or (inst.base if st.side is Side.BUY else inst.quote)
                out[fee_ccy] = out.get(fee_ccy, ZERO) - st.cum_fee
        return out

    async def _liquidate_chain(self, c: Cycle, purpose: Purpose, quote: str) -> bool:
        """Sell every coin left over by a broken conversion chain back into ``quote``."""
        ok = True
        for coin, amount in self.chain_balances(c).items():
            if coin == quote or amount <= 0:
                continue
            inst = self.registry.maybe(Category.SPOT, f"{coin}{quote}")
            if inst is None:
                ok = False
                continue
            leg = next((lg for lg in c.legs if lg.symbol == inst.symbol and lg.side is Side.SELL
                        and lg.category is Category.SPOT), None)
            if leg is None:
                leg = Leg(max(lg.index for lg in c.legs) + 1, Category.SPOT, inst.symbol, Side.SELL, ZERO)
                c.legs.append(leg)
            qty = floor_to(amount, inst.step)
            if qty < inst.min_qty:
                continue
            try:
                await self._aggressive(c, leg, Side.SELL, qty, purpose, 2000, 200.0)
            except (ExchangeError, FatFingerError, TradingLockedError) as exc:
                log.error("chain_liquidation_failed", coin=coin, error=str(exc))
            left = self.chain_balances(c).get(coin, ZERO)
            ok = ok and floor_to(max(left, ZERO), inst.step) < inst.min_qty
        return ok

    def _chain_pnl(self, c: Cycle, quote: str) -> Decimal:
        """Conversion chains mix quote currencies (e.g. ETHBTC): value every coin delta in ``quote`` at mid."""
        total = ZERO
        for coin, amount in self.chain_balances(c).items():
            if coin == quote:
                total += amount
                continue
            inst = self.registry.maybe(Category.SPOT, f"{coin}{quote}")
            book = self._book(inst) if inst is not None else None
            if book is not None and book.valid:
                total += amount * Decimal(str(book.mid()))
        return total

    @staticmethod
    def held_qty(leg: Leg) -> Decimal:
        """Exchange units still held in the leg's nominal direction (negative = net opposite), after base fees."""
        held = leg.filled_qty - leg.exit_filled_qty
        if leg.side is Side.BUY and leg.fee_base > 0:
            held = (held * leg.multiplier - leg.fee_base) / leg.multiplier
        return held

    async def _emergency_unwind(self, c: Cycle, reason: str, purpose: Purpose = Purpose.UNWIND) -> None:
        if c.state is not CycleState.EMERGENCY_UNWIND:
            await self.store.transition(c, CycleState.EMERGENCY_UNWIND, reason)
        await self.store.risk_event("UNWIND", "critical", {"cycle_id": c.cycle_id, "reason": reason})
        await self.alert("critical", f"Emergency Unwind {c.cycle_id}", {"reason": reason, "strategy": c.strategy})
        if c.meta.get("unwind") == "to_quote":
            results = [await self._liquidate_chain(c, purpose, str(c.meta.get("quote", "USDT")))]
        else:
            results = list(await asyncio.gather(*(self._flatten_leg(c, leg, purpose) for leg in c.legs)))
        await self._finalise_pnl(c)
        if all(results):
            await self.store.transition(c, CycleState.CLOSED, f"unwound: {reason}")
        else:
            await self.store.save_legs(c)
            await self.alert("critical", f"Unwind incomplete {c.cycle_id}", {"legs": [lg.to_json() for lg in c.legs]})

    async def force_close(self, c: Cycle, reason: str, purpose: Purpose = Purpose.UNWIND) -> None:
        """Taker exit of every leg at once (risk violation / kill switch)."""
        async with self.lock(c.cycle_id):
            if c.state is CycleState.CLOSED:
                return
            if c.state in (CycleState.HEDGED, CycleState.EXITING):
                if c.state is CycleState.HEDGED:
                    await self.store.transition(c, CycleState.EXITING, reason)
                results = await asyncio.gather(*(self._flatten_leg(c, leg, purpose) for leg in c.legs))
                await self._finalise_pnl(c)
                if all(results):
                    await self.store.transition(c, CycleState.CLOSED, reason)
                    return
            await self._emergency_unwind(c, reason, purpose)

    async def reduce(self, c: Cycle, fraction: Decimal, reason: str) -> None:
        """Proportionally shrink both legs of a hedged cycle (margin guard)."""
        async with self.lock(c.cycle_id):
            if c.state is not CycleState.HEDGED:
                return
            await self.store.transition(c, CycleState.EXITING, reason)
            for leg in c.legs:
                self.refresh_leg(c, leg)
                inst = self._inst(leg)
                qty = floor_to((leg.filled_qty - leg.exit_filled_qty) * fraction, inst.step)
                if qty >= inst.min_qty:
                    await self._aggressive(c, leg, leg.side.opposite, qty, Purpose.REBALANCE, 2000, 100.0)
            for leg in c.legs:
                self.refresh_leg(c, leg)
            await self.store.transition(c, CycleState.HEDGED, f"reduced by {fraction}")

    async def passive_exit(self, c: Cycle, mirror_qty: Callable[[Cycle, Leg, Leg, Instrument], Decimal]) -> None:
        """Passive Maker Exit: maker orders on leg 1, each fill mirrored at once on leg 2 with IOC."""
        p = self.params()
        async with self.lock(c.cycle_id):
            if c.state is not CycleState.HEDGED:
                return
            await self.store.transition(c, CycleState.EXITING, "passive maker exit")
            lead, follow = c.legs
            inst_l, inst_f = self._inst(lead), self._inst(follow)
            book = self._book(inst_l)
            side = lead.side.opposite
            deadline = time.monotonic() + p.exit_deadline_s
            cid: str | None = None
            price = ZERO
            try:
                while True:
                    self.refresh_leg(c, lead)
                    self.refresh_leg(c, follow)
                    target_follow = mirror_qty(c, lead, follow, inst_f)
                    if target_follow - follow.exit_filled_qty >= inst_f.min_qty:
                        await self._aggressive(c, follow, follow.side.opposite, target_follow - follow.exit_filled_qty,
                                               Purpose.EXIT, self.router.latency.adaptive_timeout_ms(
                                                   p.hedge_timeout_ms, 30), p.max_hedge_slippage_bps)
                    held = lead.filled_qty - lead.exit_filled_qty
                    if lead.side is Side.BUY:
                        held = (held * lead.multiplier - lead.fee_base) / lead.multiplier
                    remaining = floor_to(held, inst_l.step)
                    if remaining < inst_l.min_qty:
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError("exit deadline")
                    if self.books.is_tradeable(inst_l.category.value, inst_l.symbol):
                        target = self._maker_exit_price(book, inst_l, side)
                        if cid is None:
                            st = await self._send(c, lead, side, remaining, Purpose.EXIT, order_type=OrderType.LIMIT,
                                                  price=target, tif=TimeInForce.POST_ONLY, ref_price=target)
                            price, cid = target, (None if st.status.final else st.client_order_id)
                        elif target != price and await self.router.amend_price(inst_l.category, inst_l.symbol, cid,
                                                                               target):
                            price = target
                    if cid is not None:
                        st2 = await self.router.events.wait(cid, p.exit_requote_ms / 1000)
                        if st2 is not None and st2.status.final:
                            self._track(c.cycle_id, lead.index, st2, is_exit=True)
                            cid = None
                    else:
                        await asyncio.sleep(p.exit_requote_ms / 1000)
            except (TimeoutError, ExchangeError, FatFingerError, TradingLockedError) as exc:
                if cid is not None:
                    await self.router.cancel(inst_l.category, inst_l.symbol, cid, Purpose.EXIT)
                results = await asyncio.gather(*(self._flatten_leg(c, lg, Purpose.EXIT) for lg in c.legs))
                await self._finalise_pnl(c)
                if all(results):
                    await self.store.transition(c, CycleState.CLOSED, f"taker exit: {exc}")
                else:
                    await self._emergency_unwind(c, f"exit failed: {exc}")
                return
            if cid is not None:
                await self.router.cancel(inst_l.category, inst_l.symbol, cid, Purpose.EXIT)
            ok = await self._flatten_leg(c, follow, Purpose.EXIT)
            await self._finalise_pnl(c)
            if ok:
                await self.store.transition(c, CycleState.CLOSED, "passive exit complete")
            else:
                await self._emergency_unwind(c, "follow leg could not be flattened")

    @staticmethod
    def _maker_exit_price(book: L2Book, inst: Instrument, side: Side) -> Decimal:
        """Rest at our side's touch; step one tick inside when the spread allows and flow is against us."""
        bid, ask = Decimal(str(book.best_bid())), Decimal(str(book.best_ask()))
        obi = book.imbalance(5)
        if side is Side.SELL:
            px = ask
            if ask - bid > inst.tick and obi < -0.2:      # sellers dominate: improve to get filled first
                px = ask - inst.tick
            return round_price(px, inst.tick, passive_side_buy=False)
        px = bid
        if ask - bid > inst.tick and obi > 0.2:
            px = bid + inst.tick
        return round_price(px, inst.tick, passive_side_buy=True)

    # ------------------------------------------------------------------ multi-leg (triangular)
    async def run_sequence(self, c: Cycle, slippage_bps: float) -> Cycle:
        """Execute legs in order as capped IOC; leg k's quantity is fixed by the plan. Any shortfall unwinds."""
        async with self.lock(c.cycle_id):
            with trace(c.trace_id, cycle_id=c.cycle_id, strategy=c.strategy):
                await self.store.create_cycle(c)
                await self.store.transition(c, CycleState.LEG1_PENDING, "sequence start")
                p = self.params()
                timeout = self.router.latency.adaptive_timeout_ms(p.hedge_timeout_ms, 30)
                for k, leg in enumerate(c.legs):
                    purpose = Purpose.ENTRY if k == 0 else Purpose.HEDGE
                    try:
                        await self._aggressive(c, leg, leg.side, leg.target_qty, purpose, timeout, slippage_bps)
                    except (ExchangeError, TradingLockedError, FatFingerError) as exc:
                        log.error("sequence_leg_failed", leg=k, error=str(exc))
                    self.refresh_leg(c, leg)
                    inst = self._inst(leg)
                    if leg.target_qty - leg.filled_qty >= inst.min_qty:
                        if k == 0 and leg.filled_qty == 0:
                            await self.store.transition(c, CycleState.CLOSED, "first leg not filled")
                        else:
                            await self._emergency_unwind(c, f"leg {k} short by {leg.target_qty - leg.filled_qty}")
                        return c
                    if k == 0:
                        await self.store.transition(c, CycleState.LEG1_FILLED, "first leg filled")
                        await self.store.transition(c, CycleState.LEG2_HEDGING, "remaining legs")
                await self.store.transition(c, CycleState.HEDGED, "all legs filled")
                await self._finalise_pnl(c)
                await self.store.transition(c, CycleState.EXITING, "round trip complete")
                await self.store.transition(c, CycleState.CLOSED, "round trip complete")
                return c

    # ------------------------------------------------------------------ accounting
    async def _finalise_pnl(self, c: Cycle) -> None:
        """Realised PnL in quote currency: signed cash flows of all fills − quote fees − base fees at last price
        + funding received. Residual dust is marked at mid."""
        if c.meta.get("unwind") == "to_quote":
            c.realized_pnl = self._chain_pnl(c, str(c.meta.get("quote", "USDT")))
            return
        total = ZERO
        for leg in c.legs:
            self.refresh_leg(c, leg)
            lf = self._leg_fills(c.cycle_id, leg.index)
            inst = self._inst(leg)
            for st in (*lf.entry.values(), *lf.exit.values()):
                if st.filled_qty == 0:
                    continue
                sign = -1 if st.side is Side.BUY else 1
                total += sign * st.filled_qty * st.avg_price
            total -= leg.fee_quote
            mark = ZERO
            book = self._book(inst)
            if book.valid:
                mark = Decimal(str(book.mid()))
            elif leg.avg_price > 0:
                mark = leg.avg_price
            total -= leg.fee_base * mark / leg.multiplier       # base coins paid as fee, valued at mark
            residual = leg.filled_qty - leg.exit_filled_qty      # exchange units still held (dust)
            total += residual * mark if leg.side is Side.BUY else -residual * mark
        total += await self.store.funding_total(c.cycle_id)
        c.realized_pnl = total
