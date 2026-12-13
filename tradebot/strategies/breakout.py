"""Пробой: закрытие за пределами канала Дончиана с подтверждением объёмом.
Стоп — за серединой канала (не ближе N ATR), выход — при возврате цены внутрь канала."""
from __future__ import annotations

from ..agents import Signal, Snapshot
from ..indicators import Candle
from .base import Param, Side, Strategy, register


def donchian(candles: list[Candle], n: int) -> tuple[float, float]:
    """Канал по n свечам ДО последней (последняя свеча — та, что пробивает)."""
    w = candles[-n - 1:-1]
    return max(c.high for c in w), min(c.low for c in w)


@register
class Breakout(Strategy):
    name = "breakout"
    title = "Пробой канала Дончиана"
    kind = "breakout"
    regimes = ("high_vol", "trend")
    PARAMS = {
        "channel": Param(20, 10, 100, "длина канала, свечей"),
        "vol_mult": Param(1.3, 1.0, 5.0, "объём пробойной свечи ≥ среднего × множитель"),
        "min_stop_atr": Param(1.5, 0.7, 5.0, "стоп не ближе стольких ATR"),
        "t1_r": Param(1.5, 0.5, 5.0, "первая цель, R"),
        "t2_r": Param(3.0, 1.5, 10.0, "вторая цель, R"),
    }

    def _entry(self, symbol: str, candles: list[Candle], s: Snapshot) -> tuple[Signal | None, str]:
        n = int(self.p["channel"])
        hi, lo = donchian(candles, n)
        last = candles[-1]
        px, a = s.close, s.atr
        avg_vol = sum(c.volume for c in candles[-n - 1:-1]) / n
        vol_ok = avg_vol <= 0 or last.volume >= self.p["vol_mult"] * avg_vol
        if px > hi:
            side: Side = "Buy"
        elif px < lo:
            side = "Sell"
        else:
            return None, f"Цена внутри канала {n} свечей: пробоя нет."
        if not vol_ok:
            return None, "Пробой без подтверждения объёмом: пропускаем."
        sgn = 1 if side == "Buy" else -1
        mid = (hi + lo) / 2
        stop = mid if abs(px - mid) >= self.p["min_stop_atr"] * a else px - sgn * self.p["min_stop_atr"] * a
        sig = self._make(symbol, side, px, stop, self.p["t1_r"], self.p["t2_r"], a,
                         [f"закрытие {'выше максимума' if side == 'Buy' else 'ниже минимума'} {n} свечей "
                          f"({hi if side == 'Buy' else lo:.6g})",
                          "объём подтверждает" if avg_vol > 0 else "объёмов нет, без фильтра"])
        return sig, "Пробой канала"

    def exit_reason(self, side: Side, candles: list[Candle], snap: Snapshot | None = None) -> str | None:
        n = int(self.p["channel"])
        if len(candles) < n + 2:
            return None
        hi, lo = donchian(candles, n)   # скользящий канал: середина подтягивается за ценой
        px = candles[-1].close
        mid = (hi + lo) / 2
        if side == "Buy" and px < mid:
            return "цена вернулась ниже середины канала: ложный пробой"
        if side == "Sell" and px > mid:
            return "цена вернулась выше середины канала: ложный пробой"
        return None
