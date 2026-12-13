"""Библиотека подключаемых стратегий с авто-выбором по режиму рынка.

    from tradebot import strategies
    sel = strategies.AutoSelector()
    s = sel.select("BTCUSDT", candles)        # режим + стратегия + Signal (или None) с причиной
    sig, note, snap = strategies.strategist("BTCUSDT", candles)   # замена agents.strategist

Сигналы — обычные `agents.Signal`: их принимает `RiskManager.plan()`; стратегии не ставят ордера сами.
Новая стратегия: класс-наследник `Strategy` с декоратором `@register` в своём файле + импорт ниже.
"""
from .base import REGISTRY, Decision, Param, Strategy, get, register, validate
from . import breakout, mean_reversion, trend  # noqa: F401  (регистрация стратегий)
from .regime import KINDS, KINDS_RU, MarketRegime, RegimeDetector
from .selector import DEFAULT_MAP, AutoSelector, Selection, backtest_frames, default_selector, strategist

__all__ = ["REGISTRY", "Decision", "Param", "Strategy", "get", "register", "validate", "KINDS", "KINDS_RU",
           "MarketRegime", "RegimeDetector", "DEFAULT_MAP", "AutoSelector", "Selection", "backtest_frames",
           "default_selector", "strategist", "catalog"]


def catalog() -> list[dict]:
    """Описание всех стратегий и их параметров (для UI/API)."""
    return [cls().describe() for cls in REGISTRY.values()]
