"""Эндпоинты экранов «Услуги / Центр пользователя / Настройки» (services_api), офлайн."""
import hashlib

import pytest

from tradebot import services_api, webapp
from tradebot.engine import Engine
from tradebot.exchange import PaperExchange
from tradebot.trader_agent import TraderAgent
from test_agent_webapp import make_init_data
from test_bot import settings, synth  # noqa: F401

TOKEN = "123:abc"


class Market:
    """Публичные данные биржи для PaperExchange."""

    def __init__(self):
        self.c = synth(drift=0.0, vol=0.004)
        self.px = {"BTCUSDT": 100.0}

    def last_price(self, s): return self.px.get(s, 100.0)
    def candles(self, *a, **k): return self.c
    def instrument(self, s): return None
    def funding_rate(self, s): return 0.0
    def tickers(self): return [{"symbol": k, "lastPrice": str(v)} for k, v in self.px.items()]
    def query(self, method, params): raise AssertionError("в демо-режиме приватные запросы не идут")


class Bot:
    def __init__(self): self.sent, self.docs = [], []
    async def send_message(self, uid, text): self.sent.append((uid, text))
    async def send_document(self, uid, document, filename, caption=""): self.docs.append((uid, filename, document))


@pytest.fixture
def env(settings, tmp_path):
    settings.telegram_token = TOKEN
    settings.allowed_user_ids = {42}
    market = Market()
    ex = PaperExchange(market, tmp_path / "paper.json", 1000.0, 5.5)
    eng = Engine(settings, ex)
    agent = TraderAgent(eng)
    return settings, eng, agent, market


async def client(aiohttp_client, env, bot=None):
    S, eng, agent, _ = env
    async def notify(_): pass
    app = webapp.build_app(S, eng, agent, notify)
    svc = services_api.register_routes(app, S, eng, agent, bot)
    return await aiohttp_client(app), svc


H = {"X-Init-Data": make_init_data(TOKEN, 42)}


async def test_requires_telegram_signature(aiohttp_client, env):
    cl, _ = await client(aiohttp_client, env)
    for path in ("/api/me", "/api/prefs", "/api/wallet", "/api/alerts"):
        assert (await cl.get(path)).status == 403
    assert (await cl.get("/api/me", headers={"X-Init-Data": make_init_data(TOKEN, 7)})).status == 403


async def test_profile_and_prefs(aiohttp_client, env):
    cl, _ = await client(aiohttp_client, env)
    me = await (await cl.get("/api/me", headers=H)).json()
    assert me["user"]["id"] == 42 and me["user"]["first_name"] == "A"
    assert me["mode"] == "paper" and me["exchange"] is None and me["pin_set"] is False
    r = await cl.post("/api/prefs", headers=H, json={"nickname": "<b>Трейдер</b>", "colors": "red-up",
                                                    "quick": ["deposit", "bogus", "alerts", "deposit"],
                                                    "report_hour": 99, "evil": 1})
    p = await r.json()
    assert p["nickname"] == "bТрейдер/b" and p["colors"] == "red-up"
    assert p["quick"] == ["deposit", "alerts"] and p["report_hour"] == 23 and "evil" not in p
    assert (await (await cl.get("/api/prefs", headers=H)).json())["colors"] == "red-up"


async def test_paper_deposit_withdraw_reset_keep_risk_base(aiohttp_client, env):
    S, eng, _, _ = env
    cl, _ = await client(aiohttp_client, env)
    eng.risk.update_equity(1000.0)
    r = await (await cl.post("/api/funds/paper", headers=H, json={"action": "deposit", "amount": "500"})).json()
    assert r["ok"] and r["equity"] == pytest.approx(1500)
    assert eng.j.get("peak_equity") == pytest.approx(1500) and eng.risk.stats()["dd_pct"] == pytest.approx(0)
    r = await cl.post("/api/funds/paper", headers=H, json={"action": "withdraw", "amount": 5000})
    assert r.status == 409
    r = await (await cl.post("/api/funds/paper", headers=H, json={"action": "withdraw", "amount": 200})).json()
    assert r["equity"] == pytest.approx(1300) and eng.risk.stats()["dd_pct"] == pytest.approx(0)
    assert (await cl.post("/api/funds/paper", headers=H, json={"action": "deposit", "amount": -1})).status == 400
    r = await (await cl.post("/api/funds/paper", headers=H, json={"action": "reset"})).json()
    assert r["equity"] == pytest.approx(S.paper_start_equity)
    w = await (await cl.get("/api/wallet", headers=H)).json()
    assert w["accounts"][0]["coins"][0]["coin"] == "USDT"
    # testnet/live-функции в демо честно отказывают, а не делают вид
    assert (await cl.get("/api/funds/deposit?coin=USDT", headers=H)).status == 409
    assert (await cl.post("/api/funds/transfer", headers=H, json={})).status == 409


async def test_pin_guards_withdraw(aiohttp_client, env):
    cl, svc = await client(aiohttp_client, env)
    assert (await cl.post("/api/pin", headers=H, json={"pin": "12"})).status == 400
    assert (await (await cl.post("/api/pin", headers=H, json={"pin": "1234"})).json())["pin_set"]
    body = {"action": "withdraw", "amount": 10}
    assert (await cl.post("/api/funds/paper", headers=H, json=body)).status == 403
    assert (await cl.post("/api/funds/paper", headers=H, json=body | {"pin": "1234"})).status == 200
    for _ in range(services_api.PIN_TRIES):
        await cl.post("/api/funds/paper", headers=H, json=body | {"pin": "0000"})
    r = await cl.post("/api/funds/paper", headers=H, json=body | {"pin": "1234"})
    assert r.status == 403 and "заблокирован" in (await r.json())["error"]
    saved = svc.j.get("pin:42")
    # Decimal timestamps or random hex may contain the PIN's digits by chance.
    assert set(saved) == {"salt", "hash", "fails", "locked_until"}
    salt = bytes.fromhex(saved["salt"])
    assert len(salt) >= 16
    assert bytes.fromhex(saved["hash"]) == hashlib.pbkdf2_hmac("sha256", b"1234", salt, 120_000)


async def test_price_alerts_fire_once(aiohttp_client, env):
    _, _, _, market = env
    bot = Bot()
    cl, svc = await client(aiohttp_client, env, bot)
    r = await (await cl.post("/api/alerts", headers=H, json={"symbol": "btcusdt", "price": 110})).json()
    assert r["alert"]["dir"] == "above"
    await cl.post("/api/alerts", headers=H, json={"symbol": "BTCUSDT", "price": 90})
    assert svc.due_alerts({"BTCUSDT": 105}) == []
    market.px["BTCUSDT"] = 111
    fired = svc.due_alerts({"BTCUSDT": 111})
    assert [a["price"] for _, a in fired] == [110]
    assert svc.due_alerts({"BTCUSDT": 112}) == []
    left = (await (await cl.get("/api/alerts", headers=H)).json())["alerts"]
    active = [a for a in left if not a.get("hit")]
    r = await (await cl.post("/api/alerts", headers=H, json={"delete": active[0]["id"]})).json()
    assert all(a["id"] != active[0]["id"] for a in r["alerts"])
    assert (await cl.post("/api/alerts", headers=H, json={"symbol": "BTC USDT!", "price": 1})).status == 400


async def test_export_and_report_go_to_own_chat(aiohttp_client, env):
    _, eng, _, _ = env
    bot = Bot()
    cl, svc = await client(aiohttp_client, env, bot)
    eng.j.log("closed", "BTCUSDT", closedPnl=1.5, side="Buy", qty=0.1, avgEntryPrice=100, avgExitPrice=115,
              updatedTime=1_700_000_000_000)
    r = await (await cl.post("/api/export", headers=H, json={})).json()
    assert r["ok"] and r["rows"] == 1
    uid, name, data = bot.docs[0]
    assert uid == 42 and name.endswith(".csv") and b"BTCUSDT" in data
    assert (await cl.post("/api/report", headers=H, json={})).status == 200
    assert bot.sent[0][0] == 42 and "Капитал" in bot.sent[0][1]


def test_daily_report_once_per_local_day(env):
    S, eng, agent, _ = env
    svc = services_api.Services(S, eng, agent)
    svc.save_prefs(42, {"report": True, "report_hour": 9, "tz_offset_min": 180})
    at_9_msk = 86400 * 100 + 6 * 3600 + 60
    assert svc.due_reports(at_9_msk) == [42]
    assert svc.due_reports(at_9_msk + 600) == []
    assert svc.due_reports(at_9_msk + 3600) == []


class LiveEx:
    def __init__(self): self.calls = []
    def query(self, method, params):
        self.calls.append((method, params))
        return {
            "get_api_key_information": {"userID": 77, "vipLevel": "No VIP", "readOnly": 0, "ips": ["*"],
                                        "permissions": {"ContractTrade": ["Order", "Position"], "Wallet": ["AccountTransfer"]}},
            "get_fee_rates": {"list": [{"takerFeeRate": "0.00055", "makerFeeRate": "0.0002"}]},
            "get_master_deposit_address": {"coin": "USDT", "chains": [
                {"chainType": "TRC20", "addressDeposit": "Txyz", "tagDeposit": "", "chain": "TRX"}]},
            "create_internal_transfer": {"transferId": params.get("transferId"), "status": "SUCCESS"},
            "request_a_quote": {"quoteTxId": "Q123456", "exchangeRate": "0.5", "fromAmount": "10", "toAmount": "5"},
            "confirm_a_quote": {"exchangeStatus": "processing"},
        }[method]


def test_live_paths_call_bybit_v5(env):
    S, eng, agent, _ = env
    S.mode, S.bybit_key, S.bybit_secret = "testnet", "KEYKEYKEY", "SECRET"
    eng.ex = LiveEx()
    svc = services_api.Services(S, eng, agent)
    me = svc.me(42, {"id": 42})
    assert me["exchange"]["uid"] == "77" and me["exchange"]["ips"] == [] and not me["exchange"]["withdraw"]
    assert me["exchange"]["fees"]["taker"] == pytest.approx(0.00055)
    assert svc.deposit_info("usdt")["chains"][0]["address"] == "Txyz"
    eng.risk.update_equity(1000.0)
    r = svc.transfer(42, {"coin": "USDT", "amount": "25", "from": "FUND", "to": "UNIFIED"})
    assert r["ok"] and eng.j.get("peak_equity") == pytest.approx(1025)
    method, params = eng.ex.calls[-1]
    assert method == "create_internal_transfer" and params["amount"] == "25" and params["fromAccountType"] == "FUND"
    with pytest.raises(services_api.Refused):
        svc.transfer(42, {"coin": "USDT", "amount": 1, "from": "FUND", "to": "FUND"})
    q = svc.convert_quote({"from": "USDT", "to": "ETH", "amount": 10})
    assert q["quote_id"] == "Q123456" and q["to_amount"] == 5
    assert svc.convert_confirm(42, {"quote_id": "Q123456"})["ok"]
    assert not any(m in ("withdraw", "create_withdrawal") for m, _ in eng.ex.calls)
