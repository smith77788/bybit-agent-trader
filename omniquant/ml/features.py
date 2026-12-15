"""Leakage-free feature engineering shared by training and live inference.

Every feature of a row stamped ``t`` is computed only from observations whose timestamp is ``≤ t`` (a kline
counts at its *close* time). The exact same functions build the training matrix and the live feature vector, so
there is no train/serve skew.

Model 1 — funding persistence. Rows are taken at each funding settlement; the label asks whether the next ``k``
settlements all clear a break-even threshold ``b``. The threshold is itself a feature (rows are replicated over a
grid of thresholds), so one model answers ``P(persist ≥ b)`` for whatever break-even the live fee/slippage
estimate implies.

Model 2 — passive fill / adverse selection over a short horizon (default 500 ms). Rows are microstructure
snapshots *oriented* to the side of a hypothetical quote (bid: +1, ask: −1), so flow toward the quote has the
same sign on both sides.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

import numpy as np

LN2x4 = 4.0 * math.log(2.0)
HOUR_MS = 3_600_000

# ------------------------------------------------------------------------------------------------ Model 1


FUNDING_FEATURES: tuple[str, ...] = (
    "threshold_bps", "interval_h",
    "r_lag1", "r_lag2", "r_lag3", "r_mean_9", "r_std_9", "r_mean_21", "r_frac_pos_21", "r_trend",
    "r_margin_lag1", "r_frac_above_21",
    "prem_last", "prem_mean_24h", "prem_slope_8h",
    "oi_chg_24h", "oi_accel_8h",
    "park_vol_24h", "park_vol_ratio",
)

THRESHOLD_GRID_BPS: tuple[float, ...] = (0.5, 1.0, 2.0, 3.0, 5.0, 8.0)


@dataclass(slots=True)
class FundingSeries:
    """Market history of one perpetual. All timestamps in ms, ascending. Rates are fractions per interval."""

    symbol: str
    interval_h: float = 8.0
    fund_ts: np.ndarray = field(default_factory=lambda: np.empty(0, np.int64))
    fund_rate: np.ndarray = field(default_factory=lambda: np.empty(0))
    prem_ts: np.ndarray = field(default_factory=lambda: np.empty(0, np.int64))     # hourly close time
    prem_close: np.ndarray = field(default_factory=lambda: np.empty(0))
    oi_ts: np.ndarray = field(default_factory=lambda: np.empty(0, np.int64))
    oi_val: np.ndarray = field(default_factory=lambda: np.empty(0))
    k_ts: np.ndarray = field(default_factory=lambda: np.empty(0, np.int64))        # hourly close time
    k_high: np.ndarray = field(default_factory=lambda: np.empty(0))
    k_low: np.ndarray = field(default_factory=lambda: np.empty(0))

    def __post_init__(self) -> None:
        self._sort()

    def _sort(self) -> None:
        for ts_name, cols in (("fund_ts", ("fund_rate",)), ("prem_ts", ("prem_close",)), ("oi_ts", ("oi_val",)),
                              ("k_ts", ("k_high", "k_low"))):
            ts = np.asarray(getattr(self, ts_name), dtype=np.int64)
            if ts.size == 0:
                setattr(self, ts_name, ts)
                continue
            ts, idx = np.unique(ts, return_index=True)          # sorted + de-duplicated (first wins)
            setattr(self, ts_name, ts)
            for c in cols:
                setattr(self, c, np.asarray(getattr(self, c), dtype=float)[idx])

    def merge(self, other: FundingSeries) -> FundingSeries:
        """Union of two histories (``other`` wins on duplicate timestamps)."""
        def cat(a: np.ndarray, b: np.ndarray) -> np.ndarray:
            return np.concatenate([b, a])

        out = FundingSeries(
            self.symbol, other.interval_h,
            cat(self.fund_ts, other.fund_ts), cat(self.fund_rate, other.fund_rate),
            cat(self.prem_ts, other.prem_ts), cat(self.prem_close, other.prem_close),
            cat(self.oi_ts, other.oi_ts), cat(self.oi_val, other.oi_val),
            cat(self.k_ts, other.k_ts), cat(self.k_high, other.k_high), cat(self.k_low, other.k_low))
        return out


def _upto(ts: np.ndarray, t: int) -> int:
    """Number of observations with timestamp ≤ t."""
    return int(np.searchsorted(ts, t, side="right"))


def _value_at(ts: np.ndarray, vals: np.ndarray, t: int) -> float:
    n = _upto(ts, t)
    return float(vals[n - 1]) if n else float("nan")


def parkinson_vol(high: np.ndarray, low: np.ndarray) -> float:
    """Parkinson (1980) range-based volatility per bar: sqrt(mean(ln(H/L)²) / (4 ln 2))."""
    ok = (high > 0) & (low > 0)
    if not ok.any():
        return float("nan")
    hl = np.log(high[ok] / low[ok])
    return float(math.sqrt(float(np.mean(hl * hl)) / LN2x4))


def funding_feature_row(s: FundingSeries, t: int, threshold_bps: float) -> dict[str, float]:
    """Features of ``s`` as known at time ``t`` (ms). Missing inputs become NaN (LightGBM handles them)."""
    nan = float("nan")
    b = threshold_bps / 1e4
    n = _upto(s.fund_ts, t)
    r = s.fund_rate[:n]

    def lag(i: int) -> float:
        return float(r[-i]) if n >= i else nan

    last9, last21 = r[-9:], r[-21:]
    row: dict[str, float] = {
        "threshold_bps": threshold_bps, "interval_h": s.interval_h,
        "r_lag1": lag(1) * 1e4, "r_lag2": lag(2) * 1e4, "r_lag3": lag(3) * 1e4,
        "r_mean_9": float(last9.mean()) * 1e4 if last9.size else nan,
        "r_std_9": float(last9.std(ddof=1)) * 1e4 if last9.size > 1 else nan,
        "r_mean_21": float(last21.mean()) * 1e4 if last21.size else nan,
        "r_frac_pos_21": float((last21 > 0).mean()) if last21.size else nan,
        "r_frac_above_21": float((last21 >= b).mean()) if last21.size else nan,
    }
    row["r_trend"] = row["r_lag1"] - row["r_mean_9"]
    row["r_margin_lag1"] = row["r_lag1"] - threshold_bps

    # basis (premium index), hourly bars closed by t
    m = _upto(s.prem_ts, t)
    p = s.prem_close[:m]
    row["prem_last"] = float(p[-1]) * 1e4 if m else nan
    row["prem_mean_24h"] = float(p[-24:].mean()) * 1e4 if m else nan
    row["prem_slope_8h"] = (float(p[-1] - p[-9]) * 1e4 / 8.0) if m >= 9 else nan

    # open interest dynamics (log changes)
    oi_now = _value_at(s.oi_ts, s.oi_val, t)
    oi_24 = _value_at(s.oi_ts, s.oi_val, t - 24 * HOUR_MS)
    oi_8 = _value_at(s.oi_ts, s.oi_val, t - 8 * HOUR_MS)
    oi_16 = _value_at(s.oi_ts, s.oi_val, t - 16 * HOUR_MS)

    def lchg(a: float, b_: float) -> float:
        return math.log(a / b_) if a > 0 and b_ > 0 else nan

    row["oi_chg_24h"] = lchg(oi_now, oi_24)
    row["oi_accel_8h"] = lchg(oi_now, oi_8) - lchg(oi_8, oi_16)

    # realised range volatility
    q = _upto(s.k_ts, t)
    v24 = parkinson_vol(s.k_high[max(0, q - 24):q], s.k_low[max(0, q - 24):q]) if q else nan
    v7d = parkinson_vol(s.k_high[max(0, q - 168):q], s.k_low[max(0, q - 168):q]) if q else nan
    row["park_vol_24h"] = v24 * 1e4
    row["park_vol_ratio"] = v24 / v7d if v7d and v7d > 0 and not math.isnan(v24) else nan
    return row


def funding_label(s: FundingSeries, i: int, k: int, threshold_bps: float) -> tuple[int, float] | None:
    """Label for the row at settlement index ``i``: (all next k ≥ b, mean(next k) − b in bps). None if unknown."""
    if i + k >= len(s.fund_rate):
        return None
    nxt = s.fund_rate[i + 1:i + 1 + k] * 1e4
    return int(bool((nxt >= threshold_bps).all())), float(nxt.mean() - threshold_bps)


@dataclass(slots=True)
class Dataset:
    X: np.ndarray
    y: np.ndarray
    t: np.ndarray                 # row timestamp (ms) — used for time-ordered folds
    label_end: np.ndarray         # timestamp at which the label became known (purging)
    features: tuple[str, ...]
    edge: np.ndarray | None = None        # realised economic edge per row (bps) for Sharpe gates
    baseline: np.ndarray | None = None    # heuristic probability on the same rows

    def __len__(self) -> int:
        return int(self.y.size)


def build_funding_dataset(series: list[FundingSeries], k: int,
                          thresholds: tuple[float, ...] = THRESHOLD_GRID_BPS, min_history: int = 9) -> Dataset:
    from .signals import heuristic_persistence

    rows: list[list[float]] = []
    ys: list[int] = []
    ts: list[int] = []
    ends: list[int] = []
    edges: list[float] = []
    base: list[float] = []
    for s in series:
        n = len(s.fund_rate)
        for i in range(min_history - 1, n):
            t = int(s.fund_ts[i])
            for b in thresholds:
                lab = funding_label(s, i, k, b)
                if lab is None:
                    break
                feat = funding_feature_row(s, t, b)
                rows.append([feat[f] for f in FUNDING_FEATURES])
                ys.append(lab[0])
                edges.append(lab[1])
                ts.append(t)
                ends.append(int(s.fund_ts[i + k]))
                # baseline: heuristic using rates up to and including i, with r_i standing in for "current"
                base.append(heuristic_persistence(list(s.fund_rate[:i + 1]), b / 1e4, k, float(s.fund_rate[i])))
    order = np.argsort(np.asarray(ts, dtype=np.int64), kind="stable")
    X = np.asarray(rows, dtype=float).reshape(-1, len(FUNDING_FEATURES))[order]
    return Dataset(X, np.asarray(ys, dtype=np.int8)[order], np.asarray(ts, dtype=np.int64)[order],
                   np.asarray(ends, dtype=np.int64)[order], FUNDING_FEATURES,
                   np.asarray(edges, dtype=float)[order], np.asarray(base, dtype=float)[order])


# ------------------------------------------------------------------------------------------------ Model 2

RAW_MICRO: tuple[str, ...] = (
    "vpin", "spread_ticks", "imbalance_5", "sigma",
    "ofi_1", "ofi_3", "ofi_5", "ofi_10", "ofi_z_1", "ofi_z_3", "ofi_z_5", "ofi_z_10",
)
_SIGNED = frozenset({"imbalance_5", "ofi_1", "ofi_3", "ofi_5", "ofi_10", "ofi_z_1", "ofi_z_3", "ofi_z_5", "ofi_z_10",
                     "ofi_z_5_lag1", "ofi_z_5_lag2", "ofi_z_5_d"})

FILL_FEATURES: tuple[str, ...] = (
    "vpin", "vpin_d1s", "spread_ticks", "imbalance_5", "sigma",
    "ofi_1", "ofi_3", "ofi_5", "ofi_10", "ofi_z_1", "ofi_z_3", "ofi_z_5", "ofi_z_10",
    "ofi_z_5_lag1", "ofi_z_5_lag2", "ofi_z_5_d",
)


class MicroHistory:
    """Adds lagged / differenced dynamics to raw snapshots using only the past (live and training alike)."""

    def __init__(self, vpin_lookback_ms: int = 1000, maxlen: int = 64) -> None:
        self.lookback = vpin_lookback_ms
        self._hist: dict[str, deque[tuple[int, dict[str, float]]]] = {}
        self.maxlen = maxlen

    def derive(self, symbol: str, ts_ms: int, raw: dict[str, float]) -> dict[str, float]:
        h = self._hist.setdefault(symbol, deque(maxlen=self.maxlen))
        nan = float("nan")
        out = {k: float(raw.get(k, nan)) for k in RAW_MICRO}
        prev1 = h[-1][1] if len(h) >= 1 else None
        prev2 = h[-2][1] if len(h) >= 2 else None
        out["ofi_z_5_lag1"] = prev1["ofi_z_5"] if prev1 else nan
        out["ofi_z_5_lag2"] = prev2["ofi_z_5"] if prev2 else nan
        out["ofi_z_5_d"] = out["ofi_z_5"] - out["ofi_z_5_lag1"]
        old = nan
        for ts, snap in reversed(h):
            if ts_ms - ts >= self.lookback:
                old = snap["vpin"]
                break
        out["vpin_d1s"] = out["vpin"] - old
        h.append((ts_ms, out))
        return out


def orient(feats: dict[str, float], side: int) -> list[float]:
    """Feature vector for a passive quote on ``side`` (+1 bid, −1 ask): signed flow is multiplied by ``side``."""
    return [feats.get(f, float("nan")) * (side if f in _SIGNED else 1) for f in FILL_FEATURES]


@dataclass(slots=True)
class MicroFrame:
    """Columnar microstructure capture of one symbol (as written by the collector)."""

    ts: np.ndarray
    bid: np.ndarray
    ask: np.ndarray
    raw: dict[str, np.ndarray]
    trade_ts: np.ndarray
    trade_px: np.ndarray
    trade_buy: np.ndarray            # taker side is buy


def fill_labels(f: MicroFrame, horizon_ms: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Per snapshot: (bid_filled, bid_adverse, ask_filled, ask_adverse, known).

    A bid resting at the best bid at ``t`` fills if, in ``(t, t+H]``, a taker *sell* prints at or below it or the
    best ask touches it. It is adverse if it fills and the mid at ``t+H`` sits below the fill price (ask: mirror).
    ``known`` is False for snapshots whose horizon extends past the end of the capture.
    """
    n = f.ts.size
    mid = (f.bid + f.ask) / 2
    end = f.ts + horizon_ms
    known = end <= (f.ts[-1] if n else 0)
    j_end = np.searchsorted(f.ts, end, side="right") - 1          # last snapshot at or before t+H
    mid_h = mid[np.clip(j_end, 0, max(n - 1, 0))] if n else mid
    tr_lo = np.searchsorted(f.trade_ts, f.ts, side="right")
    tr_hi = np.searchsorted(f.trade_ts, end, side="right")
    sells_px = np.where(~f.trade_buy, f.trade_px, np.inf)
    buys_px = np.where(f.trade_buy, f.trade_px, -np.inf)
    bid_fill = np.zeros(n, bool)
    ask_fill = np.zeros(n, bool)
    for i in range(n):
        lo, hi = tr_lo[i], tr_hi[i]
        if hi > lo:
            if sells_px[lo:hi].min() <= f.bid[i]:
                bid_fill[i] = True
            if buys_px[lo:hi].max() >= f.ask[i]:
                ask_fill[i] = True
        if i + 1 <= j_end[i]:
            seg = slice(i + 1, j_end[i] + 1)
            if not bid_fill[i] and f.ask[seg].min() <= f.bid[i]:
                bid_fill[i] = True
            if not ask_fill[i] and f.bid[seg].max() >= f.ask[i]:
                ask_fill[i] = True
    bid_adv = bid_fill & (mid_h < f.bid)
    ask_adv = ask_fill & (mid_h > f.ask)
    return bid_fill, bid_adv, ask_fill, ask_adv, known


def build_fill_datasets(frames: dict[str, MicroFrame], horizon_ms: int = 500) -> tuple[Dataset, Dataset]:
    """(fill dataset over all oriented snapshots, adverse dataset over filled ones only)."""
    from .signals import heuristic_fill

    fx: list[list[float]] = []
    fy: list[int] = []
    ft: list[int] = []
    fb: list[float] = []
    ax: list[list[float]] = []
    ay: list[int] = []
    at: list[int] = []
    ab: list[float] = []
    for sym, f in frames.items():
        if f.ts.size < 3:
            continue
        hist = MicroHistory()
        bf, ba, af, aa, known = fill_labels(f, horizon_ms)
        for i in range(f.ts.size):
            raw = {k: float(v[i]) for k, v in f.raw.items()}
            feats = hist.derive(sym, int(f.ts[i]), raw)
            if not known[i]:
                continue
            t = int(f.ts[i])
            h_fill, h_adv = heuristic_fill(raw)
            for side, filled, adv in ((1, bf[i], ba[i]), (-1, af[i], aa[i])):
                vec = orient(feats, side)
                fx.append(vec)
                fy.append(int(filled))
                ft.append(t)
                fb.append(h_fill)
                if filled:
                    ax.append(vec)
                    ay.append(int(adv))
                    at.append(t)
                    ab.append(h_adv)

    def mk(x: list[list[float]], y: list[int], t: list[int], b: list[float]) -> Dataset:
        tt = np.asarray(t, dtype=np.int64)
        o = np.argsort(tt, kind="stable")
        return Dataset(np.asarray(x, dtype=float).reshape(-1, len(FILL_FEATURES))[o], np.asarray(y, np.int8)[o],
                       tt[o], tt[o] + horizon_ms, FILL_FEATURES, baseline=np.asarray(b, dtype=float)[o])

    return mk(fx, fy, ft, fb), mk(ax, ay, at, ab)
