"""Бэктест с отчётом: загрузка истории через фальшивый клиент, метрики, файлы, разбор аргументов."""
import csv
import io
import json

import pytest

from test_bot import settings, synth  # noqa: F401  (settings — фикстура)
from tradebot import backtest, bt_report


class FakeClient:
    def __init__(self, candles):
        self.c, self.calls = candles, []

    def candles(self, symbol, interval, limit):
        self.calls.append((symbol, interval, limit))
        return self.c[-limit:]


def test_fetch_drops_unclosed_and_limits_period():
    bars = synth(1200, drift=0.0005, seed=3)
    now = bars[-1].ts + 10 * 60_000              # последняя свеча открыта 10 минут назад
    cli = FakeClient(bars)
    got = bt_report.fetch_history("BTCUSDT", "60", 30, client=cli, now_ms=now)
    assert cli.calls == [("BTCUSDT", "60", 30 * 24 + backtest.WARMUP + 1)]
    assert got[-1].ts == bars[-2].ts and len(got) == 30 * 24 + backtest.WARMUP


def test_fetch_rejects_short_history_and_long_period():
    with pytest.raises(ValueError, match="мало"):
        bt_report.fetch_history("NEWUSDT", "60", 30, client=FakeClient(synth(100)), now_ms=10**15)
    with pytest.raises(ValueError, match="Слишком длинный"):
        bt_report.fetch_history("BTCUSDT", "1", 365, client=FakeClient([]))
    with pytest.raises(ValueError, match="интервал"):
        bt_report.fetch_history("BTCUSDT", "7", 30, client=FakeClient([]))


@pytest.fixture(scope="module")
def report():
    return bt_report.run(synth(1500, drift=0.0008, seed=7), "XUSDT", "60")


def test_report_matches_engine_backtest(report):
    """Вариант «все режимы» — ровно тот же прогон, что /exam."""
    full, _, _ = backtest.run(synth(1500, drift=0.0008, seed=7), "XUSDT")
    m = report.variants[0].metrics
    assert report.variants[0].name == "all"
    assert (m.trades, m.ret_pct, m.max_dd_pct) == (full.trades, full.ret_pct, full.max_dd_pct)


def test_journal_reconciles_with_equity(report):
    for v in report.variants:
        m = v.metrics
        assert m.trades == len(v.trades)
        assert sum(t.pnl for t in v.trades) == pytest.approx(m.pnl_usdt, abs=1e-6)
        assert m.wins == sum(t.pnl > 0 for t in v.trades)
        for t in v.trades:
            assert t.exit_ts >= t.entry_ts and t.side in ("Buy", "Sell")
            if v.name == "trend":
                assert t.regime in ("calm", "nervous")
            if v.name == "range":
                assert t.regime == "ranging"
    assert report.variants[0].metrics.trades > 0


def test_files_and_summary(report, tmp_path):
    paths = bt_report.write_files(report, tmp_path)
    assert [p.suffix for p in paths] == [".txt", ".csv", ".json"]
    text = paths[0].read_text(encoding="utf-8")
    assert "Бэктест XUSDT" in text and "винрейт" in text and "Sharpe" in text
    rows = list(csv.DictReader(io.StringIO(paths[1].read_text(encoding="utf-8"))))
    assert len(rows) == sum(len(v.trades) for v in report.variants)
    data = json.loads(paths[2].read_text(encoding="utf-8"))
    assert data["symbol"] == "XUSDT" and [v["name"] for v in data["variants"]] == list(bt_report.VARIANTS)


def test_unknown_variant():
    with pytest.raises(ValueError, match="Неизвестный"):
        bt_report.run(synth(400), "X", "60", variants=["magic"])


@pytest.mark.parametrize("args,want", [
    ([], ("BTCUSDT", "60", 180.0)),
    (["eth"], ("ETHUSDT", "60", 180.0)),
    (["SOLUSDT", "4h", "90d"], ("SOLUSDT", "240", 90.0)),
    (["BTCUSDT", "15m", "30"], ("BTCUSDT", "15", 30.0)),
    (["BTCUSDT", "D", "365"], ("BTCUSDT", "D", 365.0)),
])
def test_parse_args(args, want):
    assert bt_report.parse_args(args) == want


@pytest.mark.parametrize("args", [["BTCUSDT", "5h"], ["BTCUSDT", "foo"]])
def test_parse_args_rejects(args):
    with pytest.raises(ValueError):
        bt_report.parse_args(args)


async def test_backtest_command_sends_summary_and_files(settings, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from test_bot import FakeEx
    from tradebot import bot
    from tradebot.engine import Engine
    from tradebot.indicators import Candle

    bars = synth(n=900)
    bars.append(Candle(bars[-1].ts + 3600000, 0, 0, 0, 0, 0))   # незакрытая свеча, как у Bybit
    market = FakeEx(bars)
    settings.allowed_user_ids = {42}
    settings.interval = "60"
    monkeypatch.setattr(bot, "S", settings, raising=False)
    monkeypatch.setattr(bot, "ENG", Engine(settings, market), raising=False)
    msg = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    u = SimpleNamespace(effective_user=SimpleNamespace(id=42), message=msg, effective_message=msg)
    await bot.cmd_backtest(u, SimpleNamespace(args=["btc", "1h", "20d"]))
    text = msg.reply_text.call_args.args[0]
    assert "Бэктест BTCUSDT" in text and "все режимы" in text and "Библиотека: авто-выбор" in text
    names = [c.kwargs["filename"] for c in msg.reply_document.call_args_list]
    assert [n.rsplit(".", 1)[1] for n in names] == ["csv", "json"]
    data = json.loads(msg.reply_document.call_args_list[1].args[0])
    assert data["bars"] == 20 * 24 + backtest.WARMUP and not market.orders
    await bot.cmd_backtest(u, SimpleNamespace(args=["btc", "5h"]))
    assert "Пример: /backtest" in msg.reply_text.call_args.args[0]


def test_library_variants_use_library_strategies(report):
    by = {v.name: v for v in report.variants}
    lib = {"trend_following", "mean_reversion", "breakout"}
    assert {t.strategy for t in by["auto"].trades} <= lib
    for name in lib:
        assert {t.strategy for t in by[name].trades} <= {name}
    assert not {t.strategy for t in by["all"].trades} & lib
