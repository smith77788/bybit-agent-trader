"""Сравнение фильтров STRATEGIST. Вход — история, выход — отчёт без доступа к счёту."""
from __future__ import annotations

import hashlib
import itertools
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone

from . import backtest
from .agents import REGIMES_RU
from .backtest import BTResult, Frame
from .indicators import Candle

BASE = ("calm", "nervous", "ranging")
MIN_TRADES = 5
MIN_BARS = 100


@dataclass(frozen=True)
class Assumptions:
    risk_pct: float
    max_pos_pct: float
    fee_bps: float
    slip_bps: float
    bars_per_year: float

    def score(self, frames: list[Frame], regimes: tuple[str, ...]) -> BTResult:
        return backtest.simulate(frames, regimes=regimes, **asdict(self))[0]


@dataclass(frozen=True)
class Candidate:
    regimes: tuple[str, ...]
    first: BTResult
    second: BTResult

    def eligible(self, max_dd: float) -> bool:
        return all(r.trades >= MIN_TRADES and r.ret_pct > 0 and r.max_dd_pct < max_dd
                   for r in (self.first, self.second))

    def rank(self) -> tuple[float, float]:
        return min(self.first.ret_pct, self.second.ret_pct), -max(self.first.max_dd_pct, self.second.max_dd_pct)


def select(training: list[Frame], assumptions: Assumptions, max_dd: float) -> tuple[list[Candidate], Candidate | None]:
    """Отбор видит только два первых окна. При равенстве предпочитаем базовый вариант."""
    mid = len(training) // 2
    first, second = training[:mid], training[mid:]
    trials = []
    for size in range(len(BASE), 0, -1):
        for regimes in itertools.combinations(BASE, size):
            trials.append(Candidate(regimes, assumptions.score(first, regimes), assumptions.score(second, regimes)))
    winner = max((t for t in trials if t.eligible(max_dd)), key=Candidate.rank, default=None)
    return trials, winner


def _row(label: str, r: BTResult) -> str:
    return (f"{label} · сделок {r.trades} · {r.ret_pct:+.3f}% · "
            f"просадка {r.max_dd_pct:.2f}% · побед {r.winrate:.0%}")


def run(candles: list[Candle], symbol: str, interval: str, assumptions: Assumptions, max_dd: float) -> dict:
    """Отдельный виртуальный счёт на каждое окно, без переноса позиций и капитала."""
    if len(candles) < backtest.WARMUP + 3 * MIN_BARS:
        raise ValueError(f"Для /lab нужно минимум {backtest.WARMUP + 3 * MIN_BARS} закрытых свечей")
    frames = backtest.prepare(candles, symbol)
    split = 2 * len(frames) // 3
    trials, winner = select(frames[:split], assumptions, max_dd)
    holdout = frames[split:]
    baseline = assumptions.score(holdout, BASE)
    start = datetime.fromtimestamp(holdout[0].bar.ts / 1000, timezone.utc)
    end = datetime.fromtimestamp(holdout[-1].bar.ts / 1000, timezone.utc)
    digest = hashlib.sha256()
    for bar in candles:
        digest.update(f"{bar.ts},{bar.open},{bar.high},{bar.low},{bar.close},{bar.volume}\n".encode())
    report = dict(version=1, interval=interval, bars=len(candles), history_sha256=digest.hexdigest(),
                  first_ts=candles[0].ts, second_window_ts=frames[split // 2].bar.ts,
                  holdout_ts=holdout[0].bar.ts, last_ts=holdout[-1].bar.ts,
                  assumptions=asdict(assumptions), max_dd=max_dd, min_trades=MIN_TRADES,
                  trials=[asdict(t) for t in trials], baseline=asdict(baseline), selected=None)
    timeframe = f"{interval} мин" if interval.isdigit() else interval
    lines = [f"🔬 {symbol} · {timeframe} · {len(trials)} вариантов",
             f"На сторону {assumptions.fee_bps:g} б.п. комиссии и {assumptions.slip_bps:g} б.п. проскальзывания. Без фандинга.",
             f"Проверка на свечах {start:%d.%m.%y %H:%M} — {end:%d.%m.%y %H:%M} UTC",
             _row("Все режимы", baseline)]
    if winner is None:
        lines.append(f"Нет кандидата с прибылью, просадкой ниже {max_dd:g}% и ≥{MIN_TRADES} сделками "
                     "в каждом из двух окон отбора.")
    else:
        regimes = winner.regimes
        normal = baseline if regimes == BASE else assumptions.score(holdout, regimes)
        double = replace(assumptions, fee_bps=2 * assumptions.fee_bps, slip_bps=2 * assumptions.slip_bps)
        stress = double.score(holdout, regimes)
        report.update(selected=regimes, check=asdict(normal), stress=asdict(stress))
        lines.append("Выбор по первым двум окнам — " + ", ".join(REGIMES_RU[r] for r in regimes))
        lines.append(f"Результаты отбора {winner.first.ret_pct:+.2f}% и {winner.second.ret_pct:+.2f}%.")
        if regimes != BASE:
            lines.append(_row("На проверке", normal))
        lines.append(_row("Расходы ×2", stress))
        if normal.trades < MIN_TRADES:
            lines.append("Для вывода мало сделок.")
        elif min(normal.ret_pct, stress.ret_pct) <= 0 or max(normal.max_dd_pct, stress.max_dd_pct) >= max_dd:
            lines.append("Проверка доходности или просадки не пройдена.")
        elif regimes == BASE or normal.ret_pct <= baseline.ret_pct:
            lines.append("Улучшение относительно базовой стратегии не подтверждено.")
        else:
            lines.append("На этом периоде доходность выше базовой. Нужна проверка на новых данных.")
    lines.append("Только симуляция. Торговые настройки не менялись.")
    report["summary"] = "\n".join(lines)
    return report


def history(engine, symbol: str):
    from .engine import INTERVAL_MIN
    s = engine.s
    if s.interval not in INTERVAL_MIN:
        raise ValueError(f"Неподдерживаемый интервал {s.interval}")
    candles, _ = engine.closed_candles(symbol, 5000)
    bpy = 365 * 1440 / INTERVAL_MIN[s.interval]
    model = Assumptions(s.risk.risk_per_trade_pct, s.risk.max_position_pct, s.fee_bps, 3.0, bpy)
    return candles[-5000:], model


def experiment(engine, symbol: str):
    candles, model = history(engine, symbol)
    report = run(candles, symbol, engine.s.interval, model, engine.s.risk.max_drawdown_pct)
    engine.j.log("research", symbol, **report)
    return report
