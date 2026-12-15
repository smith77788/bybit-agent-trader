from __future__ import annotations

import asyncio
import hashlib
import hmac
from decimal import Decimal as D

import orjson
import pytest
from aiohttp import web

from omniquant.core.errors import OrderRejectedError, RateLimitedError, UnknownOrderStateError
from omniquant.core.exchange.bybit import codec
from omniquant.core.exchange.bybit.gateway import BybitGateway
from omniquant.core.exchange.bybit.rest import BybitRest
from omniquant.core.exchange.gateway import ExecutionEvents
from omniquant.core.exchange.instruments import InstrumentRegistry, normalise_perp_base
from omniquant.core.market_data.multiplexer import WsConnection
from omniquant.core.market_data.rate_limiter import PriorityRateLimiter, TokenBucket
from omniquant.core.market_data.time_sync import LatencyTracker
from omniquant.core.types import Category, OrderRequest, OrderStatus, OrderType, Purpose, Side, TimeInForce

KEY, SECRET = "k3y", "s3cr3t"

SPOT_INFO = {"symbol": "ETHUSDT", "baseCoin": "ETH", "quoteCoin": "USDT", "status": "Trading",
             "lotSizeFilter": {"basePrecision": "0.00001", "quotePrecision": "0.0000001", "minOrderQty": "0.00048",
                               "maxOrderQty": "8000", "minOrderAmt": "1", "maxOrderAmt": "2000000"},
             "priceFilter": {"tickSize": "0.01"}}
PERP_INFO = {"symbol": "1000PEPEUSDT", "baseCoin": "1000PEPE", "quoteCoin": "USDT", "status": "Trading",
             "contractType": "LinearPerpetual", "fundingInterval": 240,
             "lotSizeFilter": {"qtyStep": "100", "minOrderQty": "100", "maxOrderQty": "50000000",
                               "maxMktOrderQty": "10000000", "minNotionalValue": "5"},
             "priceFilter": {"tickSize": "0.0000001"}, "leverageFilter": {"maxLeverage": "25"}}


def make_app(calls: list, behaviour: dict) -> web.Application:
    async def handler(request: web.Request) -> web.Response:
        body = await request.text()
        payload = request.query_string if request.method == "GET" else body
        if "X-BAPI-SIGN" in request.headers:
            ts, rw = request.headers["X-BAPI-TIMESTAMP"], request.headers["X-BAPI-RECV-WINDOW"]
            expect = hmac.new(SECRET.encode(), f"{ts}{KEY}{rw}{payload}".encode(), hashlib.sha256).hexdigest()
            assert request.headers["X-BAPI-SIGN"] == expect
        calls.append((request.method, request.path, dict(request.query), orjson.loads(body) if body else None))
        mode = behaviour.get(request.path, "ok")
        if mode == "slow":
            await asyncio.sleep(1.0)
        if mode == "notfound":
            return web.json_response({"retCode": 110001, "retMsg": "order not exists", "result": {}})
        if mode == "ratelimit":
            return web.json_response({"retCode": 10006, "retMsg": "Too many visits!", "result": {}},
                                     headers={"X-Bapi-Limit-Reset-Timestamp": "0"})
        if request.path == "/v5/market/time":
            return web.json_response({"retCode": 0, "result": {}, "time": 1_700_000_000_123})
        if request.path == "/v5/market/instruments-info":
            row = SPOT_INFO if request.query["category"] == "spot" else PERP_INFO
            return web.json_response({"retCode": 0, "result": {"list": [row], "nextPageCursor": ""}})
        if request.path == "/v5/order/create":
            return web.json_response({"retCode": 0, "result": {"orderId": "abc",
                                                               "orderLinkId": orjson.loads(body)["orderLinkId"]}})
        if request.path in ("/v5/order/realtime", "/v5/order/history"):
            if mode == "empty":
                return web.json_response({"retCode": 0, "result": {"list": []}})
            return web.json_response({"retCode": 0, "result": {"list": [{
                "orderLinkId": request.query["orderLinkId"], "symbol": "ETHUSDT", "side": "Buy", "qty": "1",
                "orderStatus": "Filled", "cumExecQty": "1", "avgPrice": "3000", "orderId": "abc",
                "price": "3000", "cumFeeDetail": {"ETH": "0.001"}}]}})
        if request.path == "/v5/account/wallet-balance":
            return web.json_response({"retCode": 0, "result": {"list": [{
                "totalEquity": "1000.5", "totalAvailableBalance": "800", "accountIMRate": "0.1",
                "accountMMRate": "0.02", "coin": [{"coin": "USDT", "walletBalance": "900", "borrowAmount": "0"},
                                                  {"coin": "ETH", "walletBalance": "0.5", "borrowAmount": "0.1"}]}]}})
        return web.json_response({"retCode": 0, "result": {}})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    return app


async def make_gateway(aiohttp_server, behaviour=None, timeout_s=5.0):
    calls: list = []
    server = await aiohttp_server(make_app(calls, behaviour or {}))
    rest = BybitRest(KEY, SECRET, testnet=True, recv_window_ms=5000,
                     limiter=PriorityRateLimiter(TokenBucket(1000, 1000)), latency=LatencyTracker(),
                     timeout_s=timeout_s, base_url=str(server.make_url("")).rstrip("/"))
    reg = InstrumentRegistry()
    gw = BybitGateway(rest, ExecutionEvents(), reg, testnet=True)
    return gw, rest, reg, calls


def req(category=Category.SPOT, order_type=OrderType.LIMIT, price=D("3000.50"), purpose=Purpose.ENTRY):
    return OrderRequest("fdabc_1E_0", category, "ETHUSDT", Side.BUY, order_type, D("0.12300"), purpose, price,
                        TimeInForce.POST_ONLY)


async def test_signed_order_create_payload(aiohttp_server):
    gw, rest, _, calls = await make_gateway(aiohttp_server)
    st = await gw.place_order(req())
    assert st.status is OrderStatus.NEW and st.exchange_order_id == "abc"
    method, path, _, body = calls[-1]
    assert (method, path) == ("POST", "/v5/order/create")
    assert body == {"category": "spot", "symbol": "ETHUSDT", "side": "Buy", "orderType": "Limit", "qty": "0.123",
                    "orderLinkId": "fdabc_1E_0", "price": "3000.5", "timeInForce": "PostOnly", "isLeverage": 0}
    await gw.place_order(OrderRequest("fdabc_2U_0", Category.SPOT, "ETHUSDT", Side.BUY, OrderType.MARKET, D("1"),
                                      Purpose.UNWIND))
    assert calls[-1][3]["marketUnit"] == "baseCoin"
    await gw.place_order(OrderRequest("fdabc_2X_0", Category.LINEAR, "ETHUSDT", Side.BUY, OrderType.MARKET, D("1"),
                                      Purpose.EXIT, reduce_only=True))
    assert calls[-1][3]["reduceOnly"] is True and calls[-1][3]["positionIdx"] == 0
    assert rest.latency.samples == 3
    await rest.close()


async def test_create_timeout_is_unknown_state(aiohttp_server):
    gw, rest, _, _ = await make_gateway(aiohttp_server, {"/v5/order/create": "slow"}, timeout_s=0.2)
    with pytest.raises(UnknownOrderStateError):
        await gw.place_order(req())
    await rest.close()


async def test_error_codes_are_classified(aiohttp_server):
    gw, rest, _, _ = await make_gateway(aiohttp_server, {"/v5/order/cancel": "notfound",
                                                         "/v5/order/amend": "ratelimit"})
    with pytest.raises(OrderRejectedError) as e:
        await gw.cancel_order(Category.SPOT, "ETHUSDT", "x")
    assert e.value.code == 110001
    with pytest.raises(RateLimitedError):
        await gw.amend_order(Category.SPOT, "ETHUSDT", "x", price=D(1))
    await rest.close()


async def test_get_order_parses_base_coin_fee(aiohttp_server):
    gw, rest, reg, _ = await make_gateway(aiohttp_server)
    reg.update(await gw.instruments(Category.SPOT))
    st = await gw.get_order(Category.SPOT, "ETHUSDT", "fdabc_1E_0")
    assert st.status is OrderStatus.FILLED and st.cum_fee == D("0.001") and st.fee_ccy == "ETH"
    await rest.close()


async def test_get_order_absent(aiohttp_server):
    gw, rest, _, calls = await make_gateway(aiohttp_server, {"/v5/order/realtime": "empty",
                                                             "/v5/order/history": "empty"})
    assert await gw.get_order(Category.LINEAR, "ETHUSDT", "nope") is None
    assert [c[1] for c in calls] == ["/v5/order/realtime", "/v5/order/history"]
    await rest.close()


async def test_instruments_wallet_and_time(aiohttp_server):
    gw, rest, reg, _ = await make_gateway(aiohttp_server)
    reg.update(await gw.instruments(Category.SPOT) + await gw.instruments(Category.LINEAR))
    spot = reg.get(Category.SPOT, "ETHUSDT")
    assert spot.step == D("0.00001") and spot.min_notional == D(1)
    pepe = reg.get(Category.LINEAR, "1000PEPEUSDT")
    assert pepe.base == "PEPE" and pepe.multiplier == D(1000) and pepe.max_qty == D(10_000_000)
    assert pepe.funding_interval_min == 240
    w = await gw.wallet()
    assert w.equity == D("1000.5") and w.coins["ETH"] == D("0.4") and w.maintenance_margin_rate == D("0.02")
    assert await gw.server_time_ms() == 1_700_000_000_123
    await rest.close()


def test_perp_base_normalisation():
    assert normalise_perp_base("1000PEPEUSDT", "1000PEPE") == ("PEPE", D(1000))
    assert normalise_perp_base("10000SATSUSDT", "SATS") == ("SATS", D(10000))
    assert normalise_perp_base("1INCHUSDT", "1INCH") == ("1INCH", D(1))
    assert normalise_perp_base("BTCUSDT", "BTC") == ("BTC", D(1))


def test_codec_fmt_and_signature():
    assert codec.fmt(D("0.12300")) == "0.123" and codec.fmt(D("1E+3")) == "1000" and codec.fmt(D("5.0")) == "5"
    assert codec.sign_ws("s", 1) == hmac.new(b"s", b"GET/realtime1", hashlib.sha256).hexdigest()


async def test_trade_ws_path_and_private_stream(aiohttp_server):
    """Orders go over the WS trade API once authenticated; private order/execution frames reach the events."""
    seen: list = []

    async def trade(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for m in ws:
            data = orjson.loads(m.data)
            seen.append(data)
            if data["op"] == "auth":
                await ws.send_str(orjson.dumps({"op": "auth", "retCode": 0, "retMsg": "OK"}).decode())
            elif data["op"] == "order.create":
                await ws.send_str(orjson.dumps({"reqId": data["reqId"], "retCode": 0, "op": "order.create",
                                                "data": {"orderId": "ws1"}}).decode())
        return ws

    app = web.Application()
    app.router.add_get("/trade", trade)
    server = await aiohttp_server(app)
    gw, rest, reg, calls = await make_gateway(aiohttp_server)
    reg.update(await gw.instruments(Category.SPOT))
    gw.trade_ws = WsConnection(str(server.make_url("/trade")), "trade", gw._on_trade, on_open=gw._auth_trade)
    task = asyncio.create_task(gw.trade_ws.run())
    for _ in range(100):
        if gw.ws_trading:
            break
        await asyncio.sleep(0.01)
    assert gw.ws_trading
    st = await gw.place_order(req())
    assert st.exchange_order_id == "ws1"
    assert not any(c[1] == "/v5/order/create" for c in calls)       # REST not used
    create = [s for s in seen if s["op"] == "order.create"][0]
    assert create["args"][0]["orderLinkId"] == "fdabc_1E_0" and "X-BAPI-TIMESTAMP" in create["header"]
    got_orders, got_fills = [], []
    gw.events.on_order(got_orders.append)
    gw.events.on_fill(got_fills.append)
    gw._on_private({"topic": "order", "data": [{"category": "spot", "orderLinkId": "fdabc_1E_0", "symbol": "ETHUSDT",
                                                "side": "Buy", "qty": "0.123", "orderStatus": "PartiallyFilled",
                                                "cumExecQty": "0.1", "avgPrice": "3000.5",
                                                "cumFeeDetail": {"ETH": "0.0001"}}]})
    gw._on_private({"topic": "execution", "data": [{"category": "spot", "execId": "e1", "orderLinkId": "fdabc_1E_0",
                                                    "symbol": "ETHUSDT", "side": "Buy", "execPrice": "3000.5",
                                                    "execQty": "0.1", "execFee": "0.0001", "feeCurrency": "ETH",
                                                    "isMaker": True, "execTime": "1", "execType": "Trade"}]})
    assert got_orders[0].filled_qty == D("0.1") and got_orders[0].fee_ccy == "ETH"
    assert got_fills[0].is_maker and got_fills[0].fee == D("0.0001")
    gw.trade_ws.stop()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await rest.close()
