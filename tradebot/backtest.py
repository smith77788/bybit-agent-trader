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


WARMUP = 251  # первая оценка на закрытии свечи с индексом 250


@dataclass(frozen=True)
class Frame:
    bar: Candle
    signal: agents.Signal | None  # известен до открытия bar


def prepare(candles: list[Candle], symbol: str) -> list[Frame]:
    """Считаем сигналы один раз для всех вариантов, включая периоды открытых позиций."""
    if len(candles) <= WARMUP:
        raise ValueError(f"Нужно минимум {WARMUP + 1} закрытых свечей")
    step = candles[1].ts - candles[0].ts
    for i, c in enumerate(candles):
        if step <= 0 or (i and c.ts - candles[i - 1].ts != step):
            raise ValueError("В истории есть пропуски или повторяющиеся свечи")
        if not (0 < c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high
                and all(math.isfinite(x) for x in (c.open, c.high, c.low, c.close))):
            raise ValueError("Недопустимые цены в истории")
    regs = regimes_series(candles)
    frames = []
    for i in range(WARMUP, len(candles)):
        signal, _, _ = agents.strategist(symbol, candles[max(0, i - WINDOW):i], regs[i - 1])
        frames.append(Frame(candles[i], signal))
    return frames


@dataclass(frozen=True)
class Trade:
    """Закрытая сделка бэктеста: время в мс, цены, итог в USDT после комиссий и в R."""
    side: str
    strategy: str
    regime: str
    entry_ts: int
    exit_ts: int
    entry: float
    exit: float
    qty: float
    pnl: float
    r: float


@dataclass
class _Position:
    direction: int
    entry: float
    qty: float
    stop: float
    t1: float
    t2: float
    risk: float
    ts: int = 0
    strategy: str = ""
    regime: str = ""

    def exit_price(self, bar: Candle) -> float | None:
        long = self.direction == 1
        # При гэпе стоп исполняется по худшему открытию. Если порядок
        # касаний внутри свечи неизвестен, приоритет у стопа.
        if (bar.low <= self.stop if long else bar.high >= self.stop):
            return min(self.stop, bar.open) if long else max(self.stop, bar.open)
        if (bar.high >= self.t2 if long else bar.low <= self.t2):
            return self.t2
        if (bar.high >= self.t1 if long else bar.low <= self.t1):
            self.stop = self.entry  # действует со следующей свечи
        return None


def _stats(curve: list[float], rs: list[float], px: list[float], bars_per_year: float) -> BTResult:
    rets = [y / x - 1 for x, y in zip(curve, curve[1:]) if x > 0]
    m = sum(rets) / len(rets) if rets else 0
    sd = math.sqrt(sum((x - m) ** 2 for x in rets) / (len(rets) - 1)) if len(rets) > 1 else 0
    return BTResult(len(rs), sum(x > 0 for x in rs) / len(rs) if rs else 0, sum(rs) / len(rs) if rs else 0,
                    (curve[-1] / curve[0] - 1) * 100 if curve[0] else 0, _dd(curve),
                    m / sd * math.sqrt(bars_per_year) if sd else 0,
                    (px[-1] / px[0] - 1) * 100, _dd(px), (len(curve) - 1) / bars_per_year * 365)


def simulate(frames: list[Frame], risk_pct: float = 0.5, max_pos_pct: float = 20.0,
             fee_bps: float = 5.5, slip_bps: float = 3.0, bars_per_year: float = 8760,
             *, regimes: tuple[str, ...] | None = None,
             journal: list[Trade] | None = None) -> tuple[BTResult, BTResult, BTResult]:
    """Один независимый счёт. Две половины — срезы той же кривой, сделки по дате выхода.
    Если передан journal, в него дописываются закрытые сделки (для отчёта)."""
    if not frames:
        raise ValueError("Нет свечей для моделирования")
    if (not all(math.isfinite(x) and x >= 0 for x in (risk_pct, max_pos_pct, fee_bps, slip_bps))
            or not math.isfinite(bars_per_year) or bars_per_year <= 0):
        raise ValueError("Некорректные параметры бэктеста")
    cost = (fee_bps + slip_bps) / 1e4
    cash = 1000.0
    curve = [cash]
    px = [frames[0].bar.open]
    trades: list[tuple[int, float]] = []
    pos = None
    for i, frame in enumerate(frames, 1):
        bar, sig = frame.bar, frame.signal
        if pos is None and cash > 0 and sig and (regimes is None or sig.regime in regimes):
            entry = bar.open
            direction = 1 if sig.side == "Buy" else -1
            per_unit = direction * (entry - sig.stop)
            reward = direction * (sig.t2 - entry)
            if (sig.stop > 0 and per_unit > 0 and reward >= 1.5 * per_unit
                    and direction * (sig.t1 - entry) > 0):
                qty = min(cash * risk_pct / 100 * sig.size_mult / per_unit, cash * max_pos_pct / 100 / entry)
                if qty > 0:
                    pos = _Position(direction, entry, qty, sig.stop, sig.t1, sig.t2, qty * per_unit,
                                    bar.ts, sig.strategy, sig.regime)
                    cash -= entry * qty * cost

        mark = cash
        if pos:
            exit_px = pos.exit_price(bar)
            if exit_px is None and i == len(frames):
                exit_px = bar.close  # оцениваем ликвидацию остатка с расходами на выход
            if exit_px is not None:
                settlement = ((exit_px - pos.entry) * pos.direction - exit_px * cost) * pos.qty
                cash += settlement
                net = settlement - pos.entry * pos.qty * cost
                trades.append((i, net / pos.risk))
                if journal is not None:
                    journal.append(Trade("Buy" if pos.direction == 1 else "Sell", pos.strategy, pos.regime,
                                         pos.ts, bar.ts, pos.entry, exit_px, pos.qty, net, net / pos.risk))
                mark = cash
                pos = None
            else:
                mark += (bar.close - pos.entry) * pos.qty * pos.direction
        curve.append(mark)
        px.append(bar.close)

    h = (len(frames) + 1) // 2
    full = _stats(curve, [r for _, r in trades], px, bars_per_year)
    first = _stats(curve[:h + 1], [r for k, r in trades if k <= h], px[:h + 1], bars_per_year)
    second = _stats(curve[h:], [r for k, r in trades if k > h], px[h:], bars_per_year)
    return full, first, second


def run(candles: list[Candle], symbol: str, risk_pct: float = 0.5, max_pos_pct: float = 20.0,
        fee_bps: float = 5.5, slip_bps: float = 3.0, bars_per_year: float = 8760) -> tuple[BTResult, BTResult, BTResult]:
    return simulate(prepare(candles, symbol), risk_pct, max_pos_pct, fee_bps, slip_bps, bars_per_year)
