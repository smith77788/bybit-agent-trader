"""Авто-выбор стратегии под режим рынка и адаптеры к существующему движку/бэктесту.

Карта по умолчанию:
    trend    → trend_following, затем breakout (полный размер)
    flat     → mean_reversion
    high_vol → breakout, размер × 0.5 (решает риск-менеджер, стратегия только уменьшает)
    crash    → без новых входов

`strategist()` повторяет сигнатуру `agents.strategist(symbol, candles, regime)` и возвращает
`(Signal | None, note, Snapshot)` — сигнал идёт в `RiskManager.plan()` без изменений, обойти риск нельзя.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..agents import Signal, Snapshot
from ..indicators import Candle
from .base import MIN_BARS, Decision, Strategy, get
from .regime import LEGACY, MarketRegime, RegimeDetector

DEFAULT_MAP: dict[str, tuple[tuple[str, float], ...]] = {
    "trend": (("trend_following", 1.0), ("breakout", 1.0)),
    "flat": (("mean_reversion", 1.0),),
    "high_vol": (("breakout", 0.5),),
    "crash": (),
}
_FROM_LEGACY = {v: k for k, v in LEGACY.items()}


@dataclass
class Selection:
    regime: MarketRegime | None
    kind: str
    decision: Decision
    tried: list[str] = field(default_factory=list)

    @property
    def signal(self) -> Signal | None:
        return self.decision.signal


class AutoSelector:
    def __init__(self, mapping: dict[str, tuple[tuple[str, float], ...]] | None = None,
                 params: dict[str, dict[str, float]] | None = None, detector: RegimeDetector | None = None):
        self.mapping = mapping or DEFAULT_MAP
        params = params or {}
        names = {n for chain in self.mapping.values() for n, _ in chain}
        self.strategies: dict[str, Strategy] = {n: get(n, **params.get(n, {})) for n in names}
        self.detector = detector or RegimeDetector()

    def candidates(self, kind: str) -> list[tuple[Strategy, float]]:
        return [(self.strategies[n], m) for n, m in self.mapping.get(kind, ())]

    def select(self, symbol: str, candles: list[Candle], kind: str | None = None,
               regime: MarketRegime | None = None, snap: Snapshot | None = None) -> Selection:
        """kind — принудительный режим (trend/flat/high_vol/crash или старое имя calm/ranging/...);
        без него режим определяет детектор."""
        if kind is None:
            regime = regime or self.detector.detect(candles)
            kind = regime.kind
        kind = _FROM_LEGACY.get(kind, kind)
        if kind not in DEFAULT_MAP and kind not in self.mapping:
            raise ValueError(f"неизвестный режим {kind!r}")
        if len(candles) < MIN_BARS:
            return Selection(regime, kind, Decision(None, f"мало истории: {len(candles)} свечей", ""))
        cands = self.candidates(kind)
        if not cands:
            return Selection(regime, kind, Decision(None, f"Режим «{kind}»: новые сделки не открываем.", ""))
        snap = snap or Snapshot.build(symbol, candles)
        tried, notes = [], []
        for strat, mult in cands:
            d = strat.evaluate(symbol, candles, LEGACY[kind], mult, snap)
            tried.append(strat.name)
            if d.signal:
                d.signal.reasons.insert(0, f"режим: {kind}, стратегия: {strat.title}")
                return Selection(regime, kind, d, tried)
            notes.append(f"{strat.name}: {d.note}")
        return Selection(regime, kind, Decision(None, " | ".join(notes), tried[-1]), tried)

    def exit_reason(self, strategy_name: str, side: str, candles: list[Candle]) -> str | None:
        strat = self.strategies.get(strategy_name)
        return strat.exit_reason(side, candles) if strat else None  # type: ignore[arg-type]


_default: AutoSelector | None = None


def default_selector() -> AutoSelector:
    global _default
    if _default is None:
        _default = AutoSelector()
    return _default


def strategist(symbol: str, candles: list[Candle], regime: str | None = None
               ) -> tuple[Signal | None, str, Snapshot]:
    """Совместимая замена `agents.strategist`: тот же вход/выход. regime=None — определить автоматически."""
    snap = Snapshot.build(symbol, candles)
    sel = default_selector().select(symbol, candles, regime, snap=snap)
    return sel.signal, sel.decision.note, snap


def backtest_frames(candles: list[Candle], symbol: str, selector: AutoSelector | None = None):
    """Кадры для `backtest.simulate()` по авто-выбору (сигнал по закрытой свече i-1, вход по открытию i).
    Проверки истории — те же, что в `backtest.prepare()`."""
    from .. import backtest

    if len(candles) <= backtest.WARMUP:
        raise ValueError(f"Нужно минимум {backtest.WARMUP + 1} закрытых свечей")
    backtest.prepare(candles[: backtest.WARMUP + 1], symbol)  # проверки формата первых свечей
    step = candles[1].ts - candles[0].ts
    for i in range(1, len(candles)):
        c = candles[i]
        if candles[i].ts - candles[i - 1].ts != step:
            raise ValueError("В истории есть пропуски или повторяющиеся свечи")
        if not (0 < c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high):
            raise ValueError("Недопустимые цены в истории")
    sel = selector or default_selector()
    regs = sel.detector.series(candles)
    frames = []
    for i in range(backtest.WARMUP, len(candles)):
        window = candles[max(0, i - backtest.WINDOW):i]
        s = sel.select(symbol, window, regs[i - 1])
        frames.append(backtest.Frame(candles[i], s.signal))
    return frames
