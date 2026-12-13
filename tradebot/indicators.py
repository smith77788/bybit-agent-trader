"""Индикаторы на чистом Python (без pandas), чтобы бот был лёгким и проверяемым.
Все функции используют только прошлые данные: значение для бара i считается по барам 0..i."""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Candle:
    ts: int        # открытие свечи, мс UTC
    open: float
    high: float
    low: float
    close: float
    volume: float


def sma(xs: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    s = 0.0
    for i, x in enumerate(xs):
        s += x
        if i >= n:
            s -= xs[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def ema(xs: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    k = 2 / (n + 1)
    e = None
    for i, x in enumerate(xs):
        if i < n - 1:
            out.append(None)
            continue
        if e is None:
            e = sum(xs[i - n + 1:i + 1]) / n
        else:
            e = x * k + e * (1 - k)
        out.append(e)
    return out


def atr(c: list[Candle], n: int = 14) -> list[float | None]:
    trs = []
    for i, b in enumerate(c):
        if i == 0:
            trs.append(b.high - b.low)
        else:
            pc = c[i - 1].close
            trs.append(max(b.high - b.low, abs(b.high - pc), abs(b.low - pc)))
    # сглаживание Уайлдера
    out: list[float | None] = []
    a = None
    for i, tr in enumerate(trs):
        if i < n - 1:
            out.append(None)
            continue
        a = sum(trs[:n]) / n if a is None else (a * (n - 1) + tr) / n
        out.append(a)
    return out


def rsi(xs: list[float], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None]
    g = l = None
    for i in range(1, len(xs)):
        d = xs[i] - xs[i - 1]
        up, dn = max(d, 0.0), max(-d, 0.0)
        if i < n:
            out.append(None)
            g = (g or 0) + up
            l = (l or 0) + dn
            continue
        if i == n:
            g = ((g or 0) + up) / n
            l = ((l or 0) + dn) / n
        else:
            g = (g * (n - 1) + up) / n
            l = (l * (n - 1) + dn) / n
        out.append(100.0 if l == 0 else 100 - 100 / (1 + g / l))
    return out


def stdev(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def bollinger(xs: list[float], n: int = 20, k: float = 2.0) -> tuple[float, float, float] | None:
    if len(xs) < n:
        return None
    w = xs[-n:]
    m = sum(w) / n
    s = stdev(w)
    return m - k * s, m, m + k * s


def efficiency_ratio(xs: list[float], n: int = 20) -> float:
    """Kaufman ER: 1 = чистый тренд, 0 = шум/боковик."""
    if len(xs) <= n:
        return 0.0
    move = abs(xs[-1] - xs[-1 - n])
    path = sum(abs(xs[i] - xs[i - 1]) for i in range(len(xs) - n, len(xs)))
    return move / path if path else 0.0


def returns(xs: list[float]) -> list[float]:
    return [xs[i] / xs[i - 1] - 1 for i in range(1, len(xs)) if xs[i - 1]]
