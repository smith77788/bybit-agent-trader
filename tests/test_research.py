"""Проверка независимости контрольного периода и интеграции с Telegram."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_bot import FakeEx, settings, synth
from tradebot import agents, backtest, bot, research
from tradebot.engine import Engine
from tradebot.indicators import Candle

MODEL = research.Assumptions(.5, 20, 5.5, 3, 8760)


def history():
    return [Candle(i * 3600000, 100, 100, 100, 100, 10) for i in range(551)]


def test_holdout_cannot_change_selection(monkeypatch):
    bars = history()

    def strategy(symbol, candles, regime):
        i = candles[-1].ts // 3600000
        kind = ("calm", "nervous", "calm", "ranging")[i % 4]
        return agents.Signal(symbol, "Buy", "test", 100, 99, 101, 102, 1, regime=kind), "", None

    monkeypatch.setattr(agents, "strategist", strategy)
    for i, c in enumerate(bars[backtest.WARMUP:]):
        if i % 2 == 0:
            c.high = 103
        else:
            c.low = 98
    good = research.run(bars, "X", "60", MODEL, 10)
    for c in bars[-100:]:
        c.high, c.low = 100, 98
    bad = research.run(bars, "X", "60", MODEL, 10)
    assert len(good["trials"]) == 7
    assert good["selected"] == bad["selected"] == ("calm",)
    assert good["trials"] == bad["trials"]
    assert good["history_sha256"] != bad["history_sha256"]
    assert good["check"]["trades"] == bad["check"]["trades"] == 50
    assert good["check"]["ret_pct"] > good["stress"]["ret_pct"] > 0 > bad["check"]["ret_pct"]
    assert "не пройдена" in bad["summary"]


def test_no_signals_no_candidate():
    report = research.run(history(), "X", "60", MODEL, 10)
    assert report["selected"] is None and "stress" not in report
    assert report["baseline"]["trades"] == 0
    assert "Нет кандидата" in report["summary"]


def test_minimum_sample_and_drawdown_limit():
    def metric(trades, dd):
        return backtest.BTResult(trades, 1, 1, 5, dd, 1, 0, 0, 1)
    ok = metric(10, 1)
    assert not research.Candidate(research.BASE, ok, metric(4, 1)).eligible(10)
    assert not research.Candidate(research.BASE, metric(6, 10), ok).eligible(10)
    assert research.Candidate(research.BASE, ok, ok).eligible(10)


def test_bad_history_rejected():
    bars = history()
    with pytest.raises(ValueError, match="минимум"):
        research.run(bars[:-1], "X", "60", MODEL, 10)
    with pytest.raises(ValueError, match="пропуски"):
        backtest.prepare(bars[:350] + bars[351:], "X")
    bars[-1].close = float("nan")
    with pytest.raises(ValueError, match="цены"):
        backtest.prepare(bars, "X")


async def test_lab_command_offline_and_persists(settings, monkeypatch):
    bars = synth(n=600)
    # Bybit также возвращает текущую незакрытую свечу.
    bars.append(Candle(bars[-1].ts + 3600000, 0, 0, 0, 0, 0))
    market = FakeEx(bars)
    settings.allowed_user_ids = {42}
    settings.interval = "60"
    engine = Engine(settings, market)
    monkeypatch.setattr(bot, "S", settings, raising=False)
    monkeypatch.setattr(bot, "ENG", engine, raising=False)
    msg = SimpleNamespace(reply_text=AsyncMock())
    u = SimpleNamespace(effective_user=SimpleNamespace(id=42), message=msg, effective_message=msg)
    await bot.cmd_lab(u, SimpleNamespace(args=["btcusdt"]))
    summary = msg.reply_text.call_args.args[0]
    assert "BTCUSDT" in summary and "7 вариантов" in summary
    row, = engine.j.recent(("research",))
    saved = json.loads(row[3])
    assert saved["bars"] == 600 and saved["last_ts"] == bars[-2].ts
    assert saved["summary"] == summary
    assert not market.orders and not engine.j.get("autotrade")
    await bot.cmd_exam(u, SimpleNamespace(args=["btcusdt"]))
    assert "Экзамен BTCUSDT" in msg.reply_text.call_args.args[0]
    monkeypatch.setattr(bot, "ENG", Engine(settings, FakeEx([])))
    await bot.cmd_lab(u, SimpleNamespace(args=["last"]))
    assert msg.reply_text.call_args.args[0] == summary
