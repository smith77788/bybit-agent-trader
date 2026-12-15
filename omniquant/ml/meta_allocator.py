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

Capital by proof: strategies on *probation* (by default the directional ones: pairs, market making,
triangular) are capped at a token weight until their real outcomes show ``P(mean PnL > 0) ≥ promote_confidence``
over at least ``promote_min_cycles`` (Student-t posterior pooled over regimes). A promoted strategy keeps full
access until confidence falls below 0.5. Any strategy whose confidence drops below ``demote_confidence`` (after
≥ 10 outcomes) is put back on the token weight. Capital freed by caps goes to the uncapped strategies.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

import numpy as np
from scipy.stats import t as student_t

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

    def merge(self, other: NIG) -> None:
        self.w += other.w
        self.sum_x += other.sum_x
        self.sum_x2 += other.sum_x2

    def prob_positive(self) -> float:
        """Posterior P(mean > 0): Student-t with 2α d.o.f., location m, scale sqrt(β / (α κ))."""
        mn, kn, an, bn = self.posterior()
        scale = math.sqrt(bn / (an * kn))
        return float(student_t.cdf(mn / scale, 2 * an)) if scale > 0 else float(mn > 0)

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
    capped: frozenset[StrategyName] = frozenset()

    def budgets(self, deployable: Decimal) -> dict[StrategyName, Decimal]:
        if deployable <= 0:
            return {s: ZERO for s in self.weights}
        return {s: (deployable * Decimal(str(self.scale * w))).quantize(Decimal("0.01"))
                for s, w in self.weights.items()}


class MetaAllocator:
    def __init__(self, strategies: tuple[StrategyName, ...], priors: dict[StrategyName, float] | None = None,
                 n0: float = 20.0, floor: float = 0.02, half_life_days: float = 14.0, draws: int = 2000,
                 seed: int | None = None, probation: frozenset[StrategyName] = frozenset(),
                 probation_weight: float = 0.02, promote_confidence: float = 0.9, promote_min_cycles: int = 30,
                 demote_confidence: float = 0.2) -> None:
        pri = {s: (priors or DEFAULT_PRIORS).get(s, 0.0) for s in strategies}
        tot = sum(pri.values()) or 1.0
        self.priors = {s: v / tot for s, v in pri.items()} if sum(pri.values()) else \
            {s: 1 / len(strategies) for s in strategies}
        self.strategies = strategies
        self.n0, self.floor, self.half_life_ms, self.draws = n0, floor, half_life_days * 86_400_000, draws
        self.rng = np.random.default_rng(seed)
        self.arms: dict[tuple[Regime, StrategyName], NIG] = {}
        self.probation, self.probation_weight = probation, probation_weight
        self.promote_confidence, self.promote_min, self.demote_confidence = (
            promote_confidence, promote_min_cycles, demote_confidence)
        self.promoted: set[StrategyName] = set()
        self.counts: dict[StrategyName, int] = {}
        self.arm_counts: dict[tuple[Regime, StrategyName], int] = {}

    def confidence(self, strategy: StrategyName) -> tuple[float, float]:
        """(effective outcomes, P(mean > 0)) pooled across regimes."""
        pooled = NIG()
        for (_, s), arm in self.arms.items():
            if s is strategy:
                pooled.merge(arm)
        return pooled.w, pooled.prob_positive()

    def capped(self, regime: Regime | None = None) -> frozenset[StrategyName]:
        """Strategies limited to the token weight: unproven probationers everywhere, plus (for ``regime``) any
        strategy whose outcomes in that regime show P(mean > 0) < ``demote_confidence``."""
        out = set()
        for s in self.strategies:
            if s in self.probation and s not in self.promoted:
                out.add(s)
                continue
            regimes = [regime] if regime is not None else list(Regime)
            for r in regimes:
                arm = self.arms.get((r, s))
                if arm is not None and self.arm_counts.get((r, s), 0) >= 10 and \
                        arm.prob_positive() < self.demote_confidence:
                    out.add(s)
        return frozenset(out)

    def _update_promotions(self) -> None:
        for s in self.probation:
            n, p = self.confidence(s)
            if s in self.promoted:
                if p < 0.5:
                    self.promoted.discard(s)
            elif self.counts.get(s, 0) >= self.promote_min and p >= self.promote_confidence:
                self.promoted.add(s)

    def fit(self, outcomes: list[tuple[str, str, float, int]], now_ms: int) -> None:
        """Rebuild posteriors from (strategy, regime, pnl_bps, ts_ms) with exponential age discounting."""
        self.arms.clear()
        self.counts = {}
        self.arm_counts = {}
        valid_s = {s.value: s for s in self.strategies}
        valid_r = {r.value: r for r in Regime}
        for strat, regime, pnl, ts in outcomes:
            if strat not in valid_s or regime not in valid_r or not math.isfinite(pnl):
                continue
            w = 0.5 ** (max(now_ms - ts, 0) / self.half_life_ms)
            # winsorise single outcomes so one outlier cannot dominate the posterior
            self.arms.setdefault((valid_r[regime], valid_s[strat]), NIG()).add(max(-500.0, min(500.0, pnl)), w)
            self.counts[valid_s[strat]] = self.counts.get(valid_s[strat], 0) + 1
            key = (valid_r[regime], valid_s[strat])
            self.arm_counts[key] = self.arm_counts.get(key, 0) + 1
        self._update_promotions()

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
        caps = self.capped(regime)
        excess = sum(max(weights[s] - self.probation_weight, 0.0) for s in caps)
        for s in caps:
            weights[s] = min(weights[s], self.probation_weight)
        free = [s for s in allowed if s not in caps]
        free_tot = sum(weights[s] for s in free)
        if excess > 0 and free_tot > 0:
            for s in free:
                weights[s] += excess * weights[s] / free_tot
        return Allocation(regime, scale, weights, evidence, caps)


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
