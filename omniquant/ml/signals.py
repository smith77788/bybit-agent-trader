"""Model-or-heuristic signals consumed by strategies.

Each signal first asks the active ML model (if one is registered and healthy); otherwise it falls back to a
deterministic, documented heuristic so trading never depends on an untrained or degraded model.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

HEURISTIC = "heuristic"


@dataclass(frozen=True, slots=True)
class FundingObservation:
    ts_ms: int
    rate: float


class FundingHistory:
    """Settled funding rates per symbol (oldest → newest), fed by the collector and REST backfill."""

    def __init__(self, maxlen: int = 500) -> None:
        self._data: dict[str, deque[FundingObservation]] = {}
        self.maxlen = maxlen

    def add(self, symbol: str, ts_ms: int, rate: float) -> None:
        q = self._data.setdefault(symbol, deque(maxlen=self.maxlen))
        if q and ts_ms <= q[-1].ts_ms:
            return
        q.append(FundingObservation(ts_ms, rate))

    def rates(self, symbol: str, n: int | None = None) -> list[float]:
        q = self._data.get(symbol)
        if not q:
            return []
        vals = [o.rate for o in q]
        return vals[-n:] if n else vals

    def symbols(self) -> list[str]:
        return list(self._data)


def heuristic_persistence(rates: list[float], breakeven: float, k: int, current: float,
                          window: int = 30, half_life: float = 10.0) -> float:
    """P(next ``k`` settlements all ≥ break-even) from a recency-weighted Beta(1,1) posterior per interval.

    q̂ = (Σ w_i·1{r_i ≥ b} + 1) / (Σ w_i + 2),  w_i = 2^{−age_i / half_life};  P = q̂^k.
    The current (accruing) rate must itself clear break-even, otherwise P = 0.
    """
    if current < breakeven:
        return 0.0
    recent = rates[-window:]
    num, den = 1.0, 2.0
    n = len(recent)
    for i, r in enumerate(recent):
        w = 2.0 ** (-(n - 1 - i) / half_life)
        den += w
        if r >= breakeven:
            num += w
    q = num / den
    return q ** k


ModelFn = Callable[[str, float, float], tuple[float, str] | None]
"""(symbol, current_rate, breakeven_rate) → (probability, model_version) or None to defer to the heuristic."""

PredictionHook = Callable[[str, float, float, float], None]
"""(symbol, breakeven_rate, model_probability, heuristic_probability) — used for live model monitoring."""


class FundingSignals:
    def __init__(self, history: FundingHistory, k: int) -> None:
        self.history, self.k = history, k
        self.model: ModelFn | None = None
        self.on_prediction: PredictionHook | None = None

    def heuristic(self, symbol: str, current_rate: float, breakeven: float) -> float:
        return heuristic_persistence(self.history.rates(symbol), breakeven, self.k, current_rate)

    def persistence(self, symbol: str, current_rate: float, breakeven: float) -> tuple[float, str]:
        h = self.heuristic(symbol, current_rate, breakeven)
        if self.model is not None and current_rate >= breakeven:
            out = self.model(symbol, current_rate, breakeven)
            if out is not None:
                if self.on_prediction is not None:
                    self.on_prediction(symbol, breakeven, out[0], h)
                return out
        return h, HEURISTIC


def heuristic_fill(features: dict[str, float]) -> tuple[float, float]:
    """(fill probability, adverse-selection probability) from VPIN, one-sided flow and spread width.

    Toxicity rises with VPIN and the magnitude of standardised order-flow imbalance; fill odds fall with the
    spread in ticks (queue position proxy) and with toxicity.
    """
    vpin = features.get("vpin", 0.0)
    vpin = 0.0 if vpin != vpin else vpin
    ofi_z = features.get("ofi_z_5", 0.0)
    ofi_z = 0.0 if ofi_z != ofi_z else abs(ofi_z)
    adverse = min(1.0, 0.5 * vpin + 0.15 * ofi_z)
    spread_ticks = features.get("spread_ticks", 1.0)
    spread_ticks = max(1.0 if spread_ticks != spread_ticks else spread_ticks, 1.0)
    fill = min(1.0, 0.6 / spread_ticks + 0.2 * (1 - vpin))
    return fill, adverse


FillModelFn = Callable[[str, dict[str, float]], tuple[float, float, str] | None]


class FillSignals:
    """Maker fill probability and adverse-selection risk for the next 500 ms."""

    def __init__(self) -> None:
        self.model: FillModelFn | None = None

    def evaluate(self, symbol: str, features: dict[str, float]) -> tuple[float, float, str]:
        """Returns (fill_probability, adverse_selection_probability, version)."""
        if self.model is not None:
            out = self.model(symbol, features)
            if out is not None:
                return out
        fill, adverse = heuristic_fill(features)
        return fill, adverse, HEURISTIC
