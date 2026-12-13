"""Тренд-следование: вход по направлению EMA-структуры на откате к EMA20, выход при сломе структуры."""
from __future__ import annotations

from ..agents import Signal, Snapshot
from ..indicators import Candle, ema
from .base import Param, Side, Strategy, register


@register
class TrendFollowing(Strategy):
    name = "trend_following"
    title = "Тренд-следование (EMA 20/50/200)"
    kind = "trend"
    regimes = ("trend",)
    PARAMS = {
        "stop_atr": Param(2.0, 1.0, 5.0, "стоп в ATR от входа"),
        "max_chase_atr": Param(1.5, 0.5, 4.0, "не входим, если цена дальше стольких ATR от EMA20"),
        "t1_r": Param(1.5, 0.5, 5.0, "первая цель, R"),
        "t2_r": Param(3.0, 1.5, 10.0, "вторая цель, R"),
    }

    def _entry(self, symbol: str, candles: list[Candle], s: Snapshot) -> tuple[Signal | None, str]:
        px, a = s.close, s.atr
        up = px > s.ema20 > s.ema50 > s.ema200 and s.ema50_slope > 0
        dn = px < s.ema20 < s.ema50 < s.ema200 and s.ema50_slope < 0
        if not (up or dn):
            return None, "EMA20/50/200 не выстроены в одну сторону: тренда нет."
        if abs(px - s.ema20) > self.p["max_chase_atr"] * a:
            return None, f"цена дальше {self.p['max_chase_atr']:g} ATR от EMA20: не догоняем, ждём откат."
        side: Side = "Buy" if up else "Sell"
        sgn = 1 if up else -1
        stop = px - sgn * self.p["stop_atr"] * a
        sig = self._make(symbol, side, px, stop, self.p["t1_r"], self.p["t2_r"], a,
                         [f"EMA20 {'>' if up else '<'} EMA50 {'>' if up else '<'} EMA200, наклон EMA50 "
                          f"{'вверх' if up else 'вниз'}",
                          f"стоп {self.p['stop_atr']:g} ATR, цели {self.p['t1_r']:g}R и {self.p['t2_r']:g}R"])
        return sig, "Тренд-следование: вход по тренду"

    def exit_reason(self, side: Side, candles: list[Candle], snap: Snapshot | None = None) -> str | None:
        closes = [c.close for c in candles]
        e50 = ema(closes, 50)[-1]
        if e50 is None:
            return None
        if side == "Buy" and closes[-1] < e50:
            return "закрытие ниже EMA50: тренд сломан"
        if side == "Sell" and closes[-1] > e50:
            return "закрытие выше EMA50: тренд сломан"
        return None
