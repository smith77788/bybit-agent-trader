"""Offline causality and reporting contracts of the Bybit strategy desk."""
import json
import math
import time
from dataclasses import replace

import pytest

from test_bot import synth
from tradebot import backtest, research
from tradebot.agents import Signal
from tradebot.desk import evaluation as ev
from tradebot.indicators import Candle


MODEL = research.Assumptions(.5, 20, 5.5, 3, 8760)
STEP = 3600000


def _call(side="Buy", hit="target"):
    long = side == "Buy"
    sig = Signal("BTCUSDT", side, "test", 100, 99 if long else 101, 101 if long else 99,
                 102 if long else 98, 1, regime="calm")
    bars = [Candle(i * STEP, 100, 100, 100, 100, 10) for i in range(ev.HORIZON)]
    if hit == "both":
        bars[0].high, bars[0].low = 102, 98
    if hit == "target":
        if long:
            bars[0].high = 101
        else:
            bars[0].low = 99
    return [backtest.Frame(b, sig if i == 0 else None) for i, b in enumerate(bars)]


@pytest.mark.parametrize("side", ["Buy", "Sell"])
def test_first_target_has_fixed_horizon_and_stop_priority(side):
    assert list(ev.outcomes(_call(side, "target"))) == [1]
    assert list(ev.outcomes(_call(side, "both"))) == [0]
    assert list(ev.outcomes(_call(side, "timeout"))) == [0]
    assert not list(ev.outcomes(_call(side, "target")[:-1]))  # censored, even if an early hit
    gap = _call(side)
    gap[0].bar.open = 101
    assert not list(ev.outcomes(gap))


def test_brier_uses_previous_calls_only():
    training = _call() * 2
    yes = ev.forecast(training, _call())
    no = ev.forecast(training, _call(hit="both"))
    assert yes["probability"] == no["probability"] == .75
    assert yes["squared_error"] == .25 ** 2
    assert no["squared_error"] == .75 ** 2
    # No second forecast while the first call remains unresolved.
    unresolved = _call(hit="timeout") + _call()
    unresolved[1] = replace(unresolved[1], signal=unresolved[0].signal)
    assert list(ev.outcomes(unresolved)) == [0, 1]


def test_walk_forward_temporal_integrity_and_aggregation():
    bars = synth(n=ev.MIN_HISTORY + 24, seed=7)
    def run():
        return research.run(bars, "BTCUSDT", "60", MODEL, 10)["walk"]

    before = run()
    windows = before["windows"]
    assert len(windows) == 3 and ev.EMBARGO >= max(ev.HORIZON, backtest.WINDOW)
    for i, w in enumerate(windows):
        assert w["start"] - w["train_end"] == (ev.EMBARGO + 1) * STEP
        if i:
            assert w["start"] == windows[i - 1]["end"] + STEP
    assert windows[-1]["end"] == bars[-1].ts
    assert before["calls"] == sum(w["forecast"]["calls"] for w in windows) > 0
    assert before["brier"] == pytest.approx(sum(w["forecast"]["squared_error"] for w in windows)
                                             / before["calls"])
    for key, total in before["totals"].items():
        assert total["trades"] == sum(w[key]["trades"] for w in windows)
        cumulative = math.prod(1 + w[key]["ret_pct"] / 100 for w in windows)
        assert total["ret_pct"] == pytest.approx((cumulative - 1) * 100)

    # Rewrite every candle in the last test block. Neither earlier blocks nor
    # the filter selection and probability for this block may move.
    for c in bars:
        if c.ts >= windows[-1]["start"]:
            c.high = max(c.high, c.open * 1.3)
            c.low = min(c.low, c.open * 0.7)
    after = run()["windows"]
    assert after[:2] == windows[:2]
    assert after[-1]["selected"] == windows[-1]["selected"]
    assert after[-1]["forecast"]["probability"] == windows[-1]["forecast"]["probability"]
    assert after[-1]["trend"] != windows[-1]["trend"]


def test_trend_uses_prior_bars_and_scales_both_risk_and_notional():
    bars = synth(n=320, drift=.002, seed=5)
    before = ev.crypto_trend(bars, "BTCUSDT", MODEL.bars_per_year)
    assert before[-1].signal
    bars[-1].close = bars[-1].low = bars[-1].open / 2
    after = ev.crypto_trend(bars, "BTCUSDT", MODEL.bars_per_year)
    assert before[-1].signal == after[-1].signal
    frame = _call()[0]
    for distance in (1, 4):
        sig = replace(frame.signal, stop=100 - distance, size_mult=.25)
        sized, = ev._size_at_open([replace(frame, signal=sig)], MODEL)
        qty = min(5 * sized.signal.size_mult / distance, 2)
        assert qty == pytest.approx(.25 * min(5 / distance, 2))


def test_no_spurious_improvements_or_bankruptcy_recovery():
    stats = dict(ret_pct=1e-13, max_dd_pct=1, trades=10, avg_r=1)
    assert ev._aggregate([stats])["profitable"] == 0
    assert not ev.greater(10, math.nextafter(10, 0))
    assert ev._aggregate([dict(stats, ret_pct=-150)] * 2)["ret_pct"] == -100


def test_short_flat_series_has_no_brier_and_no_pass():
    bars = [Candle(i * STEP, 100, 100, 100, 100, 10) for i in range(ev.MIN_HISTORY)]
    partial = research.run(bars[:-1], "BTCUSDT", "60", MODEL, 10)
    assert partial["walk"] == {"required": ev.MIN_HISTORY, "windows": []}
    report = research.run(bars, "BTCUSDT", "60", MODEL, 10)
    assert report["walk"]["brier"] is None and report["walk"]["calls"] == 0
    assert not report["walk"]["passes"]
    assert report["walk"]["totals"]["trend"]["trades"] == 0
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("bad_volume", [float("nan"), float("inf"), 0, -1])
def test_rejects_invalid_volume(bad_volume):
    bars = synth()
    bars[-1].volume = bad_volume
    with pytest.raises(ValueError, match="объём"):
        research.run(bars, "BTCUSDT", "60", MODEL, 10)


def test_refuses_mislabelled_or_unfinished_history():
    bars = synth()
    with pytest.raises(ValueError, match="интервал"):
        research.run(bars, "BTCUSDT", "15", MODEL, 10)
    with pytest.raises(ValueError, match="интервал"):
        research.run(bars, "BTCUSDT", "15", replace(MODEL, bars_per_year=35040), 10)
    with pytest.raises(ValueError, match="просадки"):
        research.run(bars, "BTCUSDT", "60", MODEL, float("nan"))
    bars.append(replace(bars[-1], ts=int(time.time() * 1000) // STEP * STEP))
    with pytest.raises(ValueError, match="закрыта"):
        research.run(bars, "BTCUSDT", "60", MODEL, 10)
