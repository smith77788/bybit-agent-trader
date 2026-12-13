"""Общий интерфейс подключаемых стратегий.

Стратегия получает только закрытые свечи (бар i считается по барам 0..i) и возвращает:
- сигнал на вход — обычный `agents.Signal`, тот же формат, что у встроенного стратега. Дальше он идёт
  в `RiskManager.plan()` как есть: стратегия не считает размер позиции и не ставит ордера сама;
- сигнал на выход — `exit_reason()` для открытой позиции (строка-причина или None).

Стратегии регистрируются декоратором `register` и выбираются по имени или по режиму рынка (см. selector.py).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, ClassVar, Literal

from ..agents import Signal, Snapshot
from ..indicators import Candle

Side = Literal["Buy", "Sell"]
MIN_BARS = 250  # столько закрытых свечей нужно Snapshot (EMA200 + запас)


@dataclass(frozen=True)
class Param:
    """Описание параметра стратегии: значение по умолчанию и допустимые границы (для UI и подбора)."""
    default: float
    lo: float
    hi: float
    help: str = ""

    def check(self, name: str, v: float) -> float:
        v = float(v)
        if not (self.lo <= v <= self.hi):
            raise ValueError(f"параметр {name}={v} вне диапазона [{self.lo}, {self.hi}]")
        return v


@dataclass
class Decision:
    """Результат оценки: сигнал (или None) и человекочитаемая причина."""
    signal: Signal | None
    note: str
    strategy: str
    extra: dict[str, Any] = field(default_factory=dict)


class Strategy:
    """Базовый класс. Наследник задаёт name/title/kind/regimes/PARAMS и реализует `_entry`."""
    name: ClassVar[str] = ""
    title: ClassVar[str] = ""
    kind: ClassVar[str] = ""                  # trend | mean_reversion | breakout
    regimes: ClassVar[tuple[str, ...]] = ()   # для каких режимов рынка (MarketRegime.kind) стратегия подходит
    PARAMS: ClassVar[dict[str, Param]] = {}

    def __init__(self, **params: float):
        unknown = set(params) - set(self.PARAMS)
        if unknown:
            raise ValueError(f"{self.name}: неизвестные параметры {sorted(unknown)}")
        self.p = {k: spec.check(k, params.get(k, spec.default)) for k, spec in self.PARAMS.items()}

    def with_params(self, **params: float) -> "Strategy":
        return type(self)(**{**self.p, **params})

    def describe(self) -> dict:
        return {"name": self.name, "title": self.title, "kind": self.kind, "regimes": list(self.regimes),
                "params": {k: {"value": self.p[k], "default": s.default, "lo": s.lo, "hi": s.hi, "help": s.help}
                           for k, s in self.PARAMS.items()}}

    # ----- вход
    def evaluate(self, symbol: str, candles: list[Candle], regime: str = "", size_mult: float = 1.0,
                 snap: Snapshot | None = None) -> Decision:
        if len(candles) < MIN_BARS:
            return Decision(None, f"мало истории: {len(candles)} < {MIN_BARS} свечей", self.name)
        snap = snap or Snapshot.build(symbol, candles)
        if not snap.atr or snap.atr <= 0:
            return Decision(None, "ATR не определён", self.name)
        sig, note = self._entry(symbol, candles, snap)
        if sig is not None:
            sig = replace(sig, regime=regime or sig.regime, size_mult=sig.size_mult * size_mult,
                          bar_ts=snap.bar_ts, strategy=sig.strategy or self.name)
            bad = validate(sig)
            if bad:
                return Decision(None, f"сигнал отброшен: {bad}", self.name)
        return Decision(sig, note, self.name)

    def _entry(self, symbol: str, candles: list[Candle], snap: Snapshot) -> tuple[Signal | None, str]:
        raise NotImplementedError

    # ----- выход
    def exit_reason(self, side: Side, candles: list[Candle], snap: Snapshot | None = None) -> str | None:
        """Сигнал на досрочный выход из открытой позиции (стоп/тейки ставит риск-менеджер отдельно)."""
        return None

    # ----- помощник для построения сигнала
    def _make(self, symbol: str, side: Side, entry: float, stop: float, r1: float, r2: float, atr_v: float,
              reasons: list[str], size_mult: float = 1.0, t1: float | None = None,
              t2: float | None = None) -> Signal:
        sgn = 1 if side == "Buy" else -1
        r = abs(entry - stop)
        return Signal(symbol, side, self.name, entry, stop,
                      t1 if t1 is not None else entry + sgn * r1 * r,
                      t2 if t2 is not None else entry + sgn * r2 * r,
                      atr_v, size_mult, reasons)


def validate(sig: Signal) -> str | None:
    """Базовая самопроверка формы сигнала. Лимиты риска (R/R, дистанция стопа, размер) проверяет RiskManager."""
    long = sig.side == "Buy"
    if sig.side not in ("Buy", "Sell"):
        return "неизвестная сторона"
    if not all(x > 0 for x in (sig.entry, sig.stop, sig.t1, sig.t2, sig.atr)):
        return "цены должны быть положительными"
    if long and not (sig.stop < sig.entry < sig.t1 <= sig.t2):
        return "для лонга нужно stop < entry < t1 <= t2"
    if not long and not (sig.stop > sig.entry > sig.t1 >= sig.t2):
        return "для шорта нужно stop > entry > t1 >= t2"
    if not (0 < sig.size_mult <= 1):
        return "size_mult должен быть в (0, 1]: стратегия может только уменьшать размер"
    return None


REGISTRY: dict[str, type[Strategy]] = {}


def register(cls: type[Strategy]) -> type[Strategy]:
    if not cls.name or cls.name in REGISTRY:
        raise ValueError(f"стратегия без имени или дубль: {cls.name!r}")
    REGISTRY[cls.name] = cls
    return cls


def get(name: str, **params: float) -> Strategy:
    try:
        return REGISTRY[name](**params)
    except KeyError:
        raise KeyError(f"нет стратегии {name!r}; есть: {sorted(REGISTRY)}") from None
