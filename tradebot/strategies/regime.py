"""Простой детектор режима рынка по индикаторам: тренд / флет / высокая волатильность (+ обвал).

- высокая волатильность: ATR% (ATR/цена) текущей свечи в верхних `hi_vol_pct` своей истории;
- обвал: высокая волатильность и падение за 20 свечей сильнее `crash_z` σ — новых входов нет;
- тренд: эффективность Кауфмана ER(20) ≥ `trend_er` или EMA50 и EMA200 выстроены с наклоном EMA50;
- иначе флет.
Режим переключается только после `confirm` одинаковых сырых оценок подряд (обвал — сразу).
Считается только по закрытым свечам."""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..indicators import Candle, atr, efficiency_ratio, ema, returns, stdev

KINDS = ("trend", "flat", "high_vol", "crash")
KINDS_RU = {"trend": "тренд", "flat": "флет", "high_vol": "высокая волатильность", "crash": "обвал"}
# Имена режимов встроенного стратега (agents.REGIMES_RU) — пишем их в Signal.regime для совместимости
# с журналом, бэктестом (`simulate(regimes=...)`) и экранами.
LEGACY = {"trend": "calm", "flat": "ranging", "high_vol": "nervous", "crash": "free_fall"}


@dataclass
class MarketRegime:
    kind: str
    vol_pct: float
    er: float
    z20: float
    trend_dir: int
    raw_last: list[str]
    why: str

    @property
    def legacy(self) -> str:
        return LEGACY[self.kind]

    @property
    def title(self) -> str:
        return KINDS_RU[self.kind]


@dataclass(frozen=True)
class RegimeDetector:
    hi_vol_pct: float = 0.85
    crash_z: float = -1.5
    trend_er: float = 0.30
    lookback: int = 200
    confirm: int = 3

    def _raw(self, closes: list[float], atr_pct: list[float | None], i: int) -> tuple[str, float, float, float, int]:
        """Сырая оценка на закрытии свечи i (используются только бары 0..i)."""
        cur = atr_pct[i]
        hist = [x for x in atr_pct[max(0, i - self.lookback + 1):i + 1] if x is not None]
        if cur is None or len(hist) < 30 or i < 60:
            return "flat", 0.5, 0.0, 0.0, 0
        vol_pct = sum(1 for x in hist if x <= cur) / len(hist)
        win = closes[: i + 1]
        er = efficiency_ratio(win, 20)
        r = returns(win[-25:])
        sd = stdev(r)
        z20 = (win[-1] / win[-21] - 1) / (sd * math.sqrt(20)) if sd else 0.0
        e50, e200 = ema(win[-260:], 50)[-1], ema(win[-260:], 200)[-1]
        e50_prev = ema(win[-265:-5], 50)[-1] if len(win) > 265 else None
        tdir = 0
        if e50 and e200 and e50_prev:
            if win[-1] > e50 > e200 and e50 > e50_prev:
                tdir = 1
            elif win[-1] < e50 < e200 and e50 < e50_prev:
                tdir = -1
        if vol_pct >= self.hi_vol_pct and z20 <= self.crash_z:
            kind = "crash"
        elif vol_pct >= self.hi_vol_pct:
            kind = "high_vol"
        elif er >= self.trend_er or tdir:
            kind = "trend"
        else:
            kind = "flat"
        return kind, vol_pct, er, z20, tdir

    def series(self, candles: list[Candle]) -> list[str]:
        """Подтверждённый режим на закрытии каждой свечи (для бэктеста), без заглядывания вперёд."""
        closes = [c.close for c in candles]
        a = atr(candles, 14)
        ap = [x / c if x is not None and c else None for x, c in zip(a, closes)]
        out, raws, conf = [], [], None
        for i in range(len(candles)):
            k = self._raw(closes, ap, i)[0]
            raws.append(k)
            if conf is None or k == "crash" or (len(raws) >= self.confirm and len(set(raws[-self.confirm:])) == 1):
                conf = k
            out.append(conf)
        return out

    def detect(self, candles: list[Candle], tail: int = 30) -> MarketRegime:
        closes = [c.close for c in candles]
        a = atr(candles, 14)
        ap = [x / c if x is not None and c else None for x, c in zip(a, closes)]
        n = len(candles)
        raws: list[str] = []
        conf = None
        last = ("flat", 0.5, 0.0, 0.0, 0)
        for i in range(max(0, n - tail), n):
            last = self._raw(closes, ap, i)
            raws.append(last[0])
            if conf is None or last[0] == "crash" or (
                    len(raws) >= self.confirm and len(set(raws[-self.confirm:])) == 1):
                conf = last[0]
        _, vp, er, z, tdir = last
        conf = conf or "flat"
        why = (f"ATR выше {vp:.0%} своей истории, эффективность тренда ER={er:.2f}, "
               f"движение за 20 свечей {z:+.1f}σ, EMA50/200: "
               + {1: "вверх", -1: "вниз", 0: "нет структуры"}[tdir])
        return MarketRegime(conf, vp, er, z, tdir, raws[-5:], why)
