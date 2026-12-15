"""DeltaNeutralFundingStrategy: long spot + short USDT perpetual on the same coin, held while funding pays.

Entry admission (all must hold):
  * both books synced, 24h turnover ≥ min, spreads ≤ max, no circuit-breaker trip on either symbol;
  * P(funding ≥ break-even for K settlements) ≥ threshold (model, or heuristic fallback);
  * Gatekeeper: E[funding over captured settlements] + (entry basis − expected exit basis)
                 − round-trip fees − L2 slippage of both legs − borrow cost > Min_EV.
The less liquid leg is entered first with Chase-Limit; the other leg hedges the actual fill.

Exit / rotation:
  * passive maker exit when the funding edge is gone (P below threshold, or the accruing rate below
    break-even), or when a candidate's EV rate beats this cycle's by ``rotation_margin`` after paying the
    round-trip to switch.
"""
from __future__ import annotations

import math
from decimal import Decimal

from ..config import StrategyName
from ..core.exchange.instruments import CarryPair
from ..core.ids import CycleIdFactory
from ..core.math import gatekeeper
from ..core.math.fees import roundtrip_bps
from ..core.math.precision import PrecisionError, plan_spot_perp_hedge
from ..core.types import ZERO, Category, Side
from ..execution.hedging import BASE, hedge_target, mirror_exit_qty
from ..execution.state_machine import Cycle, CycleState, Leg
from ..ml.signals import FundingSignals
from ..ops.logging import get
from .base import AlphaOpportunity, BaseAlphaStrategy, MarketContext, size_cap, unrealized_pnl

log = get(__name__)

HOUR_MS = 3_600_000


class DeltaNeutralFundingStrategy(BaseAlphaStrategy):
    name = StrategyName.FUNDING
    tag = "fd"

    def __init__(self, ctx: MarketContext, signals: FundingSignals, max_candidates: int = 12) -> None:
        super().__init__(ctx)
        self.signals = signals
        self.max_candidates = max_candidates
        self.ids = CycleIdFactory()
        self._basis_mean: dict[str, float] = {}
        self._candidates: list[CarryPair] = []

    # ------------------------------------------------------------------ helpers
    def _fees(self, pair: CarryPair, spot_first: bool) -> tuple[float, float]:
        """(round-trip fee bps, spot base-fee rate on entry).

        The first leg is chased in and exited passively (maker both ways); the other leg hedges and mirrors
        with IOC (taker both ways).
        """
        fs = self.ctx.fees.get(Category.SPOT, pair.spot.symbol)
        fp = self.ctx.fees.get(Category.LINEAR, pair.perp.symbol)
        rt = roundtrip_bps([(fs, spot_first, spot_first), (fp, not spot_first, not spot_first)])
        return rt, float(fs.taker if not spot_first else fs.maker)

    async def position_pnl(self, c: Cycle, pair: CarryPair) -> Decimal | None:
        """Realised + funding received + mark-to-mid − estimated exit fees (USDT)."""
        unreal = unrealized_pnl(self.ctx, c)
        if unreal is None:
            return None
        spot_leg = next(lg for lg in c.legs if lg.category is Category.SPOT)
        notional = (spot_leg.filled_qty - spot_leg.exit_filled_qty) * spot_leg.avg_price
        rt_bps, _ = self._fees(pair, True)
        exit_fees = notional * Decimal(str(rt_bps / 2 / 10_000))
        return c.realized_pnl + await self.ctx.store.funding_total(c.cycle_id) + unreal - exit_fees

    def breakeven_rate(self, pair: CarryPair) -> float:
        """Per-interval funding needed to pay the round trip within K settlements."""
        rt, _ = self._fees(pair, True)
        return rt / 10_000 / self.ctx.settings.funding_min_cycles_k

    def observe_basis(self, pair: CarryPair, basis_bps: float) -> None:
        prev = self._basis_mean.get(pair.base)
        self._basis_mean[pair.base] = basis_bps if prev is None else prev + 0.02 * (basis_bps - prev)

    def symbols_of_interest(self) -> list[tuple[Category, str]]:
        out = []
        for p in self._candidates:
            out += [(Category.SPOT, p.spot.symbol), (Category.LINEAR, p.perp.symbol)]
        return out

    def _preselect(self) -> list[CarryPair]:
        """Cheap ticker-level screen of every spot+perp pair; keeps the best funding candidates for L2 work."""
        s = self.ctx.settings
        rows = []
        for pair in self.ctx.registry.carry_pairs():
            tp = self.ctx.ticker(Category.LINEAR, pair.perp.symbol)
            ts = self.ctx.ticker(Category.SPOT, pair.spot.symbol)
            if tp is None or ts is None or tp.funding_rate <= 0:
                continue
            if float(min(tp.turnover_24h, ts.turnover_24h)) < s.min_24h_turnover_usdt:
                continue
            if tp.spread_bps > s.max_spread_bps or ts.spread_bps > s.max_spread_bps:
                continue
            apy = gatekeeper.annualised_pct(float(tp.funding_rate), pair.perp.funding_interval_min)
            rows.append((apy, pair))
        rows.sort(key=lambda r: r[0], reverse=True)
        self._candidates = [p for _, p in rows[: self.max_candidates]]
        return self._candidates

    # ------------------------------------------------------------------ scan
    async def scan(self, budget: Decimal, exposure: dict[str, Decimal]) -> list[AlphaOpportunity]:
        s, ctx = self.ctx.settings, self.ctx
        out: list[AlphaOpportunity] = []
        now = ctx.clock_ms()
        for pair in self._preselect():
            if not (ctx.cb.allows_new_risk(pair.spot.symbol) and ctx.cb.allows_new_risk(pair.perp.symbol)):
                continue
            bs, bp = ctx.book(pair.spot), ctx.book(pair.perp)
            tp = ctx.ticker(Category.LINEAR, pair.perp.symbol)
            if bs is None or bp is None or tp is None:
                continue
            spot_ask, perp_bid = bs.best_ask(), bp.best_bid()
            per_unit_perp = perp_bid / float(pair.perp.multiplier)
            basis_bps = (per_unit_perp - spot_ask) / spot_ask * 10_000
            self.observe_basis(pair, basis_bps)
            spot_depth = float(bs.depth_qty(False, 5)) * spot_ask
            perp_depth = float(bp.depth_qty(True, 5)) * perp_bid
            spot_first = spot_depth <= perp_depth                 # less liquid leg first
            rt_bps, spot_fee = self._fees(pair, spot_first)
            breakeven = rt_bps / 10_000 / s.funding_min_cycles_k
            rate = float(tp.funding_rate)
            prob, version = self.signals.persistence(pair.perp.symbol, rate, breakeven)
            if prob < s.funding_min_persistence_prob:
                continue
            notional = size_cap(ctx, [(bs, True), (bp, False)], exposure.get(pair.base, ZERO), budget)
            if notional <= 0:
                continue
            target_base = Decimal(str(float(notional) / spot_ask))
            try:
                plan = plan_spot_perp_hedge(pair.spot, pair.perp, target_base, Decimal(str(spot_fee)))
            except PrecisionError:
                continue
            horizon = s.funding_min_cycles_k * pair.perp.funding_interval_min * 60_000
            entry_latency = ctx.latency.adaptive_timeout_ms(s.chase_max_ms + s.hedge_timeout_ms, 1000)
            captured = gatekeeper.fundings_in_window(tp.next_funding_ms, pair.perp.funding_interval_min, now,
                                                     entry_latency, horizon)
            alpha = gatekeeper.funding_alpha_bps(rate, prob, s.funding_min_cycles_k, captured)
            alpha += basis_bps - self._basis_mean.get(pair.base, basis_bps)
            # slippage: only the taker (hedge) leg walks the book; the chased leg rests at the touch
            if spot_first:
                est = bp.simulate_execution(False, float(plan.perp_qty))
            else:
                est = bs.simulate_execution(True, float(plan.spot_gross_qty))
            ev = gatekeeper.evaluate(alpha, rt_bps, est.slippage_bps if est.complete else math.inf, 0.0,
                                     s.min_ev_bps, (f"p={prob:.2f}/{version}", f"captured={captured}"))
            if not ev.admitted:
                continue
            hold_s = horizon / 1000
            out.append(AlphaOpportunity(
                self.name, pair.perp.symbol, (pair.spot, pair.perp), ev,
                Decimal(str(float(plan.spot_gross_qty) * spot_ask)), hold_s,
                ev.net_ev_bps / (hold_s / 3600),
                {"spot_qty": str(plan.spot_gross_qty), "perp_qty": str(plan.perp_qty), "spot_first": spot_first,
                 "spot_fee": spot_fee, "prob": prob, "model": version, "rate": rate}))
        out.sort(key=lambda o: o.score, reverse=True)
        return out

    # ------------------------------------------------------------------ execute
    async def execute(self, opp: AlphaOpportunity) -> Cycle | None:
        spot, perp = opp.instruments
        p = opp.plan
        spot_leg = Leg(1, Category.SPOT, spot.symbol, Side.BUY, Decimal(p["spot_qty"]))
        perp_leg = Leg(2, Category.LINEAR, perp.symbol, Side.SELL, Decimal(p["perp_qty"]), multiplier=perp.multiplier)
        legs = [spot_leg, perp_leg] if p["spot_first"] else [
            Leg(1, Category.LINEAR, perp.symbol, Side.SELL, Decimal(p["perp_qty"]), multiplier=perp.multiplier),
            Leg(2, Category.SPOT, spot.symbol, Side.BUY, Decimal(p["spot_qty"]))]
        cid = self.ids.new(self.tag)
        meta = {"hedge_mode": BASE, "entry_score": opp.score, "rate": p["rate"], "prob": p["prob"]}
        if not p["spot_first"]:
            meta["hedge_fee_base"] = str(p["spot_fee"])
        c = Cycle(cid, self.name.value, CycleState.INIT, legs, trace_id=cid, entry_ev_bps=opp.ev.net_ev_bps,
                  model_version=p["model"], meta=meta)
        await self.ctx.executor.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
        return c

    # ------------------------------------------------------------------ manage
    async def manage(self, cycles: list[Cycle], best_new: list[AlphaOpportunity]) -> None:
        s = self.ctx.settings
        for c in cycles:
            if c.state is not CycleState.HEDGED:
                continue
            perp_leg = next(lg for lg in c.legs if lg.category is Category.LINEAR)
            perp = self.ctx.registry.get(Category.LINEAR, perp_leg.symbol)
            spot = self.ctx.registry.get(Category.SPOT, next(lg for lg in c.legs if lg.category is Category.SPOT).symbol)
            tp = self.ctx.ticker(Category.LINEAR, perp.symbol)
            if tp is None:
                continue
            pair = CarryPair(spot, perp)
            breakeven = self.breakeven_rate(pair)
            prob, _ = self.signals.persistence(perp.symbol, float(tp.funding_rate), breakeven)
            rate = float(tp.funding_rate)
            reason, forced = "", False
            if rate < 0:
                settled = self.signals.history.rates(perp.symbol, 2)
                sustained = len(settled) == 2 and all(r < 0 for r in settled)
                forced = sustained or rate < -breakeven
                reason = (f"funding negative ({rate:.6f})" + (", sustained" if sustained else "")
                          + (", deeper than break-even" if rate < -breakeven else ""))
            elif prob < s.funding_min_persistence_prob / 2:
                reason = f"persistence fell to {prob:.2f}"
            else:
                current = float(c.meta.get("entry_score", 0.0)) * (prob / max(float(c.meta.get("prob", 1.0)), 1e-9))
                rt_bps, _ = self._fees(pair, True)
                for opp in best_new:
                    if opp.key == perp.symbol:
                        continue
                    switch_cost_per_h = rt_bps * 2 / max(opp.expected_hold_s / 3600, 1e-9)
                    if opp.score - switch_cost_per_h >= s.rotation_margin * max(current, 1e-9):
                        reason = f"rotation to {opp.key}: {opp.score:.2f} vs {current:.2f} bps/h"
                        break
            if not reason:
                continue
            if not forced:
                # never realise a loss for an opportunistic exit: leave only when the whole cycle is in profit
                pnl = await self.position_pnl(c, pair)
                if pnl is None or pnl < 0:
                    log.info("funding_exit_deferred", cycle_id=c.cycle_id, reason=reason,
                             pnl=None if pnl is None else str(pnl))
                    continue
            log.info("funding_exit", cycle_id=c.cycle_id, reason=reason, forced=forced)
            await self.ctx.executor.passive_exit(c, mirror_exit_qty)
