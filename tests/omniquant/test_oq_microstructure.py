from __future__ import annotations

import warnings

import numpy as np
import pytest

from omniquant.core.market_data.kalman import KalmanHedge
from omniquant.core.market_data.ofi import OFITracker
from omniquant.core.market_data.stationarity import adf, hurst, mackinnon_p
from omniquant.core.market_data.vpin import VPIN


def a(*v):
    return np.array(v, dtype=np.float64)


def test_ofi_single_level_matches_cks_formula():
    e = OFITracker.level_contributions(a(100), a(5), a(101), a(4), a(100), a(7), a(101), a(4))
    assert e[0] == pytest.approx(2.0)      # bid size grew at same price: +7 − 5
    e = OFITracker.level_contributions(a(100), a(5), a(101), a(4), a(100.5), a(1), a(101), a(4))
    assert e[0] == pytest.approx(1.0)      # bid price improved: +q_n^b only
    e = OFITracker.level_contributions(a(100), a(5), a(101), a(4), a(100), a(5), a(100.5), a(2))
    assert e[0] == pytest.approx(-2.0)     # ask improved: −q_n^a
    e = OFITracker.level_contributions(a(100), a(5), a(101), a(4), a(99.5), a(3), a(101), a(4))
    assert e[0] == pytest.approx(-5.0)     # bid dropped: −q_{n−1}^b


def test_ofi_window_and_depths():
    t = OFITracker(window_ms=1000)
    bp, bs = np.linspace(100, 99.1, 10), np.full(10, 5.0)
    ap, as_ = np.linspace(100.1, 101, 10), np.full(10, 5.0)
    t.update(0, bp, bs, ap, as_)
    t.update(100, bp, bs + 1.0, ap, as_)          # +1 on every bid level
    assert t.ofi(1) < t.ofi(3) < t.ofi(10)
    assert t.ofi(10) == pytest.approx(10 / (5.5 * 0.5 + 5 * 0.5), rel=0.2)
    t.update(5000, bp, bs + 1.0, ap, as_)         # first event left the window
    assert t.ofi(10) == pytest.approx(0.0)


def test_vpin_buckets_and_split_trades():
    v = VPIN(bucket_volume=100, window=3)
    assert v.add_trade(150, True) == 1            # one full bucket, 50 carried
    assert v.add_trade(50, False) == 1            # bucket 2: 50 buy + 50 sell
    assert v.add_trade(100, False) == 1
    assert v.ready
    assert v.value == pytest.approx((100 + 0 + 100) / 300)
    v.add_trade(100, True)                        # rolls the window
    assert v.value == pytest.approx((0 + 100 + 100) / 300)


def test_vpin_balanced_flow_is_low_toxic_flow_is_high():
    rng = np.random.default_rng(1)
    calm, toxic = VPIN(1000, 50), VPIN(1000, 50)
    for _ in range(5000):
        calm.add_trade(float(rng.uniform(10, 50)), bool(rng.random() < 0.5))
        toxic.add_trade(float(rng.uniform(10, 50)), bool(rng.random() < 0.95))
    assert calm.value < 0.3 < 0.75 < toxic.value


def test_kalman_tracks_drifting_hedge_ratio_and_flags_dislocation():
    rng = np.random.default_rng(7)
    n = 4000
    x = np.cumsum(rng.normal(0, 0.01, n)) + 5
    beta = np.linspace(1.5, 1.2, n)                 # slowly drifting hedge ratio
    y = 0.2 + beta * x + rng.normal(0, 0.002, n)
    kf = KalmanHedge(warmup=100)
    states = [kf.update(float(yy), float(xx)) for yy, xx in zip(y, x)]
    assert states[-1].beta == pytest.approx(1.2, abs=0.05)
    assert np.mean([abs(s.zscore) for s in states[500:]]) < 1.5
    shocked = kf.update(float(0.2 + 1.2 * x[-1] + 0.05), float(x[-1]))   # 25σ dislocation
    assert shocked.innovation_z > 4 and shocked.zscore > 1.5


def test_adf_matches_statsmodels():
    sm = pytest.importorskip("statsmodels.tsa.stattools")
    rng = np.random.default_rng(3)
    ar = np.zeros(800)
    for i in range(1, 800):
        ar[i] = 0.95 * ar[i - 1] + rng.normal()
    rw = np.cumsum(rng.normal(size=800))
    for s in (ar, rw):
        ours = adf(s)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ref = sm.adfuller(s, autolag="AIC")
        assert ours.statistic == pytest.approx(ref[0], rel=1e-9)
        assert ours.pvalue == pytest.approx(ref[1], rel=1e-6)
        assert ours.lags == ref[2]
    assert adf(ar).pvalue < 0.05 < adf(rw).pvalue


def test_mackinnon_critical_values():
    assert mackinnon_p(-2.86) == pytest.approx(0.05, abs=0.002)
    assert mackinnon_p(-3.43) == pytest.approx(0.01, abs=0.001)
    assert mackinnon_p(5) == 1.0 and mackinnon_p(-30) == 0.0


def test_hurst_separates_mean_reverting_from_random_walk():
    rng = np.random.default_rng(5)
    rw = np.cumsum(rng.normal(size=4000))
    ou = np.zeros(4000)
    for i in range(1, 4000):
        ou[i] = 0.7 * ou[i - 1] + rng.normal()
    assert hurst(rw) == pytest.approx(0.5, abs=0.08)
    assert hurst(ou) < 0.3
