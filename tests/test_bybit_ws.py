"""WebSocket Bybit V5 (bybit_ws) и живые данные в exchange.BybitExchange — против локального фейкового сервера Bybit."""
import asyncio
import hashlib
import hmac
import json
import math
import time
from pathlib import Path

import pytest
from aiohttp import web

from tradebot import bybit_ws
from tradebot.exchange import BybitExchange, Instrument, PaperExchange, instrument_from
from tradebot.indicators import Candle


class FakeBybit:
    """Минимальный сервер протокола Bybit V5 WS: ping/pong, subscribe с req_id, auth, push по командам теста."""

    def __init__(self, secret="sec", bad_symbols=()):
        self.secret = secret
        self.bad = set(bad_symbols)
        self.sockets = []
        self.subs = []
        self.auth_ok = None
        self.on_subscribe = None   # async fn(ws, topics)

    async def handler(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        async for msg in ws:
            d = json.loads(msg.data)
            op = d.get("op")
            if op == "ping":
                await ws.send_json({"op": "pong", "success": True, "ret_msg": "pong"})
            elif op == "auth":
                key, expires, sig = d["args"]
                good = hmac.new(self.secret.encode(), f"GET/realtime{expires}".encode(), hashlib.sha256).hexdigest()
                self.auth_ok = sig == good and expires > time.time() * 1000
                await ws.send_json({"op": "auth", "success": self.auth_ok, "ret_msg": "" if self.auth_ok else "bad"})
            elif op == "subscribe":
                topics = d["args"]
                self.subs.extend(topics)
                bad = any(t.split(".")[-1] in self.bad for t in topics)
                await ws.send_json({"op": "subscribe", "req_id": d.get("req_id"), "success": not bad,
                                    "ret_msg": "handler not found" if bad else ""})
                if not bad and self.on_subscribe:
                    await self.on_subscribe(ws, topics)
        return ws

    async def push(self, payload):
        for ws in list(self.sockets):
            if not ws.closed:
                await ws.send_json(payload)

    async def drop(self):
        for ws in list(self.sockets):
            await ws.close()
        self.sockets.clear()


async def serve(fake):
    app = web.Application()
    app.router.add_get("/ws", fake.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"ws://127.0.0.1:{port}/ws"


async def until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    raise AssertionError("условие не выполнилось")


def ticker_snapshot(sym, price, **extra):
    data = {"symbol": sym, "lastPrice": str(price), "markPrice": str(price), "fundingRate": "0.0001",
            "bid1Price": str(price - 0.5), "ask1Price": str(price + 0.5), **extra}
    return {"topic": f"tickers.{sym}", "type": "snapshot", "ts": int(time.time() * 1000), "data": data}


async def test_public_stream_snapshot_delta_reject_and_reconnect():
    fake = FakeBybit(bad_symbols={"NOPEUSDT"})

    async def on_sub(ws, topics):
        for t in topics:
            if t.startswith("tickers."):
                await ws.send_json(ticker_snapshot(t[8:], 100))
    fake.on_subscribe = on_sub
    runner, url = await serve(fake)
    st = bybit_ws.PublicStream(url=url)
    st.start()
    try:
        await until(st.healthy)
        assert st.price("BTCUSDT") is None          # ещё не подписан
        st.watch("BTCUSDT", kline="15")
        st.watch("NOPEUSDT")
        await until(lambda: st.price("BTCUSDT") == 100.0)
        assert "kline.15.BTCUSDT" in fake.subs
        await until(lambda: "tickers.NOPEUSDT" in st.rejected)
        assert "tickers.NOPEUSDT" not in st.wanted
        # дельта меняет только присланные поля; пустые строки не затирают значения
        await fake.push({"topic": "tickers.BTCUSDT", "type": "delta", "ts": 1,
                         "data": {"symbol": "BTCUSDT", "lastPrice": "101.5", "fundingRate": ""}})
        await until(lambda: st.price("BTCUSDT") == 101.5)
        t = st.ticker("BTCUSDT")
        assert t["markPrice"] == "100" and t["fundingRate"] == "0.0001"
        # дельта по символу без снапшота игнорируется
        await fake.push({"topic": "tickers.ETHUSDT", "type": "delta", "ts": 1,
                         "data": {"symbol": "ETHUSDT", "lastPrice": "5"}})
        await fake.push({"topic": "kline.15.BTCUSDT", "type": "snapshot", "ts": 1,
                         "data": [{"start": 1, "open": "1", "high": "2", "low": "0.5", "close": "1.5",
                                   "volume": "10", "confirm": False}]})
        await until(lambda: st.kline("BTCUSDT", "15") is not None)
        assert st.ticker("ETHUSDT") is None
        # разрыв: кэш очищается, после переподключения подписки восстанавливаются сами
        n = st.connects
        await fake.drop()
        await until(lambda: st.connects > n and st.healthy(), timeout=8)
        await until(lambda: st.price("BTCUSDT") == 100.0, timeout=5)
        assert fake.subs.count("tickers.BTCUSDT") == 2
    finally:
        await asyncio.to_thread(st.stop)
        await runner.cleanup()


async def test_public_stream_is_stale_without_frames(monkeypatch):
    st = bybit_ws.PublicStream(url="ws://unused")
    st.connected = True
    st.last_frame = time.monotonic()
    st.apply(ticker_snapshot("BTCUSDT", 50))
    assert st.price("BTCUSDT") == 50
    st.last_frame = time.monotonic() - bybit_ws.STALE_S - 1
    assert st.price("BTCUSDT") is None              # молчащее соединение не выдаёт старые цены за свежие


class FakeHTTP:
    def __init__(self):
        self.calls = []

    def get_tickers(self, **kw):
        self.calls.append(("tickers", kw))
        sym = kw.get("symbol", "BTCUSDT")
        return {"retCode": 0, "result": {"list": [{"symbol": sym, "lastPrice": "42", "fundingRate": "0.0003",
                                                   "turnover24h": "1"}]}}

    def get_instruments_info(self, **kw):
        self.calls.append(("instruments", kw))
        row = {"symbol": kw.get("symbol", "BTCUSDT"), "status": "Trading",
               "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001", "maxOrderQty": "100",
                                 "maxMktOrderQty": "10", "minNotionalValue": "5"},
               "priceFilter": {"tickSize": "0.1", "minPrice": "0.1", "maxPrice": "199999"},
               "leverageFilter": {"maxLeverage": "100"}}
        if "symbol" in kw:
            return {"retCode": 0, "result": {"list": [row]}}
        page = 2 if kw.get("cursor") else 1
        return {"retCode": 0, "result": {"list": [dict(row, symbol=f"P{page}USDT")],
                                         "nextPageCursor": "" if page == 2 else "c2"}}

    def get_funding_rate_history(self, **kw):
        return {"retCode": 0, "result": {"list": [{"fundingRate": "0.0002", "fundingRateTimestamp": "2000"},
                                                  {"fundingRate": "0.0001", "fundingRateTimestamp": "1000"}]}}

    def get_open_interest(self, **kw):
        return {"retCode": 0, "result": {"list": [{"openInterest": "5", "timestamp": "2"},
                                                  {"openInterest": "4", "timestamp": "1"}]}}

    def get_long_short_ratio(self, **kw):
        return {"retCode": 0, "result": {"list": [{"buyRatio": "0.6", "sellRatio": "0.4", "timestamp": "1"}]}}

    def get_public_trade_history(self, **kw):
        return {"retCode": 0, "result": {"list": [{"time": "5", "price": "10", "size": "1", "side": "Buy"}]}}

    def get_fee_rates(self, **kw):
        return {"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "takerFeeRate": "0.00055",
                                                   "makerFeeRate": "0.0002"}]}}

    def get_positions(self, **kw):
        self.calls.append(("positions", kw))
        return {"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "side": "Buy", "size": "0.5",
                                                   "avgPrice": "100", "stopLoss": "90", "takeProfit": "0",
                                                   "unrealisedPnl": "1"}]}}

    def get_open_orders(self, **kw):
        self.calls.append(("orders", kw))
        return {"retCode": 0, "result": {"list": [{"orderId": "o1", "symbol": "BTCUSDT", "orderStatus": "New"}]}}

    def get_wallet_balance(self, **kw):
        self.calls.append(("wallet", kw))
        return {"retCode": 0, "result": {"list": [{"accountType": "UNIFIED", "totalEquity": "1000",
                                                   "totalAvailableBalance": "800"}]}}


def make_ex():
    ex = BybitExchange.__new__(BybitExchange)
    ex.testnet = False
    ex.http = FakeHTTP()
    ex._instruments = {}
    ex._all_instruments = None
    import threading
    ex._kline_lock = threading.Lock()
    ex._kline_retry_at = 0.0
    ex.stream = ex.private = None
    return ex


def test_last_price_prefers_live_ticker_and_falls_back_to_rest():
    ex = make_ex()
    st = bybit_ws.PublicStream(url="ws://unused")
    ex.attach_streams(st)
    assert ex.last_price("BTCUSDT") == 42.0           # поток не жив → REST, символ поставлен в подписку
    assert "tickers.BTCUSDT" in st.wanted
    st.connected, st.last_frame = True, time.monotonic()
    st.apply(ticker_snapshot("BTCUSDT", 43210))
    n = len(ex.http.calls)
    assert ex.last_price("BTCUSDT") == 43210.0
    assert ex.funding_rate("BTCUSDT") == 0.0001
    assert ex.ticker("BTCUSDT")["source"] == "ws"
    assert len(ex.http.calls) == n                    # ни одного HTTP-запроса


def test_instrument_filters_ttl_and_qty_clamp(monkeypatch):
    ex = make_ex()
    inst = ex.instrument("BTCUSDT")
    assert (inst.max_qty, inst.max_mkt_qty, inst.max_leverage, inst.max_price) == (100, 10, 100, 199999)
    assert inst.round_qty(25.0) == 10.0               # рыночный ордер не больше maxMktOrderQty
    assert inst.round_qty(25.0, market=False) == 25.0
    assert inst.round_qty(0.0019) == 0.001
    ex.instrument("BTCUSDT")
    assert sum(c[0] == "instruments" for c in ex.http.calls) == 1
    import tradebot.exchange as exm
    monkeypatch.setattr(exm, "INSTRUMENT_TTL", -1)
    ex.instrument("BTCUSDT")
    assert sum(c[0] == "instruments" for c in ex.http.calls) == 2
    # старое создание Instrument позиционно — без лимитов
    old = Instrument("X", 0.001, 0.001, 0.01, 5)
    assert old.round_qty(1e9) > 1e8 and math.isinf(old.max_mkt_qty)


def test_instruments_all_pages_and_analytics():
    ex = make_ex()
    rows = ex.instruments_all()
    assert [r["symbol"] for r in rows] == ["P1USDT", "P2USDT"]
    assert ex.instrument("P2USDT").tick == 0.1        # из кэша страницы, без нового запроса
    assert ex.funding_history("BTCUSDT") == [{"ts": 1000, "rate": 0.0001}, {"ts": 2000, "rate": 0.0002}]
    assert [r["oi"] for r in ex.open_interest("BTCUSDT")] == [4.0, 5.0]
    assert ex.long_short_ratio("BTCUSDT") == [{"ts": 1, "buy": 0.6, "sell": 0.4}]
    assert ex.recent_trades("BTCUSDT")[0]["side"] == "Buy"
    assert ex.fee_rates("BTCUSDT") == {"taker": 0.00055, "maker": 0.0002, "symbol": "BTCUSDT"}


def test_instrument_from_without_optional_filters():
    inst = instrument_from({"symbol": "A", "lotSizeFilter": {"qtyStep": "1", "minOrderQty": "1"},
                            "priceFilter": {"tickSize": "0.01"}})
    assert inst.min_notional == 5.0 and math.isinf(inst.max_mkt_qty)


async def test_private_stream_auth_seed_buffer_and_updates():
    fake = FakeBybit(secret="sec")

    async def on_sub(ws, topics):
        # приходит до окончания засева: должно примениться ПОСЛЕ снимка REST
        await ws.send_json({"topic": "position.linear", "data": [
            {"category": "linear", "symbol": "ETHUSDT", "side": "Sell", "size": "2", "entryPrice": "3000",
             "stopLoss": "3100", "takeProfit": "", "unrealisedPnl": "-5"}]})
    fake.on_subscribe = on_sub
    runner, url = await serve(fake)
    ex = make_ex()
    seeded = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_seed():
        time.sleep(0.3)
        loop.call_soon_threadsafe(seeded.set)
        return ex.stream_seed()
    fills = []
    pv = bybit_ws.PrivateStream("key", "sec", url=url, seed=slow_seed, on_execution=fills.append)
    ex.attach_streams(None, pv)
    pv.start()
    try:
        await until(pv.healthy)
        assert fake.auth_ok is True
        assert set(fake.subs) == set(bybit_ws.PrivateStream.TOPICS)
        n = len(ex.http.calls)
        syms = {p.symbol: p for p in ex.positions()}
        assert set(syms) == {"BTCUSDT", "ETHUSDT"}
        assert syms["ETHUSDT"].entry == 3000 and syms["ETHUSDT"].side == "Sell"
        assert ex.equity() == 1000 and ex.available_balance() == 800
        assert [o["orderId"] for o in ex.open_orders()] == ["o1"]
        assert len(ex.http.calls) == n                 # всё из потока
        await fake.push({"topic": "position.linear", "data": [{"category": "linear", "symbol": "BTCUSDT",
                                                               "side": "", "size": "0"}]})
        await fake.push({"topic": "order.linear", "data": [{"category": "linear", "orderId": "o1",
                                                            "orderStatus": "Filled"}]})
        await fake.push({"topic": "wallet", "data": [{"accountType": "UNIFIED", "totalEquity": "990",
                                                      "totalAvailableBalance": "700"}]})
        await fake.push({"topic": "execution.linear", "data": [{"category": "linear", "symbol": "BTCUSDT",
                                                                "execPrice": "101", "execQty": "0.5"}]})
        await until(lambda: ex.equity() == 990)
        assert [p.symbol for p in ex.positions()] == ["ETHUSDT"]
        assert ex.open_orders() == []
        await until(lambda: len(fills) == 1)
        assert ex.executions()[0]["execPrice"] == "101"
    finally:
        await asyncio.to_thread(pv.stop)
        await runner.cleanup()


async def test_private_stream_bad_auth_keeps_rest():
    fake = FakeBybit(secret="other")
    runner, url = await serve(fake)
    ex = make_ex()
    pv = bybit_ws.PrivateStream("key", "sec", url=url, seed=ex.stream_seed)
    ex.attach_streams(None, pv)
    pv.start()
    try:
        await until(lambda: fake.auth_ok is False)
        await asyncio.sleep(0.1)
        assert not pv.healthy() and "PermissionError" in pv.last_error
        assert ex.equity() == 1000                     # REST как раньше
        assert ("wallet", {"accountType": "UNIFIED"}) in ex.http.calls
    finally:
        await asyncio.to_thread(pv.stop)
        await runner.cleanup()


class CandleMarket:
    def __init__(self):
        self.limits = []

    def candles(self, symbol, interval, limit=400, end_ms=None):
        self.limits.append(limit)
        return []

    def last_price(self, s):
        return 100.0


def test_paper_check_exits_requests_only_needed_minutes(tmp_path: Path):
    m = CandleMarket()
    ex = PaperExchange(m, tmp_path / "p.json", 1000, 5)
    ex.market_order("BTCUSDT", "Buy", 0.1, 90, 120, "a")
    ex.last_check = int(time.time() * 1000) - 5 * 60_000
    ex.check_exits()
    assert m.limits == [8]                             # 5 минут + запас, а не 500
    ex.check_exits()
    assert m.limits[-1] == 3
