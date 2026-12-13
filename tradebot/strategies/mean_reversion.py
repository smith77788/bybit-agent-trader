"""Возврат к среднему: вход от границы полосы Боллинджера при перекупленности/перепроданности RSI,
цели — середина и противоположная граница полосы."""
from __future__ import annotations

from ..agents import Signal, Snapshot
from ..indicators import Candle, bollinger, rsi
from .base import Param, Side, Strategy, register


@register
class MeanReversion(Strategy):
    name = "mean_reversion"
    title = "Возврат к среднему (Боллинджер + RSI)"
    kind = "mean_reversion"
    regimes = ("flat",)
    PARAMS = {
        "bb_k": Param(2.0, 1.0, 3.5, "ширина полосы, σ"),
        "rsi_low": Param(32.0, 10.0, 45.0, "RSI ниже — перепроданность"),
        "rsi_high": Param(68.0, 55.0, 90.0, "RSI выше — перекупленность"),
        "stop_atr": Param(1.2, 0.7, 4.0, "стоп за границей полосы, ATR"),
    }

    def _entry(self, symbol: str, candles: list[Candle], s: Snapshot) -> tuple[Signal | None, str]:
        closes = [c.close for c in candles]
        lo, mid, hi = bollinger(closes, 20, self.p["bb_k"])
        px, a, r = s.close, s.atr, s.rsi
        if px <= lo and r < self.p["rsi_low"]:
            side: Side = "Buy"
            stop = min(px, lo) - self.p["stop_atr"] * a
            t1, t2 = mid, hi
        elif px >= hi and r > self.p["rsi_high"]:
            side = "Sell"
            stop = max(px, hi) + self.p["stop_atr"] * a
            t1, t2 = mid, lo
        else:
            return None, "Цена внутри полосы или RSI нейтральный: ждём край диапазона."
        sig = self._make(symbol, side, px, stop, 0, 0, a,
                         [f"цена у {'нижней' if side == 'Buy' else 'верхней'} границы полосы, RSI {r:.0f}",
                          "цели: середина и противоположная граница полосы"], t1=t1, t2=t2)
        return sig, "Возврат к среднему: вход от края диапазона"

    def exit_reason(self, side: Side, candles: list[Candle], snap: Snapshot | None = None) -> str | None:
        r = rsi([c.close for c in candles], 14)[-1]
        if r is None:
            return None
        if side == "Buy" and r > 70:
            return f"RSI {r:.0f}: перепроданность снята с запасом"
        if side == "Sell" and r < 30:
            return f"RSI {r:.0f}: перекупленность снята с запасом"
        return None
