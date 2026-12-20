"""Self-learning loop: periodic retraining with purged walk-forward validation, promotion gates against the
heuristic and the incumbent, and out-of-time re-validation of the incumbent (rollback when it decays)."""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from ..config import Settings
from ..execution.store import Store
from ..ops import logging as oqlog
from .collector import HistoryNotAdmitted, load_micro_frames
from .features import Dataset, build_fill_datasets, build_funding_dataset
from .models import BinaryModel, WalkForwardReport, brier, promotion_gate, roc_auc, walk_forward
from .registry import ADVERSE_MODEL, FEATURES, FILL_MODEL, FUNDING_MODEL, ModelRegistry

log = oqlog.get("oq.ml.trainer")

LAST_TRAIN_KEY = "ml_last_train_ms"
DATA_RETRY_MS = 3_600_000          # when every model lacked data, try again in an hour rather than a day
MIN_ROWS = {FUNDING_MODEL: 2000, FILL_MODEL: 5000, ADVERSE_MODEL: 1000}
MIN_UNSEEN_ROWS = 300


@dataclass(slots=True)
class TrainOutcome:
    model: str
    status: str            # promoted | rejected | skipped | rolled_back
    reason: str
    version: str = ""
    metrics: dict[str, float] | None = None


def _version(name: str, ts_ms: int) -> str:
    return f"{name}-{datetime.fromtimestamp(ts_ms / 1000, UTC).strftime('%Y%m%dT%H%M%S')}"


def _final_fit(ds: Dataset) -> BinaryModel:
    cut = int(len(ds) * 0.85)
    return BinaryModel.fit(ds.X[:cut], ds.y[:cut], ds.features,
                           valid=(ds.X[cut:], ds.y[cut:]) if len(ds) - cut >= 20 else None)


class Trainer:
    def __init__(self, settings: Settings, store: Store, registry: ModelRegistry,
                 clock_ms: Any = lambda: time.time_ns() // 1_000_000) -> None:
        self.s, self.store, self.registry, self.clock_ms = settings, store, registry, clock_ms

    # ------------------------------------------------------------------ incumbent re-validation
    async def _revalidate(self, name: str, ds: Dataset) -> TrainOutcome | None:
        """Score the live model on rows it has never seen (stamped after it was trained)."""
        active = await self.store.active_model(name)
        current = self.registry.models.get(name)
        if active is None or current is None or ds.baseline is None:
            return None
        unseen = ds.t > int(active["trained_ms"])
        if unseen.sum() < MIN_UNSEEN_ROWS or len(np.unique(ds.y[unseen])) < 2:
            return None
        p = current[0].predict(ds.X[unseen])
        y, base = ds.y[unseen], ds.baseline[unseen]
        bm, bh = brier(y, p), brier(y, base)
        auc = roc_auc(y, p)
        if bm > bh + 0.005 or (not math.isnan(auc) and auc < 0.5):
            reason = f"out-of-time Brier {bm:.4f} vs heuristic {bh:.4f}, AUC {auc:.3f} on {int(unseen.sum())} rows"
            await self.registry.rollback(name, reason)
            return TrainOutcome(name, "rolled_back", reason)
        return None

    # ------------------------------------------------------------------ one model
    async def _train(self, name: str, ds: Dataset) -> TrainOutcome:
        if len(ds) < MIN_ROWS[name] or len(np.unique(ds.y)) < 2:
            return TrainOutcome(name, "skipped", f"{len(ds)} rows (need {MIN_ROWS[name]}) or one class")
        rb = await self._revalidate(name, ds)
        rep: WalkForwardReport = await asyncio.to_thread(walk_forward, ds, self.s.walk_forward_folds, None, 300,
                                                         self.s.funding_min_persistence_prob)
        active = await self.store.active_model(name)
        incumbent = active["metrics"] if active and self.registry.models.get(name) else None
        decision = promotion_gate(rep, self.s.min_model_auc, incumbent=incumbent)
        metrics = {k: v for k, v in rep.as_dict().items() if not (isinstance(v, float) and math.isnan(v))}
        metrics["rows"] = float(len(ds))
        version = _version(name, self.clock_ms())
        if not decision.promote:
            await self.store.register_model(name, version, {**metrics, "rejected": decision.reason}, "", False)
            log.info("model_rejected", model=name, reason=decision.reason, **metrics)
            if rb is not None:
                return TrainOutcome(name, "rolled_back", f"{rb.reason}; candidate rejected: {decision.reason}",
                                    metrics=metrics)
            return TrainOutcome(name, "rejected", decision.reason, version, metrics)
        model = await asyncio.to_thread(_final_fit, ds)
        path = self.registry.path_for(name, version)
        await asyncio.to_thread(model.save, path)
        reloaded = BinaryModel.load(path, FEATURES[name])          # what goes live is exactly what is on disk
        await self.store.register_model(name, version, metrics, str(path), True)
        self.registry.install(name, reloaded, version)
        log.info("model_promoted", model=name, version=version, **metrics)
        return TrainOutcome(name, "promoted", decision.reason, version, metrics)

    # ------------------------------------------------------------------ full cycle
    async def run_once(self) -> list[TrainOutcome]:
        out: list[TrainOutcome] = []
        series = list(self.registry.history.series.values())
        funding_ds = await asyncio.to_thread(build_funding_dataset, series, self.s.funding_min_cycles_k)
        out.append(await self._train(FUNDING_MODEL, funding_ds))

        since = self.clock_ms() - 14 * 86_400_000
        try:
            frames = await asyncio.to_thread(load_micro_frames, Path(self.s.data_dir), since)
        except HistoryNotAdmitted as e:
            log.warning("microstructure_training_deferred", reason=str(e))
            out.extend(TrainOutcome(name, "skipped", str(e)) for name in (FILL_MODEL, ADVERSE_MODEL))
        else:
            fill_ds, adverse_ds = await asyncio.to_thread(build_fill_datasets, frames, 500)
            out.append(await self._train(FILL_MODEL, fill_ds))
            out.append(await self._train(ADVERSE_MODEL, adverse_ds))
        stamp = self.clock_ms()
        if all(r.status == "skipped" for r in out):
            stamp -= max(int(self.s.retrain_interval_h * 3_600_000) - DATA_RETRY_MS, 0)
        await self.store.set_state(LAST_TRAIN_KEY, stamp)
        return out

    async def due(self) -> bool:
        last = await self.store.get_state(LAST_TRAIN_KEY, 0)
        return self.clock_ms() - int(last or 0) >= self.s.retrain_interval_h * 3_600_000

    async def run(self, on_result: Any = None, poll_s: float = 600.0) -> None:
        while True:
            if await self.due():
                # Record the attempt before training starts. If the process is killed
                # mid-run (e.g. out of memory), a restart must not retrain at once and
                # die again; run_once() overwrites this stamp when it completes.
                await self.store.set_state(LAST_TRAIN_KEY, self.clock_ms())
                try:
                    results = await self.run_once()
                    if on_result is not None:
                        await on_result(results)
                except Exception as e:     # training failure never touches trading: heuristics stay in place
                    log.error("training_failed", error=repr(e))
                    await self.store.set_state(LAST_TRAIN_KEY, self.clock_ms())
            await asyncio.sleep(poll_s)
