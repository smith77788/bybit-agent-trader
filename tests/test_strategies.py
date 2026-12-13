"""Офлайн-тесты библиотеки стратегий: синтетические свечи, без сети."""
import math
import random

import pytest

from tradebot import agents, backtest, strategies
from tradebot.engine import Engine
from tradebot.indicators import Candle
from tradebot.strategies import AutoSelector, RegimeDetector, get, validate
from tradebot.strategies.base import MIN_BARS

from test_bot import FakeEx, settings, synth  # noqa: F401  (фикстура settings)

STEP = 3_600_000


def ts_fix(c):
    for i, x in enumerate(c):
        x.ts = i * STEP
    return c


def flat(n=600, seed=5, vol=0.004):
    """Боковик: возврат к 100 (Орнштейн-Уленбек)."""
    rnd = random.Random(seed)
    px, out = 100.0, []
    for i in range(n):
        o = px
        px = px + 0.15 * (100 - px) + rnd.gauss(0, vol * 100)
        out.append(Candle(i * STEP, o, max(o, px) * 1.001, min(o, px) * 0.999, px, 1000))
    return out


def with_last(c, close, volume=1000.0, high=None, low=None):
    o = c[-1].close
    c = c + [Candle(c[-1].ts + STEP, o, high or max(o, close) * 1.001, low or min(o, close) * 0.999, close, volume)]
    return c


# ------------------------------------------------------------- реестр и параметры
def test_registry_has_three_kinds():
    kinds = {s["kind"] for s in strategies.catalog()}
    assert {"trend", "mean_reversion", "breakout"} <= kinds
    assert {"trend_following", "mean_reversion", "breakout"} <= set(strategies.REGISTRY)


def test_params_validated_and_overridable():
    s = get("trend_following", stop_atr=3)
    assert s.p["stop_atr"] == 3 and s.with_params(t2_r=4).p["t2_r"] == 4
    with pytest.raises(ValueError):
        get("trend_following", stop_atr=100)
    with pytest.raises(ValueError):
        get("breakout", nope=1)
    with pytest.raises(KeyError):
        get("no_such")


def test_short_history_no_signal():
    for name in strategies.REGISTRY:
        d = get(name).evaluate("X", synth(n=MIN_BARS - 1))
        assert d.signal is None and "мало истории" in d.note


# ------------------------------------------------------------- стратегии дают корректные сигналы
def test_trend_following_long_in_uptrend():
    c = synth(drift=0.003, vol=0.004)
    c = ts_fix(c + synth(n=25, drift=0.0, vol=0.002, seed=9, start=c[-1].close))  # пауза: цена подходит к EMA20
    d = get("trend_following").evaluate("X", c, "calm")
    assert d.signal and d.signal.side == "Buy" and validate(d.signal) is None
    assert d.signal.reward_risk == pytest.approx(3.0)
    assert get("trend_following").exit_reason("Buy", c) is None
    assert get("trend_following").exit_reason("Sell", c)


def test_mean_reversion_buys_lower_band():
    c = flat()
    c = with_last(c, c[-1].close * 0.95)   # резкий пролив к нижней границе
    d = get("mean_reversion", rsi_low=45).evaluate("X", c, "ranging")
    assert d.signal and d.signal.side == "Buy"
    s = d.signal
    assert s.stop < s.entry < s.t1 < s.t2 and validate(s) is None


def test_mean_reversion_sells_upper_band():
    c = flat()
    c = with_last(c, c[-1].close * 1.05)
    d = get("mean_reversion", rsi_high=55).evaluate("X", c)
    assert d.signal and d.signal.side == "Sell" and d.signal.stop > d.signal.entry > d.signal.t1 > d.signal.t2


def test_breakout_needs_volume():
    c = flat()
    top = max(x.high for x in c[-20:])
    weak = with_last(c, top * 1.02, volume=1000)
    strong = with_last(c, top * 1.02, volume=5000)
    assert get("breakout").evaluate("X", weak).signal is None
    d = get("breakout").evaluate("X", strong)
    assert d.signal and d.signal.side == "Buy" and validate(d.signal) is None
    assert d.signal.entry - d.signal.stop >= 1.5 * d.signal.atr - 1e-9
    low = min(x.low for x in c[-20:])
    d = get("breakout").evaluate("X", with_last(c, low * 0.98, volume=5000))
    assert d.signal and d.signal.side == "Sell"


def test_validate_rejects_bad_shapes():
    good = agents.Signal("X", "Buy", "t", 100, 98, 103, 106, 1)
    assert validate(good) is None
    assert validate(agents.Signal("X", "Buy", "t", 100, 101, 103, 106, 1))
    assert validate(agents.Signal("X", "Sell", "t", 100, 98, 97, 95, 1))
    assert validate(agents.Signal("X", "Buy", "t", 100, 98, 103, 106, 1, size_mult=2))


# ------------------------------------------------------------- режимы и авто-выбор
def test_regime_detector_kinds():
    det = RegimeDetector()
    assert det.detect(synth(drift=0.004, vol=0.004)).kind == "trend"
    assert det.detect(flat()).kind == "flat"
    calm = synth(n=600, vol=0.003, seed=3)
    wild = ts_fix(calm + synth(n=30, drift=0.0, vol=0.03, seed=7, start=calm[-1].close))
    assert det.detect(wild).kind in ("high_vol", "crash")
    crash = ts_fix(calm + synth(n=30, drift=-0.02, vol=0.03, seed=4, start=calm[-1].close))
    assert det.detect(crash).kind in ("crash", "high_vol")


def test_regime_series_matches_detect_and_no_lookahead():
    c = synth(n=400, drift=0.002, vol=0.005, seed=11)
    det = RegimeDetector()
    full = det.series(c)
    part = det.series(c[:300])
    assert full[:300] == part          # будущие свечи не меняют прошлые оценки
    assert det.detect(c, tail=400).kind == full[-1]


@pytest.mark.parametrize("kind,expect", [("trend", "trend_following"), ("calm", "trend_following"),
                                         ("flat", "mean_reversion"), ("ranging", "mean_reversion"),
                                         ("high_vol", "breakout")])
def test_selector_map(kind, expect):
    sel = AutoSelector()
    assert sel.candidates(strategies.selector._FROM_LEGACY.get(kind, kind))[0][0].name == expect


def test_selector_crash_never_trades():
    s = AutoSelector().select("X", synth(), "crash")
    assert s.signal is None and "не открываем" in s.decision.note
    assert strategies.strategist("X", synth(), "free_fall")[0] is None


def test_selector_high_vol_halves_size_and_sets_regime():
    c = flat()
    top = max(x.high for x in c[-20:])
    c = with_last(c, top * 1.02, volume=5000)
    s = AutoSelector().select("X", c, "high_vol")
    assert s.signal and s.signal.size_mult == 0.5 and s.signal.regime == "nervous"
    assert s.signal.strategy == "breakout" and s.tried == ["breakout"]


def test_selector_auto_detects_regime():
    c = synth(drift=0.003, vol=0.004)
    s = AutoSelector().select("X", c)
    assert s.regime and s.kind == s.regime.kind == "trend"
    sig, note, snap = strategies.strategist("X", c)
    assert snap.symbol == "X" and isinstance(note, str)
    if sig:
        assert sig.regime == "calm" and validate(sig) is None


def test_selector_custom_params():
    sel = AutoSelector(params={"breakout": {"channel": 50}})
    assert sel.strategies["breakout"].p["channel"] == 50


# ------------------------------------------------------------- через риск-менеджер, не в обход
def test_signals_go_through_risk_manager(settings):
    e = Engine(settings, FakeEx(synth()))
    inst = e.ex.instrument("X")
    c = flat()
    top = max(x.high for x in c[-20:])
    c = with_last(c, top * 1.02, volume=5000)
    sig = AutoSelector().select("BTCUSDT", c, "high_vol").signal
    plan, rej = e.risk.plan(sig, 1000, inst, [], 1.0, sig.entry, 5)
    assert not rej and plan.side == "Buy"
    # размер урезан вдвое режимом высокой волатильности
    assert plan.risk_usdt <= 1000 * settings.risk.risk_per_trade_pct / 100 * 0.5 * 1.01  # допуск на округление стопа
    # риск-менеджер всё равно может отказать (позиция по символу уже есть)
    from tradebot.exchange import Position
    plan, rej = e.risk.plan(sig, 1000, inst, [Position("BTCUSDT", "Buy", 1, 100, 90, 110)], 1.0, sig.entry, 5)
    assert plan is None and rej


def test_engine_analyze_with_library(settings, monkeypatch):
    """Подмена стратега в движке на библиотеку: анализ проходит обычный путь risk.plan()."""
    c = synth(drift=0.003, vol=0.004)
    e = Engine(settings, FakeEx(c))
    monkeypatch.setattr(e, "closed_candles", lambda symbol, limit=400: (c[-400:], 1.0))
    monkeypatch.setattr(agents, "strategist", strategies.strategist)
    a = e.analyze("BTCUSDT", with_committee=False)
    assert a.signal is None or a.plan or a.rejects


# ------------------------------------------------------------- бэктест
def test_backtest_frames_feed_simulate():
    c = synth(n=700, drift=0.0015, vol=0.006, seed=2)
    frames = strategies.backtest_frames(c, "X")
    assert len(frames) == len(c) - backtest.WARMUP
    full, a, b = backtest.simulate(frames)
    assert full.trades >= 0 and math.isfinite(full.ret_pct)
    with pytest.raises(ValueError):
        strategies.backtest_frames(c[:100], "X")
