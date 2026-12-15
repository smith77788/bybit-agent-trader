"""Скорость чтения и понятные ошибки: кэш биржи, замки бумажного счёта, ответы API при сбоях Bybit."""
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pybit.exceptions import FailedRequestError

from test_terminal import header, terminal_app
from tradebot import bot
from tradebot.exchange import (EXCHANGE_BUSY, BybitExchange, PaperExchange, Position,
                               exchange_unreachable)
from tradebot.indicators import Candle


def timeout_error():
    return FailedRequestError("GET tickers", "Bad request. retries exceeded maximum", 400, "00:00:00", None)


def bybit():
    ex = BybitExchange()
    ex.http = Mock()
    ex.http.get_tickers.side_effect = lambda category, symbol=None: {"result": {"list": [
        {"symbol": s, "lastPrice": p} for s, p in (("BTCUSDT", "100"), ("ETHUSDT", "10")) if symbol in (None, s)]}}
    ex.http.get_kline.return_value = {"result": {"list": [[str(60_000 * i), "1", "2", "0.5", "1", "3"]
                                                          for i in range(5, 0, -1)]}}
    return ex


def test_prices_and_candles_are_shared_for_a_few_seconds():
    ex = bybit()
    assert ex.last_price("BTCUSDT") == ex.last_price("BTCUSDT") == 100
    assert ex.http.get_tickers.call_count == 1
    ex.tickers()
    assert ex.last_price("ETHUSDT") == 10           # взято из общего списка тикеров
    assert ex.http.get_tickers.call_count == 2
    assert ex.candles("BTCUSDT", "15", 5) == ex.candles("BTCUSDT", "15", 5)
    assert ex.http.get_kline.call_count == 1
    ex.candles("BTCUSDT", "15", 5, end_ms=10**12)    # история бэктеста — всегда с биржи
    assert ex.http.get_kline.call_count == 2
    ex._memo.clear()
    ex.last_price("BTCUSDT")
    assert ex.http.get_tickers.call_count == 3


def test_concurrent_readers_make_one_request():
    ex = bybit()
    started = threading.Event()

    def slow(category, symbol=None):
        started.set()
        time.sleep(0.2)
        return {"result": {"list": [{"symbol": "BTCUSDT", "lastPrice": "100"}]}}
    ex.http.get_tickers.side_effect = slow
    threads = [threading.Thread(target=ex.last_price, args=("BTCUSDT",)) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert ex.http.get_tickers.call_count == 1


class Market:
    """Котировки, которые проверяют, что бумажный счёт не держит замок во время похода на биржу."""

    def __init__(self):
        self.ex = None
        self.limits = []

    def last_price(self, s):
        assert not self.ex.lock.locked(), "цена запрошена под замком счёта"
        return 100.0

    def candles(self, s, iv, limit):
        assert not self.ex.lock.locked(), "свечи запрошены под замком счёта"
        self.limits.append(limit)
        now = int(time.time() * 1000) // 60_000 * 60_000
        return [Candle(now - 60_000 * i, 100, 101, 99, 100, 1) for i in range(limit, 0, -1)]


def test_paper_reads_prices_without_holding_lock(tmp_path):
    market = Market()
    ex = PaperExchange(market, tmp_path / "p.json", 1000, 0)
    market.ex = ex
    now = int(time.time() * 1000)
    ex.pos["BTCUSDT"] = Position("BTCUSDT", "Buy", 1, 100, 90, 120, opened=now - 3_600_000, entry_fee=0)
    ex.last_check = now - 120_000
    assert ex.positions()[0].unrealized == 0 and ex.equity() == 1000
    assert ex.check_exits() == []
    assert market.limits == [5]                      # 2 минуты с прошлой проверки, а не 500 свечей


def test_unreachable_is_recognised():
    assert exchange_unreachable(timeout_error())
    assert not exchange_unreachable(ValueError("bug"))


async def test_api_serves_last_answer_then_clear_503(aiohttp_client, tmp_path, monkeypatch):
    app, engine, _ = terminal_app(Path(tmp_path))
    client = await aiohttp_client(app)
    assert (await client.get("/api/markets", headers=header())).status == 200
    engine.ex.m.tickers = Mock(side_effect=timeout_error())
    shift = [0.0]
    monkeypatch.setattr("tradebot.webapp.time", SimpleNamespace(
        monotonic=lambda: time.monotonic() + shift[0], time=time.time, strftime=time.strftime))
    shift[0] = 20      # кэш устарел, биржа молчит — показываем прошлые котировки, а не ошибку
    assert (await client.get("/api/markets", headers=header())).status == 200
    shift[0] = 120     # слишком старо — честная понятная ошибка
    r = await client.get("/api/markets", headers=header())
    assert r.status == 503 and (await r.json())["error"] == EXCHANGE_BUSY
    engine.ex.positions = Mock(side_effect=timeout_error())
    r = await client.get("/api/symbols", headers=header())
    assert r.status == 503 and (await r.json())["error"] == EXCHANGE_BUSY
    r = await client.post("/api/favorites", data="{oops", headers={**header(), "Content-Type": "application/json"})
    assert r.status == 400


async def test_manage_does_not_alarm_on_one_timeout(monkeypatch):
    eng = SimpleNamespace(manage=Mock(side_effect=timeout_error()))
    monkeypatch.setattr(bot, "ENG", eng, raising=False)
    monkeypatch.setattr(bot, "S", SimpleNamespace(allowed_user_ids={42}), raising=False)
    monkeypatch.setitem(bot.MANAGE_FAILS, "n", 0)
    monkeypatch.setitem(bot.MANAGE_FAILS, "next_alert", 0.0)
    ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.job_manage(ctx)
    await bot.job_manage(ctx)
    ctx.bot.send_message.assert_not_awaited()
    await bot.job_manage(ctx)                       # третья минута подряд — одно предупреждение
    await bot.job_manage(ctx)
    ctx.bot.send_message.assert_awaited_once()
    assert "не отвечает" in ctx.bot.send_message.call_args.args[1]
