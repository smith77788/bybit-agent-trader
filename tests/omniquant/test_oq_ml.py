"""ML layer: leakage-free features, metrics, walk-forward, persistence, registry/rollback, trainer, allocator."""
from __future__ import annotations

import asyncio
import contextlib
import math
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest
from test_oq_execution import OPEN_STORES, _close_stores  # noqa: F401

from omniquant.config import Settings, StrategyName
from omniquant.core.types import Category, Side
from omniquant.execution.state_machine import Cycle, CycleState, Leg
from omniquant.execution.store import Store
from omniquant.ml.collector import MicroCollector, load_micro_frames
from omniquant.ml.features import (
    FILL_FEATURES,
    FUNDING_FEATURES,
    HOUR_MS,
    FundingSeries,
    MicroFrame,
    MicroHistory,
    build_fill_datasets,
    build_funding_dataset,
    fill_labels,
    funding_feature_row,
    funding_label,
    orient,
)
from omniquant.ml.history import HistoryStore
from omniquant.ml.meta_allocator import (
    MetaAllocator,
    Regime,
    RegimeDetector,
    RegimeInputs,
    classify,
    cycle_outcome_bps,
    regime_inputs,
)
from omniquant.ml.models import (
    BinaryModel,
    brier,
    decision_sharpe,
    promotion_gate,
    purged_folds,
    roc_auc,
    walk_forward,
)
from omniquant.ml.registry import FUNDING_MODEL, ModelRegistry
from omniquant.ml.signals import HEURISTIC, FillSignals, FundingHistory, FundingSignals
from omniquant.ml.trainer import Trainer

T0 = 1_700_000_000_000


def synth_series(symbol: str, n_hours: int, seed: int, interval_h: int = 8) -> FundingSeries:
    """Funding driven by the premium index (which the heuristic ignores) plus its own persistence."""
    rng = np.random.default_rng(seed)
    prem = np.empty(n_hours)
    p = 1e-4
    for h in range(n_hours):
        p = 1e-4 + 0.97 * (p - 1e-4) + rng.normal(0, 0.9e-4)
        prem[h] = p
    hours_close = T0 + (np.arange(n_hours) + 1) * HOUR_MS
    f_ts, f_r = [], []
    r = 1e-4
    for h in range(interval_h, n_hours, interval_h):
        r = 0.25 * r + 0.75 * prem[h - interval_h:h].mean() + rng.normal(0, 0.4e-4)
        f_ts.append(int(hours_close[h - 1]))
        f_r.append(r)
    price = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, n_hours)))
    high, low = price * (1 + np.abs(rng.normal(0, 0.003, n_hours))), price * (1 - np.abs(rng.normal(0, 0.003, n_hours)))
    oi = 1e6 * np.exp(np.cumsum(rng.normal(0, 0.01, n_hours)))
    return FundingSeries(symbol, float(interval_h), np.asarray(f_ts), np.asarray(f_r), hours_close, prem,
                         hours_close, oi, hours_close, high, low)


# ------------------------------------------------------------------------------------------------ features

def test_funding_features_have_no_lookahead():
    s = synth_series("AAAUSDT", 600, 1)
    t = int(s.fund_ts[30])
    before = funding_feature_row(s, t, 2.0)
    cut = FundingSeries("AAAUSDT", s.interval_h,
                        s.fund_ts[s.fund_ts <= t], s.fund_rate[s.fund_ts <= t],
                        s.prem_ts[s.prem_ts <= t], s.prem_close[s.prem_ts <= t],
                        s.oi_ts[s.oi_ts <= t], s.oi_val[s.oi_ts <= t],
                        s.k_ts[s.k_ts <= t], s.k_high[s.k_ts <= t], s.k_low[s.k_ts <= t])
    after = funding_feature_row(cut, t, 2.0)
    assert set(before) == set(FUNDING_FEATURES)
    for k in FUNDING_FEATURES:
        a, b = before[k], after[k]
        assert (math.isnan(a) and math.isnan(b)) or a == pytest.approx(b), k
    assert before["r_lag1"] == pytest.approx(s.fund_rate[30] * 1e4)


def test_funding_label_and_merge():
    s = FundingSeries("X", 8.0, np.array([1, 2, 3, 4, 5]), np.array([1e-4, 3e-4, 2e-4, 4e-4, -1e-4]))
    assert funding_label(s, 0, 3, 1.5) == (1, pytest.approx((3 + 2 + 4) / 3 - 1.5))
    assert funding_label(s, 1, 3, 1.5)[0] == 0          # -1 bp in the window
    assert funding_label(s, 3, 3, 1.5) is None
    m = s.merge(FundingSeries("X", 8.0, np.array([5, 6]), np.array([9e-4, 7e-4])))
    assert list(m.fund_ts) == [1, 2, 3, 4, 5, 6] and m.fund_rate[4] == pytest.approx(9e-4)


def test_funding_dataset_purged_folds_never_leak():
    ds = build_funding_dataset([synth_series(f"S{i}USDT", 900, i) for i in range(4)], k=3)
    assert ds.X.shape[1] == len(FUNDING_FEATURES) and len(ds) == ds.baseline.size == ds.edge.size
    assert np.all(np.diff(ds.t) >= 0)
    folds = purged_folds(ds, 4)
    assert len(folds) == 4
    for tr, te in folds:
        assert ds.label_end[tr].max() < ds.t[te].min()


def test_micro_history_and_orientation():
    h = MicroHistory(vpin_lookback_ms=1000)
    raw = {k: 0.0 for k in FILL_FEATURES}
    a = h.derive("X", 0, {**raw, "vpin": 0.2, "ofi_z_5": 1.0})
    assert math.isnan(a["ofi_z_5_lag1"]) and math.isnan(a["vpin_d1s"])
    b = h.derive("X", 600, {**raw, "vpin": 0.3, "ofi_z_5": 2.0})
    c = h.derive("X", 1200, {**raw, "vpin": 0.5, "ofi_z_5": -1.0})
    assert b["ofi_z_5_lag1"] == 1.0 and c["ofi_z_5_lag2"] == 1.0 and c["ofi_z_5_d"] == -3.0
    assert c["vpin_d1s"] == pytest.approx(0.3)            # vs the snapshot ≥ 1 s old (t=0)
    bid, ask = orient(c, 1), orient(c, -1)
    i_ofi, i_vpin = FILL_FEATURES.index("ofi_z_5"), FILL_FEATURES.index("vpin")
    assert bid[i_ofi] == -ask[i_ofi] and bid[i_vpin] == ask[i_vpin]


def test_fill_labels():
    f = MicroFrame(ts=np.array([0, 250, 500, 750, 1000]), bid=np.array([100., 100., 99., 99., 99.]),
                   ask=np.array([101., 101., 100., 100., 100.]), raw={},
                   trade_ts=np.array([100, 300]), trade_px=np.array([100., 101.]),
                   trade_buy=np.array([False, True]))
    bf, ba, af, aa, known = fill_labels(f, 500)
    # t=0 bid@100: taker sell @100 at 100 ms → fill; mid at 500 = 99.5 < 100 → adverse
    assert bf[0] and ba[0]
    # t=0 ask@101: taker buy @101 at 300 ms → fill; mid 99.5 not > 101 → benign
    assert af[0] and not aa[0]
    # t=250 bid@100: ask drops to 100 at 500 ms → touched
    assert bf[1]
    assert list(known) == [True, True, True, False, False]


# ------------------------------------------------------------------------------------------------ models

def test_metrics():
    y = np.array([0, 0, 1, 1])
    assert roc_auc(y, np.array([0.1, 0.2, 0.8, 0.9])) == 1.0
    assert roc_auc(y, np.array([0.9, 0.8, 0.2, 0.1])) == 0.0
    assert roc_auc(y, np.array([0.5, 0.5, 0.5, 0.5])) == 0.5
    assert math.isnan(roc_auc(np.array([1, 1]), np.array([0.2, 0.3])))
    assert brier(y, np.array([0, 0, 1, 1])) == 0.0
    sh, n = decision_sharpe(np.array([0.9, 0.9, 0.1]), np.array([2.0, 4.0, -50.0]), 0.5)
    assert n == 2 and sh == pytest.approx(3.0 / math.sqrt(2) * math.sqrt(2))


def test_walk_forward_learns_premium_signal_and_beats_heuristic(tmp_path):
    ds = build_funding_dataset([synth_series(f"S{i}USDT", 1200, i) for i in range(8)], k=3)
    rep = walk_forward(ds, 4)
    assert len(rep.folds) == 4
    assert rep.auc > 0.75 and rep.brier < rep.baseline_brier
    assert promotion_gate(rep, 0.55).promote
    assert not promotion_gate(rep, 0.55, incumbent={"auc": rep.auc + 0.05}).promote
    m = BinaryModel.fit(ds.X, ds.y, ds.features, rounds=50)
    m.save(tmp_path / "m.txt")
    m2 = BinaryModel.load(tmp_path / "m.txt", FUNDING_FEATURES)
    assert np.allclose(m.predict(ds.X[:50]), m2.predict(ds.X[:50]))
    with pytest.raises(ValueError):
        BinaryModel.load(tmp_path / "m.txt", FILL_FEATURES)


def test_gate_rejects_noise():
    rng = np.random.default_rng(3)
    ds = build_funding_dataset([synth_series(f"S{i}USDT", 900, i) for i in range(4)], k=3)
    ds.y = rng.integers(0, 2, len(ds)).astype(np.int8)            # labels unrelated to features
    rep = walk_forward(ds, 3)
    assert not promotion_gate(rep, 0.55).promote


# ------------------------------------------------------------------------------------------------ persistence

def test_collector_roundtrip_and_prune(tmp_path):
    c = MicroCollector(tmp_path, sample_ms=250)
    day = 86_400_000
    t = T0 - T0 % day + day - 600          # 600 ms before a UTC midnight: chunks must split
    for i in range(8):
        c.on_snapshot("XUSDT", t + i * 250, 100.0, 100.1, {"vpin": 0.1 * i, "ofi_z_5": 1.0})
        c.on_snapshot("XUSDT", t + i * 250 + 10, 100.0, 100.1, {})        # within sample_ms → ignored
    c.on_trade("XUSDT", t + 100, 100.0, 1.0, False)
    c.on_snapshot("XUSDT", t + 3000, 100.1, 100.0, {})                     # crossed → ignored
    assert c.pending() == 9
    import asyncio
    asyncio.run(c.flush())
    days = sorted(p.name for p in (tmp_path / "micro" / "XUSDT").iterdir())
    assert len(days) == 2
    frames = load_micro_frames(tmp_path)
    f = frames["XUSDT"]
    assert f.ts.size == 8 and np.all(np.diff(f.ts) > 0) and f.raw["vpin"][3] == pytest.approx(0.3)
    assert f.trade_ts.size == 1 and not f.trade_buy[0]
    assert c.prune(now_ms=t + 30 * day) == 3 and load_micro_frames(tmp_path) == {}


def test_fill_datasets_from_frames():
    rng = np.random.default_rng(0)
    n = 400
    ts = np.arange(n) * 250
    mid = 100 + np.cumsum(rng.normal(0, 0.05, n))
    f = MicroFrame(ts=ts, bid=mid - 0.05, ask=mid + 0.05,
                   raw={k: rng.normal(0, 1, n) for k in ("ofi_z_5", "vpin", "spread_ticks")},
                   trade_ts=np.sort(rng.integers(0, n * 250, 300)), trade_px=mid[rng.integers(0, n, 300)],
                   trade_buy=rng.random(300) > 0.5)
    fill, adverse = build_fill_datasets({"X": f}, 500)
    assert len(fill) == 2 * (n - 2) and fill.X.shape[1] == len(FILL_FEATURES)
    assert len(adverse) == int(fill.y.sum()) and fill.baseline is not None


class FakeHistorySource:
    def __init__(self, s: FundingSeries) -> None:
        self.s = s
        self.calls = 0

    async def funding_history(self, symbol, start_ms=None, end_ms=None, limit=200):
        self.calls += 1
        m = self.s.fund_ts <= (end_ms if end_ms is not None else 1 << 62)
        idx = np.nonzero(m)[0][-limit:][::-1]
        return [{"symbol": symbol, "fundingRate": str(self.s.fund_rate[i]),
                 "fundingRateTimestamp": str(self.s.fund_ts[i])} for i in idx]

    async def open_interest(self, symbol, interval="5min", limit=200, end_ms=None):
        m = self.s.oi_ts <= (end_ms if end_ms is not None else 1 << 62)
        idx = np.nonzero(m)[0][-limit:][::-1]
        return [{"openInterest": str(self.s.oi_val[i]), "timestamp": str(self.s.oi_ts[i])} for i in idx]

    async def premium_klines(self, symbol, interval, limit=1000, end_ms=None):
        starts = self.s.prem_ts - HOUR_MS
        idx = np.nonzero(starts <= (end_ms if end_ms is not None else 1 << 62))[0][-limit:][::-1]
        return [[str(starts[i]), "0", "0", "0", str(self.s.prem_close[i])] for i in idx]

    async def klines(self, category, symbol, interval, limit=1000, end_ms=None):
        starts = self.s.k_ts - HOUR_MS
        idx = np.nonzero(starts <= (end_ms if end_ms is not None else 1 << 62))[0][-limit:][::-1]
        return [[str(starts[i]), "0", str(self.s.k_high[i]), str(self.s.k_low[i]), "0", "0", "0"] for i in idx]


async def test_history_store_backfill_persist_incremental(tmp_path, monkeypatch):
    full = synth_series("AAAUSDT", 3000, 5)
    now = int(full.k_ts[-1]) + 1
    monkeypatch.setattr("omniquant.ml.history._now_ms", lambda: now)
    src = FakeHistorySource(full)
    fh = FundingHistory()
    hs = HistoryStore(tmp_path, fh)
    await hs.refresh(src, {"AAAUSDT": 8.0}, days=365, max_pages=50)
    s = hs.series["AAAUSDT"]
    assert np.array_equal(s.fund_ts, full.fund_ts) and np.allclose(s.prem_close, full.prem_close)
    assert np.array_equal(s.k_ts, full.k_ts) and np.array_equal(s.oi_ts, full.oi_ts)
    assert fh.rates("AAAUSDT")[-1] == pytest.approx(full.fund_rate[-1])
    calls = src.calls
    await hs.refresh(src, {"AAAUSDT": 8.0}, days=365)           # nothing new → one page, no duplicates
    assert src.calls == calls + 1 and hs.series["AAAUSDT"].fund_ts.size == full.fund_ts.size
    hs2 = HistoryStore(tmp_path)
    assert hs2.load() == 1 and np.array_equal(hs2.series["AAAUSDT"].fund_ts, full.fund_ts)


# ------------------------------------------------------------------------------------------------ registry & trainer

async def _store(tmp_path: Path) -> Store:
    st = await Store(tmp_path / "ml.sqlite").open()
    OPEN_STORES.append(st)
    return st


def _settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "market", model_dir=tmp_path / "models", walk_forward_folds=4,
                    funding_min_cycles_k=3)


async def test_trainer_promotes_installs_and_registry_reloads(tmp_path):
    st = await _store(tmp_path)
    s = _settings(tmp_path)
    hs = HistoryStore(tmp_path / "market")
    for i in range(8):
        ser = synth_series(f"S{i}USDT", 1200, i)
        hs.series[ser.symbol] = ser
    now = int(max(x.k_ts[-1] for x in hs.series.values())) + 1
    alerts = []

    async def alert(sev, msg, data):
        alerts.append((sev, msg))

    fs = FundingSignals(FundingHistory(), 3)
    reg = ModelRegistry(st, s.model_dir, hs, fs, FillSignals(), 3, alert, clock_ms=lambda: now)
    tr = Trainer(s, st, reg, clock_ms=lambda: now)
    assert await tr.due()
    res = {r.model: r for r in await tr.run_once()}
    assert res[FUNDING_MODEL].status == "promoted", res[FUNDING_MODEL].reason
    assert res["fill_probability"].status == "skipped"
    assert not await tr.due()
    p, ver = fs.persistence("S0USDT", 5e-4, 2e-4)
    assert ver == res[FUNDING_MODEL].version and 0 <= p <= 1
    assert fs.persistence("S0USDT", 5e-4, 20e-4)[1] == HEURISTIC          # outside trained threshold grid
    assert fs.persistence("NOPEUSDT", 5e-4, 2e-4)[1] == HEURISTIC
    # a fresh registry restores the active model from the DB + disk
    fs2 = FundingSignals(FundingHistory(), 3)
    reg2 = ModelRegistry(st, s.model_dir, hs, fs2, FillSignals(), 3, alert, clock_ms=lambda: now)
    assert await reg2.load_active() == [f"{FUNDING_MODEL}@{ver}"]
    assert fs2.persistence("S0USDT", 5e-4, 2e-4)[1] == ver
    # corrupt file → deactivated with an alert, heuristic in place
    Path((await st.active_model(FUNDING_MODEL))["path"]).write_text("garbage")
    fs3 = FundingSignals(FundingHistory(), 3)
    reg3 = ModelRegistry(st, s.model_dir, hs, fs3, FillSignals(), 3, alert, clock_ms=lambda: now)
    assert await reg3.load_active() == []
    assert await st.active_model(FUNDING_MODEL) is None and fs3.model is None and alerts


async def test_registry_live_rollback(tmp_path):
    st = await _store(tmp_path)
    s = _settings(tmp_path)
    ser = synth_series("AUSDT", 600, 2)
    hs = HistoryStore(tmp_path)
    hs.series["AUSDT"] = FundingSeries("AUSDT", 8.0, ser.fund_ts[:40], ser.fund_rate[:40])
    ds = build_funding_dataset([synth_series(f"S{i}USDT", 900, i) for i in range(3)], k=3)
    model = BinaryModel.fit(ds.X, ds.y, ds.features, rounds=20)
    path = tmp_path / "m.txt"
    model.save(path)
    await st.register_model(FUNDING_MODEL, "v1", {"auc": 0.8}, str(path), True)
    alerts = []

    async def alert(sev, msg, data):
        alerts.append(msg)

    fs = FundingSignals(FundingHistory(), 3)
    reg = ModelRegistry(st, s.model_dir, hs, fs, FillSignals(), 3, alert, clock_ms=lambda: T0 + 10**10)
    await reg.load_active()
    reg.monitor.min_n = 5
    # model confidently wrong vs a perfect heuristic on resolved outcomes
    for _ in range(10):
        reg.monitor.add(0.95, 0.0, 0)
    await reg.check_live()
    assert fs.model is None and await st.active_model(FUNDING_MODEL) is None
    assert any("rolled back" in a for a in alerts)
    ev = await st.recent_risk_events()
    assert ev[0]["kind"] == "model_rollback"


async def test_registry_resolves_pending_predictions(tmp_path):
    st = await _store(tmp_path)
    hs = HistoryStore(tmp_path)
    hs.series["AUSDT"] = FundingSeries("AUSDT", 8.0, np.array([1, 2, 3]), np.array([3e-4, 3e-4, 3e-4]))
    reg = ModelRegistry(st, tmp_path, hs, FundingSignals(FundingHistory(), 2), FillSignals(), 2,
                        lambda *a: None)
    reg._record_funding("AUSDT", 2e-4, 0.9, 0.5)
    await reg.check_live()
    assert reg.monitor.n == 0 and len(reg._pending) == 1
    hs.series["AUSDT"] = hs.series["AUSDT"].merge(FundingSeries("AUSDT", 8.0, np.array([4, 5]),
                                                                np.array([3e-4, 1e-4])))
    await reg.check_live()
    assert reg.monitor.n == 1 and reg._pending == {}
    assert list(reg.monitor._rows)[0] == (0.9, 0.5, 0)            # 1 bp < 2 bp break-even


# ------------------------------------------------------------------------------------------------ allocator

ALL = (StrategyName.FUNDING, StrategyName.PAIRS, StrategyName.MM, StrategyName.TRIANGULAR)


def test_regime_classification_and_hysteresis():
    calm = RegimeInputs(0.004, 0.004, 0.0, 0.0, 0.0, 10.0)
    assert classify(calm) is Regime.LOW_VOL_RANGE
    assert classify(RegimeInputs(0.004, 0.004, 0.0, 0.0, 0.0, 45.0)) is Regime.FUNDING_SPIKE
    assert classify(RegimeInputs(0.008, 0.004, 0.0, 0.0, 0.0, 10.0)) is Regime.HIGH_VOL_TREND
    cascade = RegimeInputs(0.008, 0.004, -0.05, -0.02, -0.05, 60.0)
    assert classify(cascade) is Regime.LIQUIDATION_CASCADE
    d = RegimeDetector()
    assert d.update(RegimeInputs(0.004, 0.004, 0.0, 0.0, 0.0, 45.0)) is Regime.LOW_VOL_RANGE
    assert d.update(RegimeInputs(0.004, 0.004, 0.0, 0.0, 0.0, 45.0)) is Regime.FUNDING_SPIKE
    assert d.update(cascade) is Regime.LIQUIDATION_CASCADE               # immediate
    assert d.update(calm) is Regime.LIQUIDATION_CASCADE
    assert d.update(calm) is Regime.LOW_VOL_RANGE


def test_regime_inputs_from_rows():
    k1 = [[str(T0 + i * HOUR_MS), "100", "101", "99", str(100 + i * 0.1)] for i in range(800)][::-1]
    k5 = [[str(T0 + i * 300_000), "0", "0", "0", str(100.0 if i < 13 else 98.0)] for i in range(14)][::-1]
    oi = {"BTCUSDT": [{"openInterest": str(1000 - i * 5)} for i in range(13)][::-1][::-1]}
    x = regime_inputs(k1, k5, oi, [(0.001, 8.0), (0.0001, 8.0), (-0.0002, 1.0)])
    assert x.vol_24h == pytest.approx(math.log(101 / 99) / math.sqrt(4 * math.log(2)))
    assert x.ret_1h == pytest.approx(math.log(98 / 100))
    assert x.oi_chg_1h == pytest.approx(math.log(1000 / 940))
    assert x.funding_p90_apr > 100


def test_allocator_priors_learning_and_regime_policy():
    a = MetaAllocator(ALL, seed=1)
    w0 = a.allocate(Regime.LOW_VOL_RANGE).weights
    assert sum(w0.values()) == pytest.approx(1.0)
    assert w0[StrategyName.FUNDING] > w0[StrategyName.PAIRS] > w0[StrategyName.TRIANGULAR]
    now = T0
    outcomes = [("pairs", "low_vol_range", 25.0 + (i % 5), now - i * 60_000) for i in range(200)]
    outcomes += [("funding", "low_vol_range", -5.0 + (i % 3), now - i * 60_000) for i in range(200)]
    outcomes += [("mm", "low_vol_range", -40.0, now) for _ in range(50)]
    a.fit(outcomes, now)
    w1 = a.allocate(Regime.LOW_VOL_RANGE)
    assert w1.weights[StrategyName.PAIRS] > 0.6
    assert w1.weights[StrategyName.MM] == pytest.approx(min(w1.weights.values()))     # exploration floor only
    other = a.allocate(Regime.FUNDING_SPIKE).weights                                  # no evidence there → priors
    assert other[StrategyName.FUNDING] > 0.5
    c = a.allocate(Regime.LIQUIDATION_CASCADE)
    assert c.scale == 0.25 and c.weights[StrategyName.MM] == 0 and c.weights[StrategyName.PAIRS] == 0
    assert c.weights[StrategyName.FUNDING] == pytest.approx(1.0)
    b = c.budgets(Decimal(10_000))
    assert b[StrategyName.FUNDING] == Decimal("2500.00") and b[StrategyName.MM] == 0
    # old outcomes fade: the same evidence a year ago carries almost no weight
    a.fit([(s, r, p, t - 365 * 86_400_000) for s, r, p, t in outcomes], now)
    assert a.allocate(Regime.LOW_VOL_RANGE).weights[StrategyName.FUNDING] > 0.5


def test_cycle_outcome_bps():
    c = Cycle("c1", "funding", CycleState.CLOSED,
              [Leg(0, Category.SPOT, "XUSDT", Side.BUY, Decimal(10), filled_qty=Decimal(10), avg_price=Decimal(100)),
               Leg(1, Category.LINEAR, "XUSDT", Side.SELL, Decimal(10))], "t", realized_pnl=Decimal("1.5"))
    assert cycle_outcome_bps(c, Decimal("0.5")) == pytest.approx(20.0)
    c.legs[0].filled_qty = Decimal(0)
    assert cycle_outcome_bps(c) is None


def test_probation_capital_by_proof():
    probation = frozenset({StrategyName.PAIRS, StrategyName.MM, StrategyName.TRIANGULAR})
    a = MetaAllocator(ALL, seed=2, probation=probation, probation_weight=0.02, promote_min_cycles=30)
    w = a.allocate(Regime.LOW_VOL_RANGE)
    assert w.capped == probation
    for s in probation:
        assert w.weights[s] <= 0.02 + 1e-12
    assert w.weights[StrategyName.FUNDING] == pytest.approx(1 - 0.06)   # freed capital goes to proven carry
    now = T0
    good = [("pairs", "low_vol_range", 12.0 + (i % 7), now - i * 60_000) for i in range(40)]
    a.fit(good, now)
    assert StrategyName.PAIRS in a.promoted
    w = a.allocate(Regime.LOW_VOL_RANGE)
    assert StrategyName.PAIRS not in w.capped and w.weights[StrategyName.PAIRS] > 0.1
    # it starts losing: confidence collapses and the strategy goes back to the token weight
    bad = good + [("pairs", "low_vol_range", -60.0, now) for _ in range(60)]
    a.fit(bad, now)
    assert StrategyName.PAIRS not in a.promoted
    assert a.allocate(Regime.LOW_VOL_RANGE).weights[StrategyName.PAIRS] <= 0.02 + 1e-12
    # too few outcomes are not proof, however good they look
    b = MetaAllocator(ALL, probation=probation, promote_min_cycles=30)
    b.fit([("mm", "low_vol_range", 30.0, now) for _ in range(10)], now)
    assert StrategyName.MM not in b.promoted
    # even the core strategy is cut to the token weight when it clearly loses
    c = MetaAllocator(ALL, probation=probation)
    c.fit([("funding", "low_vol_range", -20.0 + (i % 3), now) for i in range(30)], now)
    assert StrategyName.FUNDING in c.capped(Regime.LOW_VOL_RANGE)
    assert StrategyName.FUNDING not in c.capped(Regime.FUNDING_SPIKE)      # judged per regime


async def test_trainer_without_data_retries_within_the_hour(tmp_path):
    st = await _store(tmp_path)
    s = _settings(tmp_path)
    now = [T0]

    async def alert(*a):
        return None

    reg = ModelRegistry(st, s.model_dir, HistoryStore(tmp_path / "market"), FundingSignals(FundingHistory(), 3),
                        FillSignals(), 3, alert, clock_ms=lambda: now[0])
    tr = Trainer(s, st, reg, clock_ms=lambda: now[0])
    res = await tr.run_once()
    assert all(r.status == "skipped" for r in res)
    now[0] += 30 * 60_000
    assert not await tr.due()
    now[0] += 31 * 60_000
    assert await tr.due()                       # an hour later, not a day later


async def test_trainer_killed_mid_run_does_not_retrain_on_restart(tmp_path):
    """A process killed during training (no exception, e.g. OOM) must not retrain on every restart."""
    st = await _store(tmp_path)
    s = _settings(tmp_path)
    now = [T0]

    async def alert(*a):
        return None

    reg = ModelRegistry(st, s.model_dir, HistoryStore(tmp_path / "market"), FundingSignals(FundingHistory(), 3),
                        FillSignals(), 3, alert, clock_ms=lambda: now[0])
    tr = Trainer(s, st, reg, clock_ms=lambda: now[0])
    started = asyncio.Event()

    async def killed_run_once():
        started.set()
        await asyncio.Event().wait()            # the process dies here; run_once never finishes

    tr.run_once = killed_run_once
    assert await tr.due()
    loop = asyncio.create_task(tr.run(poll_s=3600))
    await asyncio.wait_for(started.wait(), 5)
    loop.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await loop

    restarted = Trainer(s, st, reg, clock_ms=lambda: now[0])
    now[0] += 60_000
    assert not await restarted.due()            # the restart waits instead of crashing again
    now[0] += int(s.retrain_interval_h * 3_600_000)
    assert await restarted.due()
