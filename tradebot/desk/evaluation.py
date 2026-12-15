"""Out-of-sample tests adapted from desk/score.py, laws.py and code/strategies/crypto_trend.py.

All timestamps refer to the start of a Bybit bar. Each Frame uses only earlier bars.
"""
from __future__ import annotations

import math
from dataclasses import asdict, replace

from .. import backtest
from ..agents import Signal
from ..indicators import atr, sma

HORIZON = 24
EMBARGO = backtest.WINDOW
FOLDS = 3
MIN_TRAIN = 400
MIN_TEST = 100
MIN_HISTORY = backtest.WARMUP + MIN_TRAIN + EMBARGO + FOLDS * MIN_TEST


def greater(a, b):
    """Floating-point noise at breakeven or the drawdown limit is not evidence."""
    return a > b and not math.isclose(a, b, abs_tol=1e-10, rel_tol=1e-12)


def crypto_trend(bars, symbol, annual):
    """Long-only MA50, target volatility 40%, span 30, sized down only. ATR exits for Bybit."""
    close = [b.close for b in bars]
    ma = sma(close, 50)
    volatility = atr(bars)
    mean = variance = 0.0
    alpha = 2 / 31
    frames = []
    for i in range(1, len(bars)):
        prior = bars[i - 1]
        if i >= 2:
            change = prior.close / close[i - 2] - 1
            delta = change - mean
            mean += alpha * delta
            variance = (1 - alpha) * (variance + alpha * delta**2)
        if i < backtest.WARMUP:
            continue
        price, width = prior.close, volatility[i - 1]
        sig = None
        if greater(price, ma[i - 1]) and 0 < 2 * width < price and variance > 0:
            mult = min(1.0, .40 / math.sqrt(annual * variance))
            sig = Signal(symbol, "Buy", "crypto_trend", price, price - 2 * width,
                         price + 3 * width, price + 6 * width, width, mult,
                         regime="trend", bar_ts=prior.ts)
        frames.append(backtest.Frame(bars[i], sig))
    return frames


def _size_at_open(frames, model):
    """Apply the volatility multiplier even when the notional cap binds.

    simulate sizes to min(risk * size_mult / stop_distance, cap / open).
    At the known opening price lower the risk budget so this equals
    size_mult * min(risk / stop_distance, cap / open). Never change direction,
    stop or targets based on the execution bar.
    """
    sized = []
    for frame in frames:
        sig = frame.signal
        if sig and model.risk_pct > 0:
            entry = frame.bar.open
            cap_risk = model.max_pos_pct * max(0, entry - sig.stop) / entry
            scale = min(1.0, cap_risk / model.risk_pct)
            sig = replace(sig, size_mult=sig.size_mult * scale)
        sized.append(backtest.Frame(frame.bar, sig))
    return sized


def outcomes(frames):
    """Non-overlapping calls. A gap through the proposed entry range invalidates a call."""
    i = 0
    while i + HORIZON <= len(frames):
        sig = frames[i].signal
        entry = frames[i].bar.open
        if not sig or not ((sig.side == "Buy" and 0 < sig.stop < entry < sig.t1)
                           or (sig.side == "Sell" and 0 < sig.t1 < entry < sig.stop)):
            i += 1
            continue
        long = sig.side == "Buy"
        for j in range(i, i + HORIZON):
            b = frames[j].bar
            stop = b.low <= sig.stop if long else b.high >= sig.stop
            target = b.high >= sig.t1 if long else b.low <= sig.t1
            if stop or target:
                yield int(target and not stop)
                break
        else:
            yield 0  # did not reach T1 within 24 bars
        i = j + 1


def forecast(train, test):
    # Laplace-smoothed frequency from training only. Independent of the LLM's confidence.
    earlier = list(outcomes(train))
    p = (sum(earlier) + 1) / (len(earlier) + 2)
    observed = list(outcomes(test))
    return dict(train=len(earlier), probability=p, calls=len(observed), hits=sum(observed),
                squared_error=math.fsum((p - y)**2 for y in observed))


def _aggregate(runs):
    n = sum(r["trades"] for r in runs)
    # A wiped out account cannot compound into a profit after another loss.
    factors = [max(0, 1 + r["ret_pct"] / 100) for r in runs]
    return dict(trades=n, profitable=sum(greater(r["ret_pct"], 0) for r in runs),
                ret_pct=100 * (math.prod(factors) - 1),
                max_window_dd=max(r["max_dd_pct"] for r in runs),
                avg_r=math.fsum(r["avg_r"] * r["trades"] for r in runs) / n if n else None)


def evaluate(bars, frames, symbol, model, max_dd):
    from ..research import BASE, select

    if len(bars) < MIN_HISTORY:
        return dict(required=MIN_HISTORY, windows=[])
    if len(frames) != len(bars) - backtest.WARMUP:
        raise ValueError("Длина ряда сигналов не совпадает с историей")
    trend = _size_at_open(crypto_trend(bars, symbol, model.bars_per_year), model)
    stress = replace(model, fee_bps=2 * model.fee_bps, slip_bps=2 * model.slip_bps)
    length = min(len(frames) // (2 * FOLDS), (len(frames) - EMBARGO - MIN_TRAIN) // FOLDS)
    windows = []
    for k in range(FOLDS, 0, -1):
        start = len(frames) - k * length
        end = start + length
        train = frames[:start - EMBARGO]
        test = frames[start:end]
        _, candidate = select(train, model, max_dd)
        regimes = candidate.regimes if candidate else ()
        windows.append(dict(start=test[0].bar.ts, end=test[-1].bar.ts, train_end=train[-1].bar.ts,
                            selected=regimes, forecast=forecast(train, test),
                            base=asdict(model.score(test, BASE)),
                            filtered=asdict(model.score(test, regimes)),
                            stress=asdict(stress.score(test, regimes)),
                            trend=asdict(model.score(trend[start:end], ("trend",))),
                            trend_stress=asdict(stress.score(trend[start:end], ("trend",)))))
    totals = {name: _aggregate([w[name] for w in windows])
              for name in ("base", "filtered", "stress", "trend", "trend_stress")}
    calls = sum(w["forecast"]["calls"] for w in windows)
    hits = sum(w["forecast"]["hits"] for w in windows)
    brier = math.fsum(w["forecast"]["squared_error"] for w in windows) / calls if calls else None
    passes = []
    for name, stressed in (("filtered", "stress"), ("trend", "trend_stress")):
        r = totals[name]
        if (r["trades"] >= 30 and greater(r["ret_pct"], max(0, totals["base"]["ret_pct"]))
                and r["profitable"] >= 2 and greater(totals[stressed]["ret_pct"], 0)
                and all(w[name]["trades"] >= 5 and greater(max_dd, w[stressed]["max_dd_pct"])
                        and greater(max_dd, w[name]["max_dd_pct"]) for w in windows)):
            passes.append(name)
    return dict(windows=windows, embargo=EMBARGO, horizon=HORIZON, totals=totals, calls=calls,
                hits=hits, brier=brier, passes=passes)
