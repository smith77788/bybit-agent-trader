"""market_api: /api/market/info, /api/stream/status и пуш тикеров через /live-stream (paper, фейковый Bybit)."""
import asyncio
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from test_bybit_ws import FakeBybit, make_ex, serve, ticker_snapshot, until
from test_terminal import header
from tradebot import market_api, webapp
from tradebot.config import Settings
from tradebot.engine import Engine
from tradebot.exchange import PaperExchange
from tradebot.trader_agent import TraderAgent


async def no_book_network(book):
    await asyncio.Event().wait()


def app_with_streams(tmp, url):
    s = Settings(telegram_token="test-local", allowed_user_ids={42, 43}, data_dir=tmp)
    market = make_ex()
    ex = PaperExchange(market, tmp / "paper.json", 1000, s.fee_bps)
    engine = Engine(s, ex)
    app = webapp.build_app(s, engine, TraderAgent(engine), AsyncMock(), "t", book_connect=no_book_network)
    streams = market_api.register_routes(app, s, engine, public_url=url)
    return app, engine, market, streams


async def test_market_info_live_and_auth(tmp_path):
    fake = FakeBybit()

    async def on_sub(ws, topics):
        for t in topics:
            if t.startswith("tickers."):
                await ws.send_json(ticker_snapshot(t[8:], 64000, nextFundingTime="1797000000000",
                                                   openInterest="12345"))
    fake.on_subscribe = on_sub
    runner, url = await serve(fake)
    app, engine, market, streams = app_with_streams(tmp_path, url)
    try:
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/api/market/info?symbol=BTCUSDT")).status == 403
            assert (await c.get("/api/market/info?symbol=BTC", headers=header())).status == 400
            assert market.stream is streams.public and market.private is None   # paper: без приватного потока
            first = await (await c.get("/api/market/info?symbol=BTCUSDT", headers=header())).json()
            assert first["live"] is False and first["ticker"]["last"] == "42"         # REST, затем подписка
            assert first["instrument"]["max_mkt_qty"] == 10 and first["instrument"]["tick"] == 0.1
            assert first["funding_history"][-1]["rate"] == 0.0002
            assert first["open_interest"][-1]["oi"] == 5.0 and first["long_short"][0]["buy"] == 0.6
            await until(lambda: streams.public.price("BTCUSDT") == 64000)
            await asyncio.sleep(1.1)                                                  # кэш тикера 1 с
            live = await (await c.get("/api/market/info?symbol=BTCUSDT", headers=header())).json()
            assert live["live"] is True and live["ticker"]["last"] == "64000"
            assert live["ticker"]["spread_bps"] > 0 and live["ticker"]["oi"] == "12345"
            assert engine.ex.last_price("BTCUSDT") == 64000.0                         # paper берёт живую цену
            st = await (await c.get("/api/stream/status", headers=header())).json()
            assert st["public"]["connected"] is True and st["private"] is None

            # пуш в Mini App
            origin = str(c.make_url("/")).rstrip("/")
            ws = await c.ws_connect("/live-stream", headers={"Origin": origin})
            await ws.send_json({"init": header()["X-Init-Data"], "symbols": ["BTCUSDT", "ETHUSDT"],
                                "interval": "5"})
            got = {}
            while set(got) != {"BTCUSDT", "ETHUSDT"}:
                msg = await ws.receive_json(timeout=5)
                if msg["type"] == "tickers":
                    got.update(msg["data"])
            assert got["ETHUSDT"]["last"] == "64000"
            assert "kline.5.BTCUSDT" in fake.subs
            await fake.push({"topic": "tickers.ETHUSDT", "type": "delta", "ts": 1,
                             "data": {"symbol": "ETHUSDT", "lastPrice": "3333"}})
            while True:
                msg = await ws.receive_json(timeout=5)
                if msg["type"] == "tickers" and "ETHUSDT" in msg["data"]:
                    assert msg["data"]["ETHUSDT"]["last"] == "3333" and "BTCUSDT" not in msg["data"]
                    break
            await ws.send_json({"symbols": ["SOLUSDT"]})     # команды после выбора не принимаются
            assert (await ws.receive(timeout=2)).data == 1008

            outsider = await c.ws_connect("/live-stream", headers={"Origin": origin})
            await outsider.send_json({"init": header(44)["X-Init-Data"], "symbols": ["BTCUSDT"]})
            assert (await outsider.receive(timeout=2)).data == 1008
    finally:
        await runner.cleanup()
    assert market.stream is None                                                      # остановлен при выключении


async def test_disabled_by_env(tmp_path, monkeypatch):
    monkeypatch.setenv("BYBIT_WS", "0")
    app, engine, market, streams = app_with_streams(tmp_path, "ws://127.0.0.1:9/ws")
    async with TestClient(TestServer(app)) as c:
        st = await (await c.get("/api/stream/status", headers=header())).json()
        assert st == {"enabled": False, "public": None, "private": None}
        assert engine.ex.last_price("BTCUSDT") == 42.0


async def test_real_mode_private_stream_and_key_swap(tmp_path):
    fake = FakeBybit(secret="s1")
    runner, url = await serve(fake)
    s = Settings(telegram_token="test-local", allowed_user_ids={42}, data_dir=tmp_path, mode="testnet",
                 bybit_key="k1", bybit_secret="s1")
    ex = make_ex()
    engine = Engine(s, ex)
    streams = market_api.Streams(s, engine, url, url)
    try:
        await asyncio.to_thread(streams.start)
        assert ex.private is not None and ex.stream is streams.public
        await until(ex.private.healthy)
        assert fake.auth_ok is True and ex.equity() == 1000
        # новые ключи → новая биржа: потоки переподключаются к ней, старый приватный поток остановлен
        old = ex.private
        ex2 = make_ex()
        await asyncio.to_thread(engine.on_exchange, ex2)
        assert ex2.stream is streams.public and ex2.private is not old and not old.thread.is_alive()
        ex2.private.on_execution({"symbol": "BTCUSDT", "execPrice": "1", "execQty": "2", "side": "Buy"})
        assert engine.j.recent(("execution",), 1)[0][2] == "BTCUSDT"
    finally:
        await asyncio.to_thread(streams.stop)
        await runner.cleanup()
