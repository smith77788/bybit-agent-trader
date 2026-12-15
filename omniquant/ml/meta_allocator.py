"""Meta-Allocator: market-regime detection plus a contextual Thompson-sampling bandit that splits deployable
capital across strategies and learns from realised cycle outcomes.

Regimes (evaluated in priority order):

* ``liquidation_cascade`` — aggregate open interest drops ≥ 3 % in an hour while BTC moves ≥ 2.5 hourly σ;
* ``funding_spike``       — the 90th percentile of |annualised funding| across the universe is ≥ 30 %;
* ``high_vol_trend``      — 24 h range volatility ≥ 1.5 × its 30-day level, or |24 h return| ≥ 2 daily σ;
* ``low_vol_range``       — everything else.

A regime change needs two consecutive confirmations (hysteresis), except a cascade which applies at once.

Each (regime, strategy) arm keeps a Normal-Inverse-Gamma posterior over per-cycle PnL (bps), fed with
exponentially age-discounted outcomes. Weights are the share of Thompson draws each strategy wins, blended
with the configured priors by evidence (λ = n₀ / (n₀ + effective outcomes)), floored for exploration, and
scaled by a regime risk multiplier. Per-asset and per-order rails are enforced downstream by ``size_cap``.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

import numpy as np

from ..config import StrategyName
from ..core.types import ZERO
from ..execution.state_machine import Cycle


class Regime(StrEnum):
    LOW_VOL_RANGE = "low_vol_range"
    HIGH_VOL_TREND = "high_vol_trend"
    FUNDING_SPIKE = "funding_spike"
    LIQUIDATION_CASCADE = "liquidation_cascade"


DEFAULT_PRIORS: dict[StrategyName, float] = {
    StrategyName.FUNDING: 0.70, StrategyName.PAIRS: 0.15, StrategyName.MM: 0.10, StrategyName.TRIANGULAR: 0.05}

# regime → (overall risk scale, per-strategy multiplier)
REGIME_POLICY: dict[Regime, tuple[float, dict[StrategyName, float]]] = {
    Regime.LOW_VOL_RANGE: (1.0, {}),
    Regime.FUNDING_SPIKE: (1.0, {}),
    Regime.HIGH_VOL_TREND: (0.7, {StrategyName.MM: 0.5, StrategyName.PAIRS: 0.7}),
    Regime.LIQUIDATION_CASCADE: (0.25, {StrategyName.MM: 0.0, StrategyName.TRIANGULAR: 0.0,
                                        StrategyName.PAIRS: 0.0}),
}


@dataclass(frozen=True, slots=True)
class RegimeInputs:
    vol_24h: float           # BTC Parkinson σ per hour over the last 24 h
    vol_30d: float           # same over 30 days
    ret_24h: float           # BTC log return, 24 h
    ret_1h: float            # BTC log return, 1 h
    oi_chg_1h: float         # aggregate (BTC+ETH) open-interest log change, 1 h
    funding_p90_apr: float   # 90th percentile of |funding| annualised, in percent


def classify(x: RegimeInputs) -> Regime:
    sigma_h = x.vol_30d if x.vol_30d > 0 else x.vol_24h
    if sigma_h > 0 and x.oi_chg_1h <= -0.03 and abs(x.ret_1h) >= 2.5 * sigma_h:
        return Regime.LIQUIDATION_CASCADE
    if x.funding_p90_apr >= 30.0:
        return Regime.FUNDING_SPIKE
    if x.vol_30d > 0 and (x.vol_24h >= 1.5 * x.vol_30d or abs(x.ret_24h) >= 2.0 * x.vol_30d * math.sqrt(24)):
        return Regime.HIGH_VOL_TREND
    return Regime.LOW_VOL_RANGE


class RegimeDetector:
    def __init__(self, confirmations: int = 2) -> None:
        self.confirmations = confirmations
        self.current = Regime.LOW_VOL_RANGE
        self._candidate: Regime | None = None
        self._count = 0
        self.last_inputs: RegimeInputs | None = None

    def update(self, x: RegimeInputs) -> Regime:
        self.last_inputs = x
        r = classify(x)
        if r is self.current:
            self._candidate, self._count = None, 0
        elif r is Regime.LIQUIDATION_CASCADE:
            self.current, self._candidate, self._count = r, None, 0
        else:
            if r is self._candidate:
                self._count += 1
            else:
                self._candidate, self._count = r, 1
            if self._count >= self.confirmations:
                self.current, self._candidate, self._count = r, None, 0
        return self.current


@dataclass(slots=True)
class NIG:
    """Normal-Inverse-Gamma posterior over the mean/variance of per-cycle PnL (bps), weighted observations."""

    m0: float = 0.0
    kappa0: float = 1.0
    alpha0: float = 2.0
    beta0: float = 400.0          # prior σ² ≈ β/(α−1) = 400 bps² → σ ≈ 20 bps
    w: float = 0.0
    sum_x: float = 0.0
    sum_x2: float = 0.0

    def add(self, x: float, weight: float = 1.0) -> None:
        self.w += weight
        self.sum_x += weight * x
        self.sum_x2 += weight * x * x

    def posterior(self) -> tuple[float, float, float, float]:
        if self.w <= 0:
            return self.m0, self.kappa0, self.alpha0, self.beta0
        xbar = self.sum_x / self.w
        ss = max(self.sum_x2 - self.w * xbar * xbar, 0.0)
        kn = self.kappa0 + self.w
        mn = (self.kappa0 * self.m0 + self.w * xbar) / kn
        an = self.alpha0 + self.w / 2
        bn = self.beta0 + ss / 2 + self.kappa0 * self.w * (xbar - self.m0) ** 2 / (2 * kn)
        return mn, kn, an, bn

    def sample_means(self, rng: np.random.Generator, n: int) -> np.ndarray:
        mn, kn, an, bn = self.posterior()
        var = bn / rng.gamma(an, 1.0, size=n)             # σ² ~ InvGamma(α, β)
        return rng.normal(mn, np.sqrt(var / kn))


@dataclass(frozen=True, slots=True)
class Allocation:
    regime: Regime
    scale: float
    weights: dict[StrategyName, float]
    evidence: dict[StrategyName, float] = field(default_factory=dict)

    def budgets(self, deployable: Decimal) -> dict[StrategyName, Decimal]:
        if deployable <= 0:
            return {s: ZERO for s in self.weights}
        return {s: (deployable * Decimal(str(self.scale * w))).quantize(Decimal("0.01"))
                for s, w in self.weights.items()}


class MetaAllocator:
    def __init__(self, strategies: tuple[StrategyName, ...], priors: dict[StrategyName, float] | None = None,
                 n0: float = 20.0, floor: float = 0.02, half_life_days: float = 14.0, draws: int = 2000,
                 seed: int | None = None) -> None:
        pri = {s: (priors or DEFAULT_PRIORS).get(s, 0.0) for s in strategies}
        tot = sum(pri.values()) or 1.0
        self.priors = {s: v / tot for s, v in pri.items()} if sum(pri.values()) else \
            {s: 1 / len(strategies) for s in strategies}
        self.strategies = strategies
        self.n0, self.floor, self.half_life_ms, self.draws = n0, floor, half_life_days * 86_400_000, draws
        self.rng = np.random.default_rng(seed)
        self.arms: dict[tuple[Regime, StrategyName], NIG] = {}

    def fit(self, outcomes: list[tuple[str, str, float, int]], now_ms: int) -> None:
        """Rebuild posteriors from (strategy, regime, pnl_bps, ts_ms) with exponential age discounting."""
        self.arms.clear()
        valid_s = {s.value: s for s in self.strategies}
        valid_r = {r.value: r for r in Regime}
        for strat, regime, pnl, ts in outcomes:
            if strat not in valid_s or regime not in valid_r or not math.isfinite(pnl):
                continue
            w = 0.5 ** (max(now_ms - ts, 0) / self.half_life_ms)
            # winsorise single outcomes so one outlier cannot dominate the posterior
            self.arms.setdefault((valid_r[regime], valid_s[strat]), NIG()).add(max(-500.0, min(500.0, pnl)), w)

    def allocate(self, regime: Regime) -> Allocation:
        scale, mult = REGIME_POLICY[regime]
        allowed = [s for s in self.strategies if mult.get(s, 1.0) > 0]
        if not allowed:
            return Allocation(regime, 0.0, {s: 0.0 for s in self.strategies})
        samples = np.stack([self.arms.get((regime, s), NIG()).sample_means(self.rng, self.draws) for s in allowed])
        wins = np.bincount(samples.argmax(axis=0), minlength=len(allowed)) / self.draws
        evidence = {s: self.arms[(regime, s)].w if (regime, s) in self.arms else 0.0 for s in allowed}
        total_w = sum(evidence.values())
        lam = self.n0 / (self.n0 + total_w)
        prior_allowed = {s: self.priors[s] for s in allowed}
        pt = sum(prior_allowed.values()) or 1.0
        raw: dict[StrategyName, float] = {}
        for i, s in enumerate(allowed):
            w = lam * prior_allowed[s] / pt + (1 - lam) * float(wins[i])
            # an arm whose posterior mean is clearly negative gets no capital beyond exploration
            arm = self.arms.get((regime, s))
            if arm is not None and evidence[s] >= 10:
                mn, kn, an, bn = arm.posterior()
                if an > 1 and mn + 2 * math.sqrt(bn / (an - 1) / kn) < 0:
                    w = 0.0
            raw[s] = max(w * mult.get(s, 1.0), self.floor)
        tot = sum(raw.values())
        weights = {s: (raw.get(s, 0.0) / tot if s in raw else 0.0) for s in self.strategies}
        return Allocation(regime, scale, weights, evidence)


def cycle_outcome_bps(c: Cycle, funding: Decimal = ZERO) -> float | None:
    """Realised PnL (incl. funding) in bps of the first leg's entry notional; None if nothing was filled."""
    legs = sorted(c.legs, key=lambda lg: lg.index)
    if not legs:
        return None
    notional = legs[0].filled_qty * legs[0].avg_price
    if notional <= 0:
        return None
    return float((c.realized_pnl + funding) / notional * Decimal(10_000))


def regime_inputs(klines_1h: list[list[str]], klines_5m: list[list[str]], oi_5m: dict[str, list[dict[str, str]]],
                  funding: list[tuple[float, float]]) -> RegimeInputs:
    """Build :class:`RegimeInputs` from raw Bybit V5 rows (klines newest first: [start, o, h, l, c, …];
    open-interest rows newest first with ``openInterest``; ``funding`` = [(rate per interval, interval hours)])."""
    from .features import parkinson_vol

    k1 = np.asarray([[float(r[2]), float(r[3]), float(r[4])] for r in reversed(klines_1h)], dtype=float)
    k1 = k1.reshape(-1, 3)
    vol_24 = parkinson_vol(k1[-24:, 0], k1[-24:, 1]) if len(k1) else 0.0
    vol_30 = parkinson_vol(k1[-720:, 0], k1[-720:, 1]) if len(k1) else 0.0
    ret_24 = math.log(k1[-1, 2] / k1[-25, 2]) if len(k1) >= 25 else 0.0
    k5 = [float(r[4]) for r in reversed(klines_5m)]
    ret_1 = math.log(k5[-1] / k5[-13]) if len(k5) >= 13 else 0.0
    chgs = []
    for rows in oi_5m.values():                     # OI is in base units, so average per-symbol log changes
        vals = [float(r["openInterest"]) for r in rows]          # newest first
        if len(vals) >= 13 and vals[0] > 0 and vals[12] > 0:
            chgs.append(math.log(vals[0] / vals[12]))
    oi_chg = float(np.mean(chgs)) if chgs else 0.0
    aprs = [abs(r) * (24.0 / h) * 365 * 100 for r, h in funding if h > 0]
    p90 = float(np.percentile(aprs, 90)) if aprs else 0.0

    def fin(v: float) -> float:
        return v if math.isfinite(v) else 0.0

    return RegimeInputs(fin(vol_24), fin(vol_30), fin(ret_24), fin(ret_1), fin(oi_chg), fin(p90))
