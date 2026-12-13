"""Тесты улучшений: карточки, таблицы, шифрование ключей, график, экраны, защита от двойной отправки."""
import time

from cryptography.fernet import Fernet

from tradebot import bot, charts
from tradebot.engine import Engine
from tradebot.trader_agent import TraderAgent
from tradebot.vault import Vault
from test_agent_webapp import Ex2, make_init_data
from test_bot import settings, synth  # noqa: F401


def test_table_and_cards():
    t = charts.table([["a", "1"], ["bbb", "22"]], ["Имя", "Знач"])
    assert "Имя" in t and "───" in t
    c = synth(n=120)
    png = charts.trade_card("BTCUSDT", "Buy", c, c[10].close, c[100].close, c[10].ts, c[100].ts, 3.21, 0.01, None, "paper")
    assert png[:4] == b"\x89PNG"
    png = charts.equity_card([(time.time() - 86400 * i, 1000 + i) for i in range(10, 0, -1)], "Капитал")
    assert png[:4] == b"\x89PNG"


def test_vault_roundtrip(settings):
    e = Engine(settings, Ex2(synth()))
    v = Vault(e.j, Fernet.generate_key().decode())
    v.put("bybit_key", "abc")
    assert v.get("bybit_key") == "abc"
    assert "abc" not in str(e.j.get("vault:bybit_key"))
    assert Vault(e.j, Fernet.generate_key().decode()).get("bybit_key") is None   # чужой ключ не расшифрует
    assert not Vault(e.j, "").enabled


def test_set_keys_refuses_withdraw(settings, monkeypatch):
    settings.mode = "live"
    e = Engine(settings, Ex2(synth()))
    e.vault = Vault(e.j, Fernet.generate_key().decode())

    class FakeBybit:
        def __init__(self, k, s, testnet=False): self.k = k
        def key_permissions(self):
            return {"readOnly": 0, "permissions": {"Wallet": ["Withdraw"]} if self.k == "bad" else {"ContractTrade": ["Order"]}}
    monkeypatch.setattr("tradebot.engine.BybitExchange", FakeBybit)
    assert e.set_keys("bad", "s")
    assert e.vault.get("bybit_key") is None
    assert e.set_keys("good", "s") == []
    assert e.vault.get("bybit_key") == "good" and isinstance(e.ex, FakeBybit)


def test_status_and_mission_screens(settings):
    ex = Ex2(synth())
    e = Engine(settings, ex)
    bot.S, bot.ENG, bot.AGENT = settings, e, TraderAgent(e)
    assert "Капитал" in bot.status_text()
    assert "Миссии ещё не было" in bot.mission_text()
    bot.AGENT.run_tool("start_mission", {"goal": "g", "budget_usdt": 10, "target_usdt": 100, "days": 3, "plan": "p"})
    assert "Миссия #1" in bot.mission_text() and "Миссия" in bot.status_text()


async def test_chart_and_busy(aiohttp_client, settings):
    from tradebot import webapp
    ex = Ex2(synth())
    e = Engine(settings, ex)
    ag = TraderAgent(e)
    settings.telegram_token, settings.allowed_user_ids = "123:abc", {42}
    async def notify(t): pass
    cl = await aiohttp_client(webapp.build_app(settings, e, ag, notify))
    h = {"X-Init-Data": make_init_data("123:abc", 42)}
    e.j.log("order", "BTCUSDT", side="Buy")
    r = await (await cl.get("/api/chart?symbol=BTCUSDT&interval=15", headers=h)).json()
    assert r["candles"] and r["markers"][0]["kind"] == "entry"
    assert (await cl.get("/api/chart?symbol=../x&interval=15", headers=h)).status == 400
    ag.lock.acquire()
    try:
        assert (await cl.post("/api/chat", headers=h, json={"text": "x"})).status == 409
    finally:
        ag.lock.release()
    s = await (await cl.get("/api/settings", headers=h)).json()
    assert s["mode"] == "paper" and "key_hint" in s
