"""EXAM: проверка того же самого кода агентов на истории, с комиссиями и проскальзыванием.
Сигнал считается по закрытой свече i, вход по открытию свечи i+1 (без заглядывания в будущее)."""
from __future__ import annotations

import math
from dataclasses import dataclass

from . import agents
from .indicators import Candle

WINDOW = 400


@dataclass
class BTResult:
    trades: int
    winrate: float
    avg_r: float
    ret_pct: float
    max_dd_pct: float
    sharpe: float
    bh_ret_pct: float
    bh_dd_pct: float
    days: float


def _dd(curve: list[float]) -> float:
    peak, dd = curve[0], 0.0
    for x in curve:
        peak = max(peak, x)
        dd = max(dd, (peak - x) / peak)
    return dd * 100


def regimes_series(candles: list[Candle], confirm: int = 3) -> list[str]:
    closes = [c.close for c in candles]
    out, raws, conf = [], [], None
    for i in range(len(candles)):
        reg = agents._raw_regime(closes[max(0, i + 1 - WINDOW):i + 1])[0]
        raws.append(reg)
        if conf is None or reg == "free_fall" or (len(raws) >= confirm and len(set(raws[-confirm:])) == 1):
            conf = reg
        out.append(conf)
    return out


def run(candles: list[Candle], symbol: str, risk_pct: float = 0.5, max_pos_pct: float = 20.0,
        fee_bps: float = 5.5, slip_bps: float = 3.0, bars_per_year: float = 8760) -> tuple[BTResult, BTResult, BTResult]:
    regs = regimes_series(candles)
    cost = (fee_bps + slip_bps) / 1e4
    eq = 1000.0
    curve, rs, pos = [eq], [], None
    for i in range(250, len(candles) - 1):
        bar = candles[i]
        if pos:  # сопровождение позиции на свече i
            long = pos["side"] == "Buy"
            exit_px = None
            if (bar.low <= pos["stop"]) if long else (bar.high >= pos["stop"]):
                exit_px = pos["stop"]
            elif (bar.high >= pos["t2"]) if long else (bar.low <= pos["t2"]):
                exit_px = pos["t2"]
            elif not pos["be"] and ((bar.high >= pos["t1"]) if long else (bar.low <= pos["t1"])):
                pos["stop"], pos["be"] = pos["entry"], True
            if exit_px is not None:
                pnl = (exit_px - pos["entry"]) * pos["qty"] * (1 if long else -1) - exit_px * pos["qty"] * cost
                eq += pnl
                rs.append((len(curve), pnl / pos["risk"]))
                pos = None
        if not pos:
            sig, _, _ = agents.strategist(symbol, candles[max(0, i + 1 - WINDOW):i + 1], regs[i])
            if sig and sig.reward_risk >= 1.5:
                entry = candles[i + 1].open
                per_unit = abs(entry - sig.stop)
                if per_unit > 0 and ((sig.stop < entry) if sig.side == "Buy" else (sig.stop > entry)):
                    qty = min(eq * risk_pct / 100 * sig.size_mult / per_unit, eq * max_pos_pct / 100 / entry)
                    eq -= entry * qty * cost
                    pos = {"side": sig.side, "entry": entry, "stop": sig.stop, "t1": sig.t1, "t2": sig.t2,
                           "qty": qty, "risk": qty * per_unit, "be": False}
        mark = eq + ((candles[i + 1].close - pos["entry"]) * pos["qty"] * (1 if pos["side"] == "Buy" else -1)
                     if pos else 0)
        curve.append(mark)

    def stats(c: list[float], r: list[float], px: list[float]) -> BTResult:
        rets = [c[k] / c[k - 1] - 1 for k in range(1, len(c))]
        m = sum(rets) / len(rets) if rets else 0
        sd = math.sqrt(sum((x - m) ** 2 for x in rets) / max(1, len(rets) - 1)) if rets else 0
        return BTResult(len(r), sum(1 for x in r if x > 0) / len(r) if r else 0, sum(r) / len(r) if r else 0,
                        (c[-1] / c[0] - 1) * 100, _dd(c), m / sd * math.sqrt(bars_per_year) if sd else 0,
                        (px[-1] / px[0] - 1) * 100, _dd(px), len(c) / bars_per_year * 365)

    px = [c.close for c in candles[250:]]
    full = stats(curve, [r for _, r in rs], px)
    h = len(curve) // 2
    first = stats(curve[:h + 1], [r for k, r in rs if k <= h], px[:h + 1])
    second = stats(curve[h:], [r for k, r in rs if k > h], px[h:])
    return full, first, second
