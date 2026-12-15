"""Active-model registry: loads promoted models, wires them into the signal objects, watches their live quality
and rolls back to the heuristic when a model under-performs it."""
from __future__ import annotations

import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ..execution.store import Store
from ..ops import logging as oqlog
from .features import FILL_FEATURES, FUNDING_FEATURES, THRESHOLD_GRID_BPS, MicroHistory, funding_feature_row, orient
from .history import HistoryStore
from .models import BinaryModel, brier
from .signals import FillSignals, FundingSignals, heuristic_fill

log = oqlog.get("oq.ml.registry")

FUNDING_MODEL = "funding_persistence"
FILL_MODEL = "fill_probability"
ADVERSE_MODEL = "adverse_selection"
FEATURES: dict[str, tuple[str, ...]] = {FUNDING_MODEL: FUNDING_FEATURES, FILL_MODEL: FILL_FEATURES,
                                        ADVERSE_MODEL: FILL_FEATURES}

AlertFn = Callable[[str, str, dict[str, Any]], Awaitable[None]]


@dataclass(slots=True)
class LiveMonitor:
    """Rolling out-of-sample comparison of model vs heuristic probabilities on resolved outcomes."""

    window: int = 300
    min_n: int = 60
    tolerance: float = 0.01
    _rows: deque[tuple[float, float, int]] = field(default_factory=deque)

    def __post_init__(self) -> None:
        self._rows = deque(self._rows, maxlen=self.window)

    def add(self, p_model: float, p_heur: float, y: int) -> None:
        self._rows.append((p_model, p_heur, y))

    @property
    def n(self) -> int:
        return len(self._rows)

    def scores(self) -> tuple[float, float]:
        a = np.asarray(self._rows, dtype=float).reshape(-1, 3)
        return brier(a[:, 2], a[:, 0]), brier(a[:, 2], a[:, 1])

    def degraded(self) -> tuple[bool, str]:
        if self.n < self.min_n:
            return False, ""
        bm, bh = self.scores()
        if bm > bh + self.tolerance:
            return True, f"live Brier {bm:.4f} > heuristic {bh:.4f} over {self.n} outcomes"
        return False, ""

    def reset(self) -> None:
        self._rows.clear()


class ModelRegistry:
    def __init__(self, store: Store, model_dir: Path, history: HistoryStore, funding: FundingSignals,
                 fills: FillSignals, k: int, alert: AlertFn,
                 clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000) -> None:
        self.store, self.model_dir, self.history = store, model_dir, history
        self.funding, self.fills, self.k, self.alert, self.clock_ms = funding, fills, k, alert, clock_ms
        self.models: dict[str, tuple[BinaryModel, str]] = {}
        self.monitor = LiveMonitor()
        self._pending: dict[tuple[str, int, float], tuple[float, float, float]] = {}
        self._micro = MicroHistory()

    # ------------------------------------------------------------------ files
    def path_for(self, name: str, version: str) -> Path:
        return self.model_dir / name / f"{version}.txt"

    async def load_active(self) -> list[str]:
        loaded = []
        for name, feats in FEATURES.items():
            row = await self.store.active_model(name)
            if row is None:
                continue
            path = Path(row["path"])
            try:
                model = BinaryModel.load(path, feats)
            except Exception as e:      # corrupt/missing file → heuristic, and record why
                await self.store.deactivate_model(name, f"load failed: {e!r}")
                await self.alert("warning", f"Model {name} could not be loaded, using heuristic", {"path": str(path)})
                continue
            self.models[name] = (model, row["version"])
            loaded.append(f"{name}@{row['version']}")
        self._wire()
        return loaded

    def install(self, name: str, model: BinaryModel, version: str) -> None:
        self.models[name] = (model, version)
        if name == FUNDING_MODEL:
            self.monitor.reset()
            self._pending.clear()
        self._wire()

    async def rollback(self, name: str, reason: str) -> None:
        self.models.pop(name, None)
        await self.store.deactivate_model(name, reason)
        self._wire()
        log.warning("model_rollback", model=name, reason=reason)
        await self.alert("warning", f"Model {name} rolled back to heuristic", {"reason": reason})

    def version(self, name: str) -> str | None:
        m = self.models.get(name)
        return m[1] if m else None

    # ------------------------------------------------------------------ signal wiring
    def _wire(self) -> None:
        fm = self.models.get(FUNDING_MODEL)
        self.funding.model = self._funding_fn(*fm) if fm else None
        self.funding.on_prediction = self._record_funding if fm else None
        self.fills.model = self._fill_fn() if (FILL_MODEL in self.models or ADVERSE_MODEL in self.models) else None

    def _funding_fn(self, model: BinaryModel, version: str) -> Callable[[str, float, float], tuple[float, str] | None]:
        lo, hi = THRESHOLD_GRID_BPS[0], THRESHOLD_GRID_BPS[-1]

        def fn(symbol: str, current_rate: float, breakeven: float) -> tuple[float, str] | None:
            s = self.history.series.get(symbol)
            b_bps = breakeven * 1e4
            if s is None or s.fund_ts.size < 9 or not (lo <= b_bps <= hi):
                return None          # outside the trained domain → heuristic
            p = model.predict_row(funding_feature_row(s, self.clock_ms(), b_bps))
            return float(np.clip(p, 0.0, 1.0)), version

        return fn

    def _fill_fn(self) -> Callable[[str, dict[str, float]], tuple[float, float, str] | None]:
        def fn(symbol: str, feats: dict[str, float]) -> tuple[float, float, str] | None:
            derived = self._micro.derive(symbol, self.clock_ms(), feats)
            rows = np.asarray([orient(derived, 1), orient(derived, -1)], dtype=float)
            h_fill, h_adv = heuristic_fill(feats)
            fill, adv, tags = h_fill, h_adv, []
            if (m := self.models.get(FILL_MODEL)) is not None:
                fill = float(m[0].predict(rows).mean())
                tags.append(m[1])
            if (m := self.models.get(ADVERSE_MODEL)) is not None:
                adv = float(m[0].predict(rows).max())
                tags.append(m[1])
            return fill, adv, "+".join(tags)

        return fn

    # ------------------------------------------------------------------ live monitoring (Model 1)
    def _record_funding(self, symbol: str, breakeven: float, p_model: float, p_heur: float) -> None:
        s = self.history.series.get(symbol)
        if s is None or s.fund_ts.size == 0:
            return
        key = (symbol, int(s.fund_ts[-1]), round(breakeven * 1e4, 1))
        if key not in self._pending and len(self._pending) < 5000:
            self._pending[key] = (p_model, p_heur, breakeven * 1e4)

    async def check_live(self) -> None:
        """Resolve predictions whose k settlements have printed; roll back if the model trails the heuristic."""
        for key in list(self._pending):
            symbol, settle_ts, _ = key
            s = self.history.series.get(symbol)
            if s is None:
                continue
            after = s.fund_rate[s.fund_ts > settle_ts]
            if after.size < self.k:
                continue
            p_model, p_heur, b_bps = self._pending.pop(key)
            y = int(bool((after[:self.k] * 1e4 >= b_bps).all()))
            self.monitor.add(p_model, p_heur, y)
        bad, why = self.monitor.degraded()
        if bad and FUNDING_MODEL in self.models:
            await self.rollback(FUNDING_MODEL, why)
            self.monitor.reset()
