"""Встроенный non-custodial своп (tradebot/swap.py), офлайн."""
import asyncio

import pytest

from tradebot import swap, webapp
from test_services_api import H, TOKEN, env  # noqa: F401
from test_agent_webapp import make_init_data
from test_bot import settings, synth  # noqa: F401

ETH_ADDR = "0x" + "ab" * 20
TRX_ADDR = "T" + "9" * 33


async def client(aiohttp_client, env, providers=None):
    S, eng, agent, _ = env
    async def notify(_): pass
    app = webapp.build_app(S, eng, agent, notify)
    agg = swap.register_routes(app, eng, providers if providers is not None else swap.demo_providers(swap.market_price(eng)))
    return await aiohttp_client(app), agg


async def test_requires_telegram_signature(aiohttp_client, env):
    cl, _ = await client(aiohttp_client, env)
    for path in ("/api/swap/assets", "/api/swap/quotes?from=BTC&to=ETH&amount=1"):
        assert (await cl.get(path)).status == 403
        assert (await cl.get(path, headers={"X-Init-Data": make_init_data(TOKEN, 7)})).status == 403
    assert (await cl.post("/api/swap/prepare", json={})).status == 403


async def test_assets_are_demo_and_non_custodial(aiohttp_client, env):
    cl, _ = await client(aiohttp_client, env)
    r = await (await cl.get("/api/swap/assets", headers=H)).json()
    assert r["demo"] is True and r["non_custodial"] is True
    assert {"BTC", "ETH", "USDT"} <= {a["code"] for a in r["assets"]}
    assert len(r["providers"]) >= 2 and all(p["demo"] for p in r["providers"])


async def test_quotes_sorted_and_best_marked(aiohttp_client, env):
    cl, _ = await client(aiohttp_client, env)
    r = await (await cl.get("/api/swap/quotes?from=USDT&to=ETH&amount=1000", headers=H)).json()
    qs = r["quotes"]
    assert r["demo"] is True and len(qs) == 3
    outs = [q["amount_out"] for q in qs]
    assert outs == sorted(outs, reverse=True)
    assert [q["best"] for q in qs] == [True, False, False]
    assert all(0 < q["amount_out"] < 1000 / 100 for q in qs)  # ETH=100 в тестовом рынке, минус комиссии


async def test_pair_not_supported_by_dex_skips_it(aiohttp_client, env):
    cl, _ = await client(aiohttp_client, env)
    r = await (await cl.get("/api/swap/quotes?from=BTC&to=LTC&amount=1", headers=H)).json()
    assert "demo-dex" not in {q["provider"] for q in r["quotes"]} and r["quotes"]


async def test_below_minimum_reported_per_provider(aiohttp_client, env):
    cl, _ = await client(aiohttp_client, env)
    r = await (await cl.get("/api/swap/quotes?from=USDT&to=ETH&amount=7", headers=H)).json()
    assert [q["provider"] for q in r["quotes"]] == ["demo-instant"]
    errs = {u["provider"]: u["error"] for u in r["unavailable"]}
    assert set(errs) == {"demo-dex", "demo-fixed"} and all("минимум" in e for e in errs.values())


@pytest.mark.parametrize("qs", ["from=BTC&to=BTC&amount=1", "from=XXX&to=ETH&amount=1",
                                "from=BTC&to=ETH&amount=-1", "from=BTC&to=ETH&amount=abc", "from=BTC&to=ETH"])
async def test_bad_input(aiohttp_client, env, qs):
    cl, _ = await client(aiohttp_client, env)
    r = await cl.get("/api/swap/quotes?" + qs, headers=H)
    assert r.status == 400 and (await r.json())["error"]


async def test_slow_or_broken_provider_does_not_block(aiohttp_client, env, monkeypatch):
    monkeypatch.setattr(swap, "QUOTE_TIMEOUT_S", 0.05)

    class Broken(swap.SwapProvider):
        id, name = "broken", "Сломанный"
        async def quote(self, req): raise RuntimeError("boom")

    price = lambda c: 1.0 if c in swap.STABLE else 100.0
    slow = swap.MockProvider("slow", "Медленный", "instant", fee_pct=0, spread_bps=0, net_fee_usd=0, eta_min=1,
                             fixed=False, min_usd=1, price=price, delay=1)
    fast = swap.demo_providers(price)[1]
    cl, _ = await client(aiohttp_client, env, [Broken(), slow, fast])
    r = await (await cl.get("/api/swap/quotes?from=USDT&to=ETH&amount=100", headers=H)).json()
    assert [q["provider"] for q in r["quotes"]] == ["demo-instant"]
    assert {u["provider"]: u["error"] for u in r["unavailable"]} == {"broken": "временно недоступен",
                                                                    "slow": "не ответил вовремя"}


def test_custodial_provider_refused():
    class Custodial(swap.SwapProvider):
        id, custodial = "ours", True
    with pytest.raises(ValueError, match="custodial"):
        swap.Aggregator([Custodial()])


async def test_paper_blocks_external_handoff_before_provider_call(aiohttp_client, env):
    calls = []

    class ExternalFixture(swap.SwapProvider):
        id = "external-fixture"

        async def quote(self, req):
            calls.append("quote")
            return swap.Quote(self.id, self.name, self.kind, req.amount, 1.0, 0.01, None, None, 5, False, 0, False)

        async def prepare(self, req, payout, refund):
            calls.append("prepare")
            return swap.Handoff(self.id, self.kind, payout, refund, None, None, demo=False)

    cl, _ = await client(aiohttp_client, env, [ExternalFixture()])
    res = await cl.get("/api/swap/quotes?from=USDT&to=ETH&amount=100", headers=H)
    assert res.status == 200 and (await res.json())["quotes"][0]["provider"] == "external-fixture"
    assert calls == ["quote"]
    res = await cl.post("/api/swap/prepare", headers=H, json={
        "provider": "external-fixture", "from": "USDT", "to": "ETH", "amount": 100,
        "payout_address": ETH_ADDR, "refund_address": TRX_ADDR,
    })
    assert res.status == 409 and "handoff" not in await res.json()
    assert calls == ["quote"]  # The prepare route made neither an extra quote nor a handoff call.


async def test_prepare_demo_hands_off_without_deposit_address(aiohttp_client, env):
    cl, _ = await client(aiohttp_client, env)
    body = {"provider": "demo-instant", "from": "USDT", "to": "ETH", "amount": 100,
            "payout_address": ETH_ADDR, "refund_address": TRX_ADDR}
    r = await (await cl.post("/api/swap/prepare", headers=H, json=body)).json()
    h = r["handoff"]
    assert r["non_custodial"] is True and h["demo"] is True
    assert h["deposit_address"] is None and h["redirect_url"] is None
    assert h["payout_address"] == ETH_ADDR and h["refund_address"] == TRX_ADDR
    assert any("Демо" in s for s in h["steps"])


@pytest.mark.parametrize("patch,msg", [({"payout_address": "bc1notanethaddress"}, "Адрес получения"),
                                       ({"refund_address": ETH_ADDR}, "Адрес возврата"),
                                       ({"provider": "nope"}, "Провайдер")])
async def test_prepare_validates(aiohttp_client, env, patch, msg):
    cl, _ = await client(aiohttp_client, env)
    body = {"provider": "demo-instant", "from": "USDT", "to": "ETH", "amount": 100, "payout_address": ETH_ADDR}
    r = await cl.post("/api/swap/prepare", headers=H, json={**body, **patch})
    assert r.status == 400 and msg in (await r.json())["error"]


def test_market_price_falls_back():
    class Eng:
        class ex:
            @staticmethod
            def last_price(s): raise OSError("нет сети")
    price = swap.market_price(Eng)
    assert price("USDT") == 1.0 and price("BTC") == swap.FALLBACK_USD["BTC"]


def test_quotes_cached():
    calls = []
    def price(c):
        calls.append(c)
        return 1.0 if c in swap.STABLE else 100.0
    agg = swap.Aggregator(swap.demo_providers(price))
    req = agg.request("USDT", "ETH", 100)
    first = asyncio.run(agg.quotes(req))
    n = len(calls)
    assert asyncio.run(agg.quotes(req)) is first and len(calls) == n
