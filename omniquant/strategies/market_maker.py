"""ToxicAwareMarketMakerStrategy: Avellaneda-Stoikov two-sided quoting on liquid USDT perpetuals.

Quotes (all in ticks, σ per √second, horizon T−t = ``mm_horizon_s``):
    r  = s − q·γ·σ²·(T−t)                        reservation price, q = inventory / max inventory ∈ [−1, 1]
    δ  = γ·σ²·(T−t) + (2/γ)·ln(1 + γ/k)          total spread, quoted symmetrically around r
Quotes are post-only and never cross the touch. They are pulled at once when VPIN > crit, |OFI z| > crit, or
the fill/adverse-selection model flags toxic flow. Inventory is capped at ``mm_max_inventory_frac`` of the
allocation: at the cap only the reducing side is quoted, above 120 % of it the excess is flattened with IOC.
An EV gate requires the expected capture (δ/2 − maker fee − expected adverse move) to clear Min_EV.
"""
from __future__ import annotations

import asyncio
import math
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal

from ..config import StrategyName
from ..core.errors import ExchangeError, TradingLockedError
from ..core.ids import CycleIdFactory
from ..core.market_data.ofi import OFITracker
from ..core.market_data.orderbook import L2Book
from ..core.market_data.vpin import VPIN
from ..core.math import gatekeeper
from ..core.math.precision import floor_to, round_price
from ..core.types import ZERO, Category, Instrument, OrderType, Purpose, Side, TimeInForce
from ..execution.state_machine import Cycle, CycleState, Leg
from ..ml.signals import FillSignals
from ..ops.logging import get
from ..risk.fat_finger import FatFingerError
from .base import AlphaOpportunity, BaseAlphaStrategy, MarketContext, size_cap

log = get(__name__)


@dataclass(frozen=True, slots=True)
class Quote:
    bid: Decimal
    ask: Decimal
    reservation: float
    spread_ticks: float


def avellaneda_stoikov(mid: float, tick: float, q: float, sigma_ticks: float, gamma: float, k: float,
                       horizon_s: float) -> tuple[float, float]:
    """Returns (reservation price, total spread) in price units."""
    var_t = sigma_ticks ** 2 * horizon_s
    r_ticks = -q * gamma * var_t
    spread_ticks = gamma * var_t + (2.0 / gamma) * math.log(1.0 + gamma / k)
    return mid + r_ticks * tick, max(spread_ticks, 2.0) * tick


@dataclass(slots=True)
class MicroState:
    ofi: OFITracker = field(default_factory=OFITracker)
    rets: deque[float] = field(default_factory=lambda: deque(maxlen=600))
    last_mid: float = 0.0
    last_ts: int = 0

    def sigma_per_sqrt_s(self) -> float:
        if len(self.rets) < 30:
            return float("nan")
        m = sum(self.rets) / len(self.rets)
        return math.sqrt(sum((r - m) ** 2 for r in self.rets) / (len(self.rets) - 1))


@dataclass(slots=True)
class Session:
    cycle: Cycle
    inst: Instrument
    budget: Decimal
    task: asyncio.Task[None] | None = None
    bid_cid: str | None = None
    ask_cid: str | None = None
    bid_px: Decimal = ZERO
    ask_px: Decimal = ZERO
    stop: bool = False


class ToxicAwareMarketMakerStrategy(BaseAlphaStrategy):
    name = StrategyName.MM
    tag = "mm"

    def __init__(self, ctx: MarketContext, vpins: dict[str, VPIN], fills: FillSignals, max_sessions: int = 2,
                 requote_ms: int = 250) -> None:
        super().__init__(ctx)
        self.vpins, self.fills = vpins, fills
        self.max_sessions, self.requote_ms = max_sessions, requote_ms
        self.micro: dict[str, MicroState] = {}
        self.sessions: dict[str, Session] = {}
        self.ids = CycleIdFactory()
        self._universe: list[Instrument] = []

    # ------------------------------------------------------------------ microstructure
    def on_book(self, category: Category, symbol: str, book: L2Book, ts_ms: int) -> None:
        if category is not Category.LINEAR or not book.valid:
            return
        m = self.micro.setdefault(symbol, MicroState())
        bp, bs = book.levels(True, 10)
        ap, as_ = book.levels(False, 10)
        m.ofi.update(ts_ms, bp, bs, ap, as_)
        mid = book.mid()
        if m.last_mid > 0 and ts_ms - m.last_ts >= 1000:
            dt = (ts_ms - m.last_ts) / 1000
            m.rets.append(math.log(mid / m.last_mid) / math.sqrt(dt))
            m.last_mid, m.last_ts = mid, ts_ms
        elif m.last_mid == 0:
            m.last_mid, m.last_ts = mid, ts_ms

    def features(self, inst: Instrument, book: L2Book) -> dict[str, float]:
        m = self.micro.get(inst.symbol, MicroState())
        v = self.vpins.get(inst.symbol)
        feats = {"vpin": v.value if v is not None and v.buckets >= 10 else 0.0,
                 "spread_ticks": (book.best_ask() - book.best_bid()) / float(inst.tick),
                 "imbalance_5": book.imbalance(5), "sigma": m.sigma_per_sqrt_s()}
        feats.update(m.ofi.snapshot())
        return feats

    def toxic(self, feats: dict[str, float], symbol: str) -> tuple[bool, str]:
        s = self.ctx.settings
        if feats["vpin"] > s.vpin_crit:
            return True, f"VPIN {feats['vpin']:.2f}"
        if abs(feats.get("ofi_z_5", 0.0)) > s.ofi_crit:
            return True, f"OFI z {feats['ofi_z_5']:.1f}"
        _, adverse, _ = self.fills.evaluate(symbol, feats)
        if adverse > 0.6:
            return True, f"adverse selection {adverse:.2f}"
        return False, ""

    def symbols_of_interest(self) -> list[tuple[Category, str]]:
        return [(Category.LINEAR, i.symbol) for i in self._universe]

    # ------------------------------------------------------------------ scan / admission
    def quote_ev(self, inst: Instrument, book: L2Book, feats: dict[str, float]) -> tuple[gatekeeper.EvBreakdown, Quote]:
        s = self.ctx.settings
        tick = float(inst.tick)
        mid = book.mid()
        sigma_ticks = feats["sigma"] * mid / tick
        reservation, spread = avellaneda_stoikov(mid, tick, 0.0, sigma_ticks, s.mm_gamma, s.mm_k, s.mm_horizon_s)
        fill_p, adverse, _ = self.fills.evaluate(inst.symbol, feats)
        maker = float(self.ctx.fees.get(Category.LINEAR, inst.symbol).maker) * 10_000
        capture_bps = (spread / 2) / mid * 10_000
        adverse_bps = adverse * feats["sigma"] * math.sqrt(0.5) * 10_000      # 500 ms adverse move
        ev = gatekeeper.evaluate(capture_bps * fill_p, maker, adverse_bps, 0.0, self.ctx.settings.min_ev_bps / 5,
                                 (f"fill={fill_p:.2f}", f"adverse={adverse:.2f}"))
        bid = round_price(Decimal(str(reservation - spread / 2)), inst.tick, passive_side_buy=True)
        ask = round_price(Decimal(str(reservation + spread / 2)), inst.tick, passive_side_buy=False)
        return ev, Quote(bid, ask, reservation, spread / tick)

    async def scan(self, budget: Decimal, exposure: dict[str, Decimal]) -> list[AlphaOpportunity]:
        ctx = self.ctx
        rows = []
        for inst in ctx.registry.all(Category.LINEAR):
            t = ctx.ticker(Category.LINEAR, inst.symbol)
            if inst.trading and t is not None and float(t.turnover_24h) >= 5 * ctx.settings.min_24h_turnover_usdt:
                rows.append((float(t.turnover_24h), inst))
        rows.sort(key=lambda r: r[0], reverse=True)
        self._universe = [i for _, i in rows[:8]]
        out = []
        for inst in self._universe:
            if inst.symbol in self.sessions or not ctx.cb.allows_new_risk(inst.symbol):
                continue
            book = ctx.book(inst)
            if book is None:
                continue
            feats = self.features(inst, book)
            if not math.isfinite(feats["sigma"]) or self.toxic(feats, inst.symbol)[0]:
                continue
            ev, _ = self.quote_ev(inst, book, feats)
            if not ev.admitted:
                continue
            alloc = size_cap(ctx, [(book, True), (book, False)], exposure.get(inst.base, ZERO), budget)
            if alloc <= 0:
                continue
            out.append(AlphaOpportunity(self.name, inst.symbol, (inst,), ev, alloc, ctx.settings.mm_horizon_s,
                                        ev.net_ev_bps * 3600 / ctx.settings.mm_horizon_s, {}))
        out.sort(key=lambda o: o.score, reverse=True)
        return out[: max(0, self.max_sessions - len(self.sessions))]

    # ------------------------------------------------------------------ session lifecycle
    async def execute(self, opp: AlphaOpportunity) -> Cycle | None:
        (inst,) = opp.instruments
        cid = self.ids.new(self.tag)
        c = Cycle(cid, self.name.value, CycleState.INIT,
                  [Leg(1, Category.LINEAR, inst.symbol, Side.BUY, ZERO, multiplier=inst.multiplier)],
                  trace_id=cid, entry_ev_bps=opp.ev.net_ev_bps, meta={"single_leg": True,
                                                                      "budget": str(opp.notional_usdt)})
        store = self.ctx.store
        await store.create_cycle(c)
        # a quoting session carries no second leg: the chain is walked so the audit trail stays complete
        for st in (CycleState.LEG1_PENDING, CycleState.LEG1_FILLED, CycleState.LEG2_HEDGING, CycleState.HEDGED):
            await store.transition(c, st, "market-making session (single inventory leg)")
        sess = Session(c, inst, opp.notional_usdt)
        self.sessions[inst.symbol] = sess
        sess.task = asyncio.get_running_loop().create_task(self._run(sess))
        return c

    async def _cancel(self, sess: Session, side: Side) -> None:
        cid = sess.bid_cid if side is Side.BUY else sess.ask_cid
        if cid is None:
            return
        st = await self.ctx.executor.router.cancel(sess.inst.category, sess.inst.symbol, cid, Purpose.QUOTE)
        if st is not None:
            self.ctx.executor._track(sess.cycle.cycle_id, 1, st, is_exit=side is Side.SELL)
        if side is Side.BUY:
            sess.bid_cid = None
        else:
            sess.ask_cid = None

    async def _place_or_amend(self, sess: Session, side: Side, price: Decimal, qty: Decimal) -> None:
        ex = self.ctx.executor
        cid = sess.bid_cid if side is Side.BUY else sess.ask_cid
        current = sess.bid_px if side is Side.BUY else sess.ask_px
        if cid is not None:
            latest = ex.router.events.latest(cid)
            if latest is not None and latest.status.final:
                ex._track(sess.cycle.cycle_id, 1, latest, is_exit=side is Side.SELL)
                cid = None
        if cid is not None and current == price:
            return
        if cid is not None and await ex.router.amend_price(sess.inst.category, sess.inst.symbol, cid, price):
            if side is Side.BUY:
                sess.bid_px = price
            else:
                sess.ask_px = price
            return
        if cid is not None:
            await self._cancel(sess, side)
        leg = sess.cycle.legs[0]
        st = await ex._send(sess.cycle, leg, side, qty, Purpose.QUOTE, order_type=OrderType.LIMIT, price=price,
                            tif=TimeInForce.POST_ONLY, ref_price=price)
        new_cid = None if st.status.final else st.client_order_id
        if side is Side.BUY:
            sess.bid_cid, sess.bid_px = new_cid, price
        else:
            sess.ask_cid, sess.ask_px = new_cid, price

    def inventory(self, sess: Session) -> Decimal:
        leg = sess.cycle.legs[0]
        self.ctx.executor.refresh_leg(sess.cycle, leg)
        return (leg.filled_qty - leg.exit_filled_qty) * leg.multiplier

    async def _run(self, sess: Session) -> None:
        s, ctx, inst = self.ctx.settings, self.ctx, sess.inst
        try:
            while not sess.stop:
                await asyncio.sleep(self.requote_ms / 1000)
                book = ctx.book(inst)
                if book is None or not ctx.state.allows(Purpose.QUOTE) or not ctx.cb.allows_new_risk(inst.symbol):
                    await self._cancel(sess, Side.BUY)
                    await self._cancel(sess, Side.SELL)
                    continue
                feats = self.features(inst, book)
                toxic, why = self.toxic(feats, inst.symbol)
                if toxic or not math.isfinite(feats["sigma"]):
                    if sess.bid_cid or sess.ask_cid:
                        log.info("mm_pull_quotes", symbol=inst.symbol, reason=why)
                    await self._cancel(sess, Side.BUY)
                    await self._cancel(sess, Side.SELL)
                    continue
                mid = book.mid()
                max_inv = sess.budget * Decimal(str(s.mm_max_inventory_frac)) / Decimal(str(mid))
                inv = self.inventory(sess)
                q = float(inv / max_inv) if max_inv > 0 else 0.0
                if abs(q) > 1.2:
                    excess = floor_to((abs(inv) - max_inv) / inst.multiplier, inst.step)
                    if excess >= inst.min_qty:
                        await ctx.executor._aggressive(sess.cycle, sess.cycle.legs[0],
                                                       Side.SELL if inv > 0 else Side.BUY, excess, Purpose.REBALANCE,
                                                       1000, 20.0)
                    continue
                tick = float(inst.tick)
                r, spread = avellaneda_stoikov(mid, tick, max(-1.0, min(1.0, q)), feats["sigma"] * mid / tick,
                                               s.mm_gamma, s.mm_k, s.mm_horizon_s)
                bid = round_price(Decimal(str(r - spread / 2)), inst.tick, passive_side_buy=True)
                ask = round_price(Decimal(str(r + spread / 2)), inst.tick, passive_side_buy=False)
                best_bid, best_ask = Decimal(str(book.best_bid())), Decimal(str(book.best_ask()))
                bid = min(bid, best_ask - inst.tick)
                ask = max(ask, best_bid + inst.tick)
                size = floor_to(min(max_inv / 4, ctx.executor.router.guard.max_order_usdt / Decimal(str(mid)))
                                / inst.multiplier, inst.step)
                if size < inst.min_qty:
                    continue
                if q < 1.0:
                    await self._place_or_amend(sess, Side.BUY, bid, size)
                else:
                    await self._cancel(sess, Side.BUY)
                if q > -1.0:
                    await self._place_or_amend(sess, Side.SELL, ask, size)
                else:
                    await self._cancel(sess, Side.SELL)
        except (ExchangeError, TradingLockedError, FatFingerError) as exc:
            log.error("mm_session_error", symbol=inst.symbol, error=str(exc))
        finally:
            await self._cancel(sess, Side.BUY)
            await self._cancel(sess, Side.SELL)
            self.sessions.pop(inst.symbol, None)
            await ctx.executor.force_close(sess.cycle, "market-making session ended")

    async def manage(self, cycles: list[Cycle], best_new: list[AlphaOpportunity]) -> None:
        for c in cycles:
            if c.state is CycleState.HEDGED and not any(sess.cycle.cycle_id == c.cycle_id
                                                        for sess in self.sessions.values()):
                await self.ctx.executor.force_close(c, "orphaned market-making cycle")
        for sess in list(self.sessions.values()):
            book = self.ctx.book(sess.inst)
            if book is None:
                continue
            feats = self.features(sess.inst, book)
            if math.isfinite(feats["sigma"]):
                ev, _ = self.quote_ev(sess.inst, book, feats)
                if not ev.admitted:
                    sess.stop = True

    async def stop_all(self) -> None:
        tasks = []
        for sess in list(self.sessions.values()):
            sess.stop = True
            if sess.task is not None:
                tasks.append(sess.task)
        await asyncio.gather(*tasks, return_exceptions=True)
