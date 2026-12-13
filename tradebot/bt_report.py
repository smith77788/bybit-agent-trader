"""Бэктест на исторических свечах Bybit с отчётом.

История берётся из публичного API Bybit (ключи не нужны). Сигналы считает тот же код,
что и в живом движке (`agents.strategist` через `backtest.prepare`) и библиотека стратегий
(`strategies.backtest_frames`), сделки моделирует `backtest.simulate`. Здесь только загрузка,
варианты, метрики и файлы отчёта.

Запуск из консоли:
    python -m tradebot.bt_report BTCUSDT --interval 60 --days 180 --out reports
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import backtest
from .agents import REGIMES_RU
from .backtest import BTResult, Trade
from .indicators import Candle

INTERVAL_MIN = {"1": 1, "3": 3, "5": 5, "15": 15, "30": 30, "60": 60, "120": 120, "240": 240, "360": 360,
                "720": 720, "D": 1440}
MAX_BARS = 20_000           # ~20 запросов к API, около 2,3 года часовых свечей
DEFAULT_DAYS = 180

# Варианты: источник сигналов + режимы рынка, в которых разрешён вход.
#  bot  — STRATEGIST живого движка (agents.strategist через backtest.prepare), как в /exam;
#  lib  — авто-выбор библиотеки стратегий (tradebot.strategies.AutoSelector);
#  lib:<имя> — одна стратегия библиотеки во всех режимах, кроме обвала (в высокой волатильности размер ×0.5).
VARIANTS: dict[str, tuple[str, tuple[str, ...] | None, str]] = {
    "all": ("bot", None, "Бот: все режимы (как сейчас торгует)"),
    "trend": ("bot", ("calm", "nervous"), "Бот: только тренд"),
    "range": ("bot", ("ranging",), "Бот: только боковик"),
    "auto": ("lib", None, "Библиотека: авто-выбор по режиму"),
    "trend_following": ("lib:trend_following", None, "Библиотека: тренд-следование"),
    "mean_reversion": ("lib:mean_reversion", None, "Библиотека: возврат к среднему"),
    "breakout": ("lib:breakout", None, "Библиотека: пробой"),
}


def _frames(source: str, candles: list[Candle], symbol: str) -> list[backtest.Frame]:
    if source == "bot":
        return backtest.prepare(candles, symbol)
    from . import strategies
    if source == "lib":
        return strategies.backtest_frames(candles, symbol, strategies.AutoSelector())
    name = source.split(":", 1)[1]
    one = {"trend": ((name, 1.0),), "flat": ((name, 1.0),), "high_vol": ((name, 0.5),), "crash": ()}
    return strategies.backtest_frames(candles, symbol, strategies.AutoSelector(mapping=one))


@dataclass(frozen=True)
class Params:
    risk_pct: float = 0.5
    max_pos_pct: float = 20.0
    fee_bps: float = 5.5
    slip_bps: float = 3.0
    start_equity: float = 1000.0   # совпадает со стартовым счётом в backtest.simulate


@dataclass
class Metrics:
    trades: int
    wins: int
    winrate: float
    pnl_usdt: float
    ret_pct: float
    max_dd_pct: float
    sharpe: float
    profit_factor: float | None
    avg_r: float
    best_usdt: float
    worst_usdt: float
    max_loss_streak: int
    avg_hold_h: float
    bh_ret_pct: float
    bh_dd_pct: float


@dataclass
class VariantResult:
    name: str
    title: str
    metrics: Metrics
    first_half: BTResult
    second_half: BTResult
    trades: list[Trade] = field(default_factory=list)


@dataclass
class Report:
    symbol: str
    interval: str
    bars: int
    start_ts: int
    end_ts: int
    params: Params
    variants: list[VariantResult]

    def to_json(self) -> dict:
        return dict(version=1, symbol=self.symbol, interval=self.interval, bars=self.bars,
                    start=_iso(self.start_ts), end=_iso(self.end_ts), params=asdict(self.params),
                    variants=[dict(name=v.name, title=v.title, metrics=asdict(v.metrics),
                                   first_half=asdict(v.first_half), second_half=asdict(v.second_half),
                                   trades=[asdict(t) for t in v.trades]) for v in self.variants])


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")


def bars_per_year(interval: str) -> float:
    if interval not in INTERVAL_MIN:
        raise ValueError(f"Неподдерживаемый интервал {interval}. Допустимы: {', '.join(INTERVAL_MIN)}")
    return 365 * 1440 / INTERVAL_MIN[interval]


def bars_for_days(interval: str, days: float) -> int:
    """Сколько свечей нужно на период плюс разогрев индикаторов."""
    if not (math.isfinite(days) and days > 0):
        raise ValueError("Период должен быть больше нуля дней")
    need = math.ceil(days * 1440 / INTERVAL_MIN[interval]) + backtest.WARMUP
    if need > MAX_BARS:
        max_days = (MAX_BARS - backtest.WARMUP) * INTERVAL_MIN[interval] / 1440
        raise ValueError(f"Слишком длинный период: на интервале {interval} максимум {max_days:.0f} дн.")
    return need


def fetch_history(symbol: str, interval: str, days: float, *, client=None,
                  now_ms: int | None = None) -> list[Candle]:
    """Закрытые свечи USDT-перпетуала из публичного API Bybit, по возрастанию времени."""
    bars_per_year(interval)
    need = bars_for_days(interval, days)
    if client is None:
        from .exchange import BybitExchange
        client = BybitExchange()          # без ключей: только публичные рыночные данные
    candles = client.candles(symbol, interval, need + 1)
    step = INTERVAL_MIN[interval] * 60_000
    now = int(time.time() * 1000) if now_ms is None else now_ms
    if candles and candles[-1].ts + step > now:   # последняя свеча ещё не закрыта
        candles = candles[:-1]
    candles = candles[-need:]
    if len(candles) <= backtest.WARMUP:
        raise ValueError(f"Bybit вернул {len(candles)} свечей {symbol}: мало для бэктеста "
                         f"(нужно больше {backtest.WARMUP}). Проверьте тикер или уменьшите интервал.")
    return candles


def _metrics(full: BTResult, trades: list[Trade], start_equity: float) -> Metrics:
    gains = sum(t.pnl for t in trades if t.pnl > 0)
    losses = -sum(t.pnl for t in trades if t.pnl < 0)
    streak = worst = 0
    for t in trades:
        streak = streak + 1 if t.pnl <= 0 else 0
        worst = max(worst, streak)
    hold = [(t.exit_ts - t.entry_ts) / 3_600_000 for t in trades]
    return Metrics(
        trades=len(trades), wins=sum(t.pnl > 0 for t in trades), winrate=full.winrate,
        pnl_usdt=start_equity * full.ret_pct / 100, ret_pct=full.ret_pct, max_dd_pct=full.max_dd_pct,
        sharpe=full.sharpe, profit_factor=(gains / losses) if losses else None, avg_r=full.avg_r,
        best_usdt=max((t.pnl for t in trades), default=0.0), worst_usdt=min((t.pnl for t in trades), default=0.0),
        max_loss_streak=worst, avg_hold_h=sum(hold) / len(hold) if hold else 0.0,
        bh_ret_pct=full.bh_ret_pct, bh_dd_pct=full.bh_dd_pct)


def run(candles: list[Candle], symbol: str, interval: str, params: Params = Params(),
        variants: list[str] | None = None) -> Report:
    """Сигналы считаются один раз, затем каждый вариант — отдельный виртуальный счёт."""
    names = variants or list(VARIANTS)
    unknown = [n for n in names if n not in VARIANTS]
    if unknown:
        raise ValueError(f"Неизвестный вариант: {', '.join(unknown)}. Есть: {', '.join(VARIANTS)}")
    bpy = bars_per_year(interval)
    cache: dict[str, list[backtest.Frame]] = {}
    out = []
    for name in names:
        source, regimes, title = VARIANTS[name]
        if source not in cache:
            cache[source] = _frames(source, candles, symbol)
        frames = cache[source]
        journal: list[Trade] = []
        full, first, second = backtest.simulate(
            frames, params.risk_pct, params.max_pos_pct, params.fee_bps, params.slip_bps, bpy,
            regimes=regimes, journal=journal)
        out.append(VariantResult(name, title, _metrics(full, journal, params.start_equity), first, second, journal))
    frames = next(iter(cache.values()))
    return Report(symbol, interval, len(candles), frames[0].bar.ts, frames[-1].bar.ts, params, out)


def summary(rep: Report) -> str:
    """Короткий текст для Telegram/консоли (без HTML)."""
    p = rep.params
    tf = f"{rep.interval} мин" if rep.interval.isdigit() else rep.interval
    days = (rep.end_ts - rep.start_ts) / 86_400_000
    lines = [f"📊 Бэктест {rep.symbol} · {tf} · {days:.0f} дн. ({_iso(rep.start_ts)} — {_iso(rep.end_ts)} UTC)",
             f"Счёт {p.start_equity:g} USDT, риск {p.risk_pct:g}% на сделку, позиция ≤{p.max_pos_pct:g}%, "
             f"комиссия {p.fee_bps:g} + проскальзывание {p.slip_bps:g} б.п. на сторону, без фандинга."]
    for v in rep.variants:
        m = v.metrics
        pf = f"{m.profit_factor:.2f}" if m.profit_factor is not None else "—"
        lines += ["", f"▸ {v.title}",
                  f"P&L {m.pnl_usdt:+.2f} USDT ({m.ret_pct:+.2f}%) · просадка {m.max_dd_pct:.2f}% · "
                  f"Sharpe {m.sharpe:.2f}",
                  f"Сделок {m.trades}, винрейт {m.winrate:.0%}, средн. {m.avg_r:+.2f}R, PF {pf}, "
                  f"убытков подряд до {m.max_loss_streak}",
                  f"Половины истории: {v.first_half.ret_pct:+.2f}% и {v.second_half.ret_pct:+.2f}%"]
    bh = rep.variants[0].metrics
    lines += ["", f"Купи и держи: {bh.bh_ret_pct:+.1f}% (просадка {bh.bh_dd_pct:.1f}%)",
              "Подробности по каждой сделке — в CSV, полный отчёт — в JSON.",
              "Только симуляция на прошлых данных, торговые настройки не менялись. "
              "Прошлые результаты не гарантируют будущих."]
    return "\n".join(lines)


def trades_csv(rep: Report) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["variant", "side", "strategy", "regime", "entry_time_utc", "exit_time_utc",
                "entry", "exit", "qty", "pnl_usdt", "r"])
    for v in rep.variants:
        for t in v.trades:
            w.writerow([v.name, t.side, t.strategy, REGIMES_RU.get(t.regime, t.regime), _iso(t.entry_ts),
                        _iso(t.exit_ts), f"{t.entry:.8g}", f"{t.exit:.8g}", f"{t.qty:.8g}", f"{t.pnl:.4f}",
                        f"{t.r:.3f}"])
    return buf.getvalue()


def file_stem(rep: Report) -> str:
    return f"backtest_{rep.symbol}_{rep.interval}_{_iso(rep.end_ts)[:10]}"


def write_files(rep: Report, out_dir: Path) -> list[Path]:
    """Три файла: сводка .txt, сделки .csv, полный отчёт .json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = out_dir / file_stem(rep)
    paths = [stem.with_suffix(".txt"), stem.with_suffix(".csv"), stem.with_suffix(".json")]
    paths[0].write_text(summary(rep) + "\n", encoding="utf-8")
    paths[1].write_text(trades_csv(rep), encoding="utf-8")
    paths[2].write_text(json.dumps(rep.to_json(), ensure_ascii=False, indent=1), encoding="utf-8")
    return paths


def parse_args(args: list[str], default_interval: str = "60") -> tuple[str, str, float]:
    """Аргументы команды бота: СИМВОЛ [интервал] [дней], в любом порядке после символа.
    Интервал пишется с единицей: 15m, 1h, 4h, D. Число без единицы или с «d» — дни: 90 или 90d."""
    symbol = (args[0] if args else "BTCUSDT").upper()
    if not symbol.endswith("USDT"):
        symbol += "USDT"
    interval, days = default_interval, float(DEFAULT_DAYS)
    for a in args[1:]:
        a = a.lower()
        if a.endswith("d") and a[:-1].replace(".", "", 1).isdigit():
            days = float(a[:-1])
        elif a.endswith("h") and a[:-1].isdigit():
            interval = str(int(a[:-1]) * 60)
        elif a.endswith("m") and a[:-1].isdigit():
            interval = a[:-1]
        elif a in ("d", "1d", "day"):
            interval = "D"
        elif a.replace(".", "", 1).isdigit():
            days = float(a)
        else:
            raise ValueError(f"Не понял аргумент «{a}». Пример: /backtest BTCUSDT 1h 180d")
    bars_per_year(interval)
    return symbol, interval, days


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Бэктест стратегии бота на истории Bybit")
    ap.add_argument("symbol", nargs="?", default="BTCUSDT")
    ap.add_argument("--interval", default="60", help="1,3,5,15,30,60,120,240,360,720,D")
    ap.add_argument("--days", type=float, default=DEFAULT_DAYS)
    ap.add_argument("--risk", type=float, default=Params.risk_pct, help="риск на сделку, %% счёта")
    ap.add_argument("--max-pos", type=float, default=Params.max_pos_pct, help="макс. позиция, %% счёта")
    ap.add_argument("--fee-bps", type=float, default=Params.fee_bps)
    ap.add_argument("--slip-bps", type=float, default=Params.slip_bps)
    ap.add_argument("--variants", default=",".join(VARIANTS), help="через запятую: " + ",".join(VARIANTS))
    ap.add_argument("--out", default="reports", help="папка для файлов отчёта")
    a = ap.parse_args(argv)
    symbol = a.symbol.upper()
    candles = fetch_history(symbol, a.interval, a.days)
    rep = run(candles, symbol, a.interval, Params(a.risk, a.max_pos, a.fee_bps, a.slip_bps),
              [v.strip() for v in a.variants.split(",") if v.strip()])
    print(summary(rep))
    for p in write_files(rep, Path(a.out)):
        print("Файл:", p)


if __name__ == "__main__":
    main()
