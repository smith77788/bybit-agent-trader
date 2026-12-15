"""LightGBM binary classifiers, evaluation metrics and purged walk-forward validation."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np

from .features import Dataset

DEFAULT_PARAMS: dict[str, Any] = {
    "objective": "binary",
    "learning_rate": 0.05,
    "num_leaves": 15,
    "min_data_in_leaf": 40,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "lambda_l2": 1.0,
    "verbosity": -1,
    "num_threads": 2,
    "seed": 7,
    "deterministic": True,
}


# ------------------------------------------------------------------------------------------------ metrics

def roc_auc(y: np.ndarray, p: np.ndarray) -> float:
    """Mann–Whitney AUC with average ranks for ties. NaN when only one class is present."""
    y = np.asarray(y).astype(bool)
    pos, neg = int(y.sum()), int((~y).sum())
    if pos == 0 or neg == 0:
        return float("nan")
    order = np.argsort(p, kind="mergesort")
    ps = np.asarray(p)[order]
    ranks = np.empty(len(ps))
    i = 0
    while i < len(ps):
        j = i
        while j + 1 < len(ps) and ps[j + 1] == ps[i]:
            j += 1
        ranks[i:j + 1] = (i + j) / 2.0 + 1.0
        i = j + 1
    r = np.empty_like(ranks)
    r[order] = ranks
    return float((r[y].sum() - pos * (pos + 1) / 2.0) / (pos * neg))


def brier(y: np.ndarray, p: np.ndarray) -> float:
    return float(np.mean((np.asarray(p, float) - np.asarray(y, float)) ** 2))


def logloss(y: np.ndarray, p: np.ndarray) -> float:
    q = np.clip(np.asarray(p, float), 1e-7, 1 - 1e-7)
    yy = np.asarray(y, float)
    return float(-np.mean(yy * np.log(q) + (1 - yy) * np.log(1 - q)))


def decision_sharpe(p: np.ndarray, edge: np.ndarray, threshold: float) -> tuple[float, int]:
    """Sharpe (per decision, ×√n) of trading only rows with p ≥ threshold; returns (sharpe, n_trades)."""
    take = np.asarray(p) >= threshold
    n = int(take.sum())
    if n < 2:
        return 0.0, n
    e = np.asarray(edge)[take]
    sd = float(e.std(ddof=1))
    if sd == 0:
        return (math.inf if e.mean() > 0 else 0.0), n
    return float(e.mean() / sd * math.sqrt(n)), n


# ------------------------------------------------------------------------------------------------ model

class BinaryModel:
    """Thin, serialisable LightGBM wrapper bound to an explicit feature list."""

    def __init__(self, booster: lgb.Booster, features: tuple[str, ...]) -> None:
        if tuple(booster.feature_name()) != tuple(features):
            raise ValueError("booster feature names do not match the declared feature list")
        self.booster, self.features = booster, features

    @classmethod
    def fit(cls, X: np.ndarray, y: np.ndarray, features: tuple[str, ...], params: dict[str, Any] | None = None,
            rounds: int = 300, valid: tuple[np.ndarray, np.ndarray] | None = None,
            early_stopping: int = 30) -> BinaryModel:
        p = {**DEFAULT_PARAMS, **(params or {})}
        if len(y) < 4 * p["min_data_in_leaf"]:
            p["min_data_in_leaf"] = max(5, len(y) // 8)
        train = lgb.Dataset(X, label=y, feature_name=list(features), free_raw_data=False)
        callbacks = []
        valid_sets = []
        if valid is not None and len(np.unique(valid[1])) == 2:
            valid_sets = [lgb.Dataset(valid[0], label=valid[1], reference=train)]
            callbacks.append(lgb.early_stopping(early_stopping, verbose=False))
        booster = lgb.train(p, train, num_boost_round=rounds, valid_sets=valid_sets or None, callbacks=callbacks)
        return cls(booster, features)

    def predict(self, X: np.ndarray) -> np.ndarray:
        it = self.booster.best_iteration or None
        return np.asarray(self.booster.predict(np.atleast_2d(X), num_iteration=it), dtype=float)

    def predict_row(self, row: dict[str, float]) -> float:
        return float(self.predict(np.asarray([[row.get(f, float("nan")) for f in self.features]], dtype=float))[0])

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        self.booster.save_model(str(tmp), num_iteration=self.booster.best_iteration or None)
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path, features: tuple[str, ...]) -> BinaryModel:
        return cls(lgb.Booster(model_file=str(path)), features)


# ------------------------------------------------------------------------------------------------ walk-forward

@dataclass(slots=True)
class FoldResult:
    train_rows: int
    test_rows: int
    auc: float
    brier: float
    baseline_auc: float = float("nan")
    baseline_brier: float = float("nan")
    sharpe: float = float("nan")
    baseline_sharpe: float = float("nan")


@dataclass(slots=True)
class WalkForwardReport:
    folds: list[FoldResult] = field(default_factory=list)

    def _mean(self, attr: str) -> float:
        vals = [getattr(f, attr) for f in self.folds if not math.isnan(getattr(f, attr))]
        return float(np.mean(vals)) if vals else float("nan")

    @property
    def auc(self) -> float:
        return self._mean("auc")

    @property
    def min_auc(self) -> float:
        vals = [f.auc for f in self.folds if not math.isnan(f.auc)]
        return min(vals) if vals else float("nan")

    @property
    def brier(self) -> float:
        return self._mean("brier")

    @property
    def baseline_auc(self) -> float:
        return self._mean("baseline_auc")

    @property
    def baseline_brier(self) -> float:
        return self._mean("baseline_brier")

    @property
    def sharpe(self) -> float:
        return self._mean("sharpe")

    @property
    def baseline_sharpe(self) -> float:
        return self._mean("baseline_sharpe")

    def as_dict(self) -> dict[str, float]:
        return {"auc": self.auc, "min_auc": self.min_auc, "brier": self.brier, "baseline_auc": self.baseline_auc,
                "baseline_brier": self.baseline_brier, "sharpe": self.sharpe,
                "baseline_sharpe": self.baseline_sharpe, "folds": float(len(self.folds))}


def purged_folds(ds: Dataset, n_folds: int, min_train_frac: float = 0.4) -> list[tuple[np.ndarray, np.ndarray]]:
    """Expanding-window splits in time order. Training rows whose label resolves after the test window starts
    are purged, so no label information leaks across the boundary."""
    n = len(ds)
    if n == 0:
        return []
    start = int(n * min_train_frac)
    edges = np.linspace(start, n, n_folds + 1).astype(int)
    out: list[tuple[np.ndarray, np.ndarray]] = []
    for a, b in zip(edges[:-1], edges[1:], strict=True):
        if b <= a:
            continue
        test_start_t = ds.t[a]
        train_idx = np.nonzero((np.arange(n) < a) & (ds.label_end < test_start_t))[0]
        # rows sharing the boundary timestamp belong to the test side only
        test_idx = np.arange(a, b)
        if train_idx.size and test_idx.size:
            out.append((train_idx, test_idx))
    return out


def walk_forward(ds: Dataset, n_folds: int, params: dict[str, Any] | None = None, rounds: int = 300,
                 decision_threshold: float = 0.6) -> WalkForwardReport:
    rep = WalkForwardReport()
    for tr, te in purged_folds(ds, n_folds):
        ytr = ds.y[tr]
        if len(np.unique(ytr)) < 2:
            continue
        # last 15 % of the training window (time-ordered) is the early-stopping set
        cut = int(len(tr) * 0.85)
        fit_idx, val_idx = tr[:cut], tr[cut:]
        model = BinaryModel.fit(ds.X[fit_idx], ds.y[fit_idx], ds.features, params, rounds,
                                valid=(ds.X[val_idx], ds.y[val_idx]) if val_idx.size >= 20 else None)
        p = model.predict(ds.X[te])
        fr = FoldResult(len(tr), len(te), roc_auc(ds.y[te], p), brier(ds.y[te], p))
        if ds.baseline is not None:
            fr.baseline_auc = roc_auc(ds.y[te], ds.baseline[te])
            fr.baseline_brier = brier(ds.y[te], ds.baseline[te])
        if ds.edge is not None:
            fr.sharpe, _ = decision_sharpe(p, ds.edge[te], decision_threshold)
            if ds.baseline is not None:
                fr.baseline_sharpe, _ = decision_sharpe(ds.baseline[te], ds.edge[te], decision_threshold)
        rep.folds.append(fr)
    return rep


@dataclass(frozen=True, slots=True)
class PromotionDecision:
    promote: bool
    reason: str


def promotion_gate(rep: WalkForwardReport, min_auc: float, min_folds: int = 2,
                   incumbent: dict[str, Any] | None = None) -> PromotionDecision:
    """A candidate goes live only if it is out-of-sample useful, stable, beats the heuristic and the incumbent."""
    if len(rep.folds) < min_folds:
        return PromotionDecision(False, f"only {len(rep.folds)} valid folds")
    if math.isnan(rep.auc) or rep.auc < min_auc:
        return PromotionDecision(False, f"mean AUC {rep.auc:.3f} < {min_auc}")
    if rep.min_auc < 0.5:
        return PromotionDecision(False, f"a fold has AUC {rep.min_auc:.3f} < 0.5 (unstable)")
    if not math.isnan(rep.baseline_brier) and rep.brier > rep.baseline_brier:
        return PromotionDecision(False, f"Brier {rep.brier:.4f} worse than heuristic {rep.baseline_brier:.4f}")
    if not math.isnan(rep.baseline_sharpe) and not math.isnan(rep.sharpe) and rep.sharpe < rep.baseline_sharpe:
        return PromotionDecision(False, f"decision Sharpe {rep.sharpe:.2f} < heuristic {rep.baseline_sharpe:.2f}")
    if incumbent:
        inc_auc = float(incumbent.get("auc", float("nan")))
        if not math.isnan(inc_auc) and rep.auc < inc_auc - 0.005:
            return PromotionDecision(False, f"AUC {rep.auc:.3f} below incumbent {inc_auc:.3f}")
    return PromotionDecision(True, f"AUC {rep.auc:.3f} (min {rep.min_auc:.3f}), Brier {rep.brier:.4f}")
