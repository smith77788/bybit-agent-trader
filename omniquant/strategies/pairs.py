"""KalmanPairsArbitrageStrategy: market-neutral stat-arb on cointegrated USDT perpetuals.

Universe: the most liquid perps. Every ``reselect_s`` the candidate pairs are re-tested on the sampled log
prices: return correlation, Engle-Granger (ADF on the OLS residual, p < ``pairs_adf_pvalue``) and Hurst
exponent of the residual (H < ``pairs_hurst_max``). Each accepted pair runs a Kalman filter for β_t.

Entry: |Z| > ``pairs_z_entry``, both legs non-toxic (VPIN < crit), Gatekeeper admits the expected reversion
(OU half-life) net of four fee legs and L2 slippage. Position: short the rich leg, long the cheap leg, value-
weighted by β (log-price regression ⇒ value_x = β·value_y).
Exit: |Z| < ``pairs_z_exit`` (passive), |Z| > ``pairs_z_stop`` (structural break → taker stop), or time stop
at four half-lives.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal

import numpy as np

from ..config import StrategyName
from ..core.ids import CycleIdFactory
from ..core.market_data.kalman import KalmanHedge, KalmanState
from ..core.market_data.orderbook import L2Book
from ..core.market_data.stationarity import adf, hurst
from ..core.market_data.vpin import VPIN
from ..core.math import gatekeeper
from ..core.math.fees import roundtrip_bps
from ..core.math.precision import floor_to
from ..core.types import ZERO, Category, Instrument, Side
from ..execution.hedging import NOTIONAL, hedge_target, mirror_exit_qty
from ..execution.state_machine import Cycle, CycleState, Leg
from ..ops.logging import get
from .base import AlphaOpportunity, BaseAlphaStrategy, MarketContext, size_cap

log = get(__name__)


@dataclass(slots=True)
class PairModel:
    y: Instrument
    x: Instrument
    kf: KalmanHedge
    half_life_s: float
    adf_p: float
    hurst: float
    last: KalmanState | None = None

    @property
    def key(self) -> str:
        return f"{self.y.symbol}/{self.x.symbol}"


@dataclass(slots=True)
class Series:
    ts: deque[int] = field(default_factory=lambda: deque(maxlen=4000))
    logp: deque[float] = field(default_factory=lambda: deque(maxlen=4000))


def half_life(resid: np.ndarray) -> float:
    """OU half-life (in samples) from the AR(1) fit Δs_t = a + b·s_{t−1}."""
    s0, ds = resid[:-1], np.diff(resid)
    X = np.column_stack([np.ones(len(s0)), s0])
    (_, b), *_ = np.linalg.lstsq(X, ds, rcond=None)
    if b >= 0 or b <= -1:
        return math.inf
    return float(-math.log(2) / math.log(1 + b))


def engle_granger(ly: np.ndarray, lx: np.ndarray) -> tuple[float, float, np.ndarray]:
    X = np.column_stack([np.ones(len(lx)), lx])
    coef, *_ = np.linalg.lstsq(X, ly, rcond=None)
    resid = ly - X @ coef
    return float(coef[1]), adf(resid).pvalue, resid


class KalmanPairsArbitrageStrategy(BaseAlphaStrategy):
    name = StrategyName.PAIRS
    tag = "pr"

    def __init__(self, ctx: MarketContext, vpins: dict[str, VPIN], universe_size: int = 16,
                 sample_ms: int = 1000, min_samples: int = 600, max_pairs: int = 6, min_corr: float = 0.8,
                 reselect_s: float = 3600.0) -> None:
        super().__init__(ctx)
        self.vpins = vpins
        self.universe_size, self.sample_ms, self.min_samples = universe_size, sample_ms, min_samples
        self.max_pairs, self.min_corr, self.reselect_s = max_pairs, min_corr, reselect_s
        self.series: dict[str, Series] = {}
        self.pairs: dict[str, PairModel] = {}
        self.universe: list[Instrument] = []
        self.ids = CycleIdFactory()
        self._last_select = 0
        self._last_sample: dict[str, int] = {}

    # ------------------------------------------------------------------ data
    def seed(self, symbol: str, ts_and_close: list[tuple[int, float]]) -> None:
        s = self.series.setdefault(symbol, Series())
        for ts, px in ts_and_close:
            if px > 0 and (not s.ts or ts > s.ts[-1]):
                s.ts.append(ts)
                s.logp.append(math.log(px))

    def on_book(self, category: Category, symbol: str, book: L2Book, ts_ms: int) -> None:
        if category is not Category.LINEAR or not book.valid:
            return
        if ts_ms - self._last_sample.get(symbol, 0) < self.sample_ms:
            return
        self._last_sample[symbol] = ts_ms
        mid = book.mid()
        self.seed(symbol, [(ts_ms, mid)])
        for pm in self.pairs.values():
            if symbol in (pm.y.symbol, pm.x.symbol):
                self._update_pair(pm)

    def _update_pair(self, pm: PairModel) -> None:
        sy, sx = self.series.get(pm.y.symbol), self.series.get(pm.x.symbol)
        if not sy or not sx or not sy.logp or not sx.logp:
            return
        pm.last = pm.kf.update(sy.logp[-1], sx.logp[-1])

    def symbols_of_interest(self) -> list[tuple[Category, str]]:
        return [(Category.LINEAR, i.symbol) for i in self.universe]

    def _refresh_universe(self) -> None:
        rows = []
        for inst in self.ctx.registry.all(Category.LINEAR):
            t = self.ctx.ticker(Category.LINEAR, inst.symbol)
            if inst.trading and inst.quote == "USDT" and t is not None and \
                    float(t.turnover_24h) >= self.ctx.settings.min_24h_turnover_usdt:
                rows.append((float(t.turnover_24h), inst))
        rows.sort(key=lambda r: r[0], reverse=True)
        self.universe = [i for _, i in rows[: self.universe_size]]

    def select_pairs(self) -> None:
        """Re-test cointegration on aligned samples and rebuild the active pair set."""
        s = self.ctx.settings
        syms = [i for i in self.universe if len(self.series.get(i.symbol, Series()).logp) >= self.min_samples]
        if len(syms) < 2:
            return
        n = min(len(self.series[i.symbol].logp) for i in syms)
        mat = np.array([list(self.series[i.symbol].logp)[-n:] for i in syms])
        rets = np.diff(mat, axis=1)
        corr = np.corrcoef(rets)
        cands = []
        for a in range(len(syms)):
            for b in range(a + 1, len(syms)):
                if corr[a, b] < self.min_corr:
                    continue
                beta, pval, resid = engle_granger(mat[a], mat[b])
                if pval >= s.pairs_adf_pvalue or beta <= 0:
                    continue
                h = hurst(resid)
                hl = half_life(resid)
                if h >= s.pairs_hurst_max or not math.isfinite(hl):
                    continue
                cands.append((pval, h, hl, syms[a], syms[b], resid))
        cands.sort(key=lambda c: (c[0], c[1]))
        new: dict[str, PairModel] = {}
        for pval, h, hl, y, x, _ in cands[: self.max_pairs]:
            key = f"{y.symbol}/{x.symbol}"
            pm = self.pairs.get(key) or PairModel(y, x, KalmanHedge(warmup=min(200, n // 3)), hl * self.sample_ms / 1000,
                                                  pval, h)
            pm.half_life_s, pm.adf_p, pm.hurst = hl * self.sample_ms / 1000, pval, h
            if key not in self.pairs:
                sy, sx = self.series[y.symbol], self.series[x.symbol]
                for vy, vx in zip(list(sy.logp)[-n:], list(sx.logp)[-n:]):
                    pm.last = pm.kf.update(vy, vx)
            new[key] = pm
        self.pairs = new
        log.info("pairs_selected", pairs=list(new))

    # ------------------------------------------------------------------ scan
    def _toxic(self, symbol: str) -> bool:
        v = self.vpins.get(symbol)
        return v is not None and v.buckets >= 10 and v.value > self.ctx.settings.vpin_crit

    async def scan(self, budget: Decimal, exposure: dict[str, Decimal]) -> list[AlphaOpportunity]:
        s, ctx = self.ctx.settings, self.ctx
        now = ctx.clock_ms()
        if not self.universe or now - self._last_select > self.reselect_s * 1000:
            self._refresh_universe()
            self.select_pairs()
            self._last_select = now
        out = []
        for pm in self.pairs.values():
            st = pm.last
            if st is None or not pm.kf.ready or abs(st.zscore) < s.pairs_z_entry or abs(st.zscore) >= s.pairs_z_stop:
                continue
            if any(self._toxic(i.symbol) or not ctx.cb.allows_new_risk(i.symbol) for i in (pm.y, pm.x)):
                continue
            by, bx = ctx.book(pm.y), ctx.book(pm.x)
            if by is None or bx is None:
                continue
            y_side = Side.SELL if st.zscore > 0 else Side.BUY
            x_side = y_side.opposite
            beta = abs(st.beta)
            sd = pm.kf.spread_sd
            hold_s = min(4 * pm.half_life_s, 86_400.0)
            reversion = 1 - 0.5 ** (hold_s / pm.half_life_s)
            alpha = (abs(st.zscore) - s.pairs_z_exit) * sd * 10_000 * reversion
            # less liquid leg first (chased), the other hedges with IOC
            dy = float(by.depth_qty(y_side is Side.SELL, 5)) * by.mid()
            dx = float(bx.depth_qty(x_side is Side.SELL, 5)) * bx.mid()
            y_first = dy <= dx
            fy, fx = ctx.fees.get(Category.LINEAR, pm.y.symbol), ctx.fees.get(Category.LINEAR, pm.x.symbol)
            # every cost is expressed in bps of the y-leg notional; the x leg is β times larger
            rt = roundtrip_bps([(fy, y_first, y_first)]) + beta * roundtrip_bps([(fx, not y_first, not y_first)])
            exposure_coin = max(exposure.get(pm.y.base, ZERO), exposure.get(pm.x.base, ZERO))
            notional_y = size_cap(ctx, [(by, y_side is Side.BUY), (bx, x_side is Side.BUY)], exposure_coin,
                                  budget / Decimal(str(1 + beta)))
            if notional_y <= 0:
                continue
            qty_y = floor_to(notional_y / Decimal(str(by.mid())), pm.y.step)
            qty_x = floor_to(notional_y * Decimal(str(beta)) / Decimal(str(bx.mid())), pm.x.step)
            if qty_y < pm.y.min_qty or qty_x < pm.x.min_qty:
                continue
            hedge_book, hedge_side, hedge_qty = (bx, x_side, qty_x) if y_first else (by, y_side, qty_y)
            est = hedge_book.simulate_execution(hedge_side is Side.BUY, float(hedge_qty))
            slip = (est.slippage_bps * (beta if y_first else 1.0)) if est.complete else math.inf
            ev = gatekeeper.evaluate(alpha, rt, slip, 0.0, s.min_ev_bps,
                                     (f"z={st.zscore:.2f}", f"beta={beta:.3f}", f"hl={pm.half_life_s:.0f}s"))
            if not ev.admitted:
                continue
            out.append(AlphaOpportunity(self.name, pm.key, (pm.y, pm.x), ev,
                                        notional_y * Decimal(str(1 + beta)), hold_s, ev.net_ev_bps / (hold_s / 3600),
                                        {"y_side": y_side.value, "qty_y": str(qty_y), "qty_x": str(qty_x),
                                         "beta": beta, "y_first": y_first, "z": st.zscore,
                                         "half_life_s": pm.half_life_s}))
        out.sort(key=lambda o: o.score, reverse=True)
        return out

    async def execute(self, opp: AlphaOpportunity) -> Cycle | None:
        y, x = opp.instruments
        p = opp.plan
        y_side = Side(p["y_side"])
        ly = Leg(1, Category.LINEAR, y.symbol, y_side, Decimal(p["qty_y"]), multiplier=y.multiplier)
        lx = Leg(2, Category.LINEAR, x.symbol, y_side.opposite, Decimal(p["qty_x"]), multiplier=x.multiplier)
        beta = float(p["beta"])
        if p["y_first"]:
            legs, ratio, second = [ly, lx], beta, x
        else:
            ly.index, lx.index = 2, 1
            legs, ratio, second = [lx, ly], 1 / beta, y
        cid = self.ids.new(self.tag)
        book2 = self.ctx.book(second)
        ref2 = Decimal(str(book2.mid())) if book2 is not None else Decimal(0)
        meta = {"hedge_mode": NOTIONAL, "beta": ratio, "leg2_ref_price": str(ref2), "pair": opp.key,
                "half_life_s": p["half_life_s"], "entry_z": p["z"], "opened_ms": self.ctx.clock_ms()}
        c = Cycle(cid, self.name.value, CycleState.INIT, legs, trace_id=cid, entry_ev_bps=opp.ev.net_ev_bps,
                  meta=meta)

        def hedge(cy: Cycle, l1: Leg, inst2: Instrument) -> Decimal:
            b = self.ctx.book(inst2)
            return hedge_target(cy, l1, inst2, Decimal(str(b.mid())) if b is not None else None)

        await self.ctx.executor.open_cycle(c, hedge)
        return c

    async def manage(self, cycles: list[Cycle], best_new: list[AlphaOpportunity]) -> None:
        s = self.ctx.settings
        now = self.ctx.clock_ms()
        for c in cycles:
            if c.state is not CycleState.HEDGED:
                continue
            pm = self.pairs.get(str(c.meta.get("pair", "")))
            age_s = (now - int(c.meta.get("opened_ms", now))) / 1000
            hl = float(c.meta.get("half_life_s", 3600))
            if pm is None or pm.last is None:
                if age_s > 4 * hl:
                    await self.ctx.executor.passive_exit(c, mirror_exit_qty)
                continue
            z = pm.last.zscore
            entry_sign = math.copysign(1, float(c.meta.get("entry_z", z)))
            if abs(z) >= s.pairs_z_stop and math.copysign(1, z) == entry_sign:
                log.warning("pairs_stop", cycle_id=c.cycle_id, z=z)
                await self.ctx.executor.force_close(c, f"spread divergence |z|={abs(z):.2f} ≥ stop")
            elif abs(z) <= s.pairs_z_exit or math.copysign(1, z) != entry_sign or age_s > 4 * hl:
                await self.ctx.executor.passive_exit(c, mirror_exit_qty)
