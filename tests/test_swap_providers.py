"""Адаптеры реальных провайдеров обмена (swap_providers) на поддельных API, офлайн."""
import pytest
from aiohttp import web

from tradebot import swap, swap_providers as sp

ETH = "0x" + "ab" * 20
TRX = "T" + "9" * 33
BTC = "bc1q" + "x" * 38
PROVIDER_DEPOSIT = "TProviderDeposit" + "z" * 18  # адрес провайдера, не наш


def fake_api():
    seen = []

    async def lifi_token(r):
        seen.append(("lifi-token", dict(r.query)))
        t = {"BTC": (20000000000001, "bitcoin", 8), "USDT": (728126428, "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t", 6),
             "ETH": (1, "0x0000000000000000000000000000000000000000", 18)}[r.query["token"]]
        return web.json_response({"chainId": t[0], "address": t[1], "decimals": t[2], "symbol": r.query["token"]})

    async def lifi_routes(r):
        body = await r.json()
        seen.append(("lifi-routes", body))
        if body["toChainId"] == 1:
            return web.json_response({"routes": []})
        return web.json_response({"routes": [{
            "fromAmountUSD": "100", "toAmount": "105000", "toToken": {"decimals": 8}, "gasCostUSD": "2.5",
            "steps": [{"estimate": {"executionDuration": 600, "feeCosts": [{"amountUSD": "0.25"}]}}]}]})

    async def lifi_quote(r):
        seen.append(("lifi-quote", dict(r.query)))
        return web.json_response({"id": "q1", "action": {"toAddress": r.query["toAddress"]},
                                  "transactionRequest": {"to": "0xc0ffee", "data": "0x01", "value": "0"}})

    async def cn_estimate(r):
        seen.append(("cn-est", dict(r.query), r.headers.get("x-changenow-api-key")))
        return web.json_response({"toAmount": 0.00104, "transactionSpeedForecast": "10-30"})

    async def cn_min(r):
        return web.json_response({"minAmount": 5})

    async def cn_create(r):
        body = await r.json()
        seen.append(("cn-create", body))
        return web.json_response({"id": "abc123", "payinAddress": PROVIDER_DEPOSIT, "payoutAddress": body["address"],
                                  "payinExtraId": None})

    async def ex_rate(r):
        seen.append(("ex-rate", dict(r.query), r.headers.get("Authorization")))
        if float(r.query["amount"]) < 20:
            return web.json_response({"message": "Amount to exchange is below the possible min amount to exchange",
                                      "minAmount": 20, "toAmount": 0}, status=422)
        return web.json_response({"fromAmount": 100, "toAmount": 0.00102, "rate": 0.0000102, "minAmount": 20})

    async def ex_create(r):
        body = await r.json()
        seen.append(("ex-create", body))
        return web.json_response({"id": "EX1", "depositAddress": PROVIDER_DEPOSIT, "depositExtraId": None,
                                  "withdrawalAddress": body["withdrawalAddress"], "status": "wait"}, status=201)

    app = web.Application()
    app.router.add_get("/lifi/token", lifi_token)
    app.router.add_post("/lifi/advanced/routes", lifi_routes)
    app.router.add_get("/lifi/quote", lifi_quote)
    app.router.add_get("/cn/exchange/estimated-amount", cn_estimate)
    app.router.add_get("/cn/exchange/min-amount", cn_min)
    app.router.add_post("/cn/exchange", cn_create)
    app.router.add_get("/ex/rate", ex_rate)
    app.router.add_post("/ex/transactions", ex_create)
    return app, seen


@pytest.fixture
async def real(aiohttp_server):
    app, seen = fake_api()
    srv = await aiohttp_server(app)
    url = str(srv.make_url(""))
    providers = [sp.LiFi(integrator="test", fee=0.003, base=url + "/lifi"),
                 sp.ChangeNow("cn-key", base=url + "/cn"), sp.Exolix("ex-key", base=url + "/ex")]
    agg = swap.Aggregator(providers)
    yield agg, seen
    for p in providers:
        await p.close()


async def test_real_quotes_sorted_and_not_demo(real):
    agg, seen = real
    r = await agg.quotes(agg.request("USDT", "BTC", 100))
    assert r["demo"] is False
    assert [q["provider"] for q in r["quotes"]] == ["lifi", "changenow", "exolix"]
    lifi = r["quotes"][0]
    assert lifi["best"] and lifi["amount_out"] == pytest.approx(0.00105) and lifi["gas_usd"] == 2.5
    assert lifi["fee_pct"] == pytest.approx(0.25) and lifi["eta_min"] == 10
    routes = next(x[1] for x in seen if x[0] == "lifi-routes")
    assert routes["fromAmount"] == "100000000" and routes["options"]["fee"] == 0.003
    assert routes["options"]["integrator"] == "test"
    est = next(x for x in seen if x[0] == "cn-est")
    assert est[1]["fromNetwork"] == "trx" and est[1]["toCurrency"] == "btc" and est[2] == "cn-key"
    assert next(x for x in seen if x[0] == "ex-rate")[2] == "ex-key"


async def test_minimum_and_no_route_reported(real):
    agg, _ = real
    r = await agg.quotes(agg.request("USDT", "BTC", 3))
    errs = {u["provider"]: u["error"] for u in r["unavailable"]}
    assert "минимум 5" in errs["changenow"] and "минимум 20" in errs["exolix"]
    r = await agg.quotes(agg.request("USDT", "ETH", 100))
    assert "lifi" in {u["provider"] for u in r["unavailable"]}


async def test_lifi_not_offered_for_unsupported_coin(real):
    agg, _ = real
    assert not agg.providers["lifi"].supports("TON", "BTC")
    assert agg.providers["changenow"].supports("TON", "BTC")


async def test_instant_handoff_gives_provider_deposit_address(real):
    agg, seen = real
    h = (await agg.prepare("changenow", agg.request("USDT", "BTC", 100), BTC, TRX))["handoff"]
    assert h["deposit_address"] == PROVIDER_DEPOSIT and h["order_id"] == "abc123" and h["demo"] is False
    assert h["status_url"].endswith("/abc123")
    body = next(x[1] for x in seen if x[0] == "cn-create")
    assert body["address"] == BTC and body["refundAddress"] == TRX and body["fromAmount"] == "100"
    h = (await agg.prepare("exolix", agg.request("USDT", "BTC", 100), BTC, None))["handoff"]
    assert h["deposit_address"] == PROVIDER_DEPOSIT and h["order_id"] == "EX1"
    assert next(x[1] for x in seen if x[0] == "ex-create")["withdrawalAddress"] == BTC


async def test_dex_handoff_needs_sender_and_returns_transaction(real):
    agg, seen = real
    with pytest.raises(swap.SwapError, match="кошелька-отправителя"):
        await agg.prepare("lifi", agg.request("USDT", "BTC", 100), BTC, None)
    h = (await agg.prepare("lifi", agg.request("USDT", "BTC", 100), BTC, TRX))["handoff"]
    assert h["deposit_address"] is None and h["transaction"]["to"] == "0xc0ffee"
    assert h["redirect_url"].startswith("https://jumper.exchange/?") and "fromAmount=100" in h["redirect_url"]
    q = next(x[1] for x in seen if x[0] == "lifi-quote")
    assert q["fromAddress"] == TRX and q["toAddress"] == BTC and q["integrator"] == "test"


async def test_foreign_payout_address_stops(aiohttp_server):
    async def create(r):
        return web.json_response({"id": "x", "payinAddress": PROVIDER_DEPOSIT, "payoutAddress": "bc1qattacker"})
    async def est(r): return web.json_response({"toAmount": 1})
    async def mn(r): return web.json_response({"minAmount": 0})
    app = web.Application()
    app.router.add_post("/exchange", create)
    app.router.add_get("/exchange/estimated-amount", est)
    app.router.add_get("/exchange/min-amount", mn)
    srv = await aiohttp_server(app)
    p = sp.ChangeNow("k", base=str(srv.make_url("")))
    agg = swap.Aggregator([p])
    with pytest.raises(swap.SwapError, match="чужой адрес"):
        await agg.prepare("changenow", agg.request("USDT", "BTC", 100), BTC, None)
    await p.close()


async def test_network_failure_is_soft(unused_tcp_port):
    p = sp.Exolix(base=f"http://127.0.0.1:{unused_tcp_port}")
    agg = swap.Aggregator([p])
    r = await agg.quotes(agg.request("USDT", "BTC", 100))
    assert r["quotes"] == [] and r["unavailable"][0]["error"] == "временно недоступен"
    await p.close()


def test_from_env():
    ids = lambda env: [p.id for p in sp.from_env(env)]  # noqa: E731
    assert ids({}) == ["lifi", "exolix"]
    assert ids({"CHANGENOW_API_KEY": "k"}) == ["lifi", "changenow", "exolix"]
    assert ids({"SWAP_LIFI": "0", "SWAP_EXOLIX": "0"}) == []
    p = sp.from_env({"LIFI_FEE": "0.004", "LIFI_INTEGRATOR": "me", "LIFI_API_KEY": "s"})[0]
    assert p.fee == 0.004 and p.integrator == "me" and p.headers()["x-lifi-api-key"] == "s"
    assert all(not p.custodial for p in sp.from_env({"CHANGENOW_API_KEY": "k"}))


def test_build_providers_falls_back_to_demo():
    class Eng:
        class ex:
            @staticmethod
            def last_price(s): return 100.0
    assert all(p.demo for p in swap.build_providers(Eng, {"SWAP_LIFI": "0", "SWAP_EXOLIX": "0"}))
    mixed = swap.build_providers(Eng, {"SWAP_DEMO": "1"})
    assert {p.id for p in mixed} >= {"lifi", "exolix", "demo-dex"}
