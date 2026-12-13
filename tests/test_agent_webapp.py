"""Офлайн-тесты агента-трейдера (без Claude) и Mini App."""
import hashlib, hmac, json, time
from urllib.parse import urlencode

import pytest

from tradebot import webapp
from tradebot.engine import Engine
from tradebot.exchange import Position
from tradebot.trader_agent import TraderAgent
from test_bot import FakeEx, settings, synth  # noqa: F401


class Ex2(FakeEx):
    def available_balance(self): return self.eq
    def open_orders(self): return []
    def set_leverage_exact(self, s, l): self.lev = l
    def place(self, symbol, side, qty, order_type="Market", price=None, stop=None, take_profit=None, reduce_only=False, link_id=""):
        return self.market_order(symbol, side, qty, stop, take_profit, link_id)
    def closed_pnl(self, n): return getattr(self, "closed", [])
    def query(self, m, p): return {"m": m}


@pytest.fixture
def agent(settings):
    ex = Ex2(synth(drift=0.0, vol=0.004))
    return TraderAgent(Engine(settings, ex)), ex


def test_mission_budget_caps_loss(agent):
    ag, ex = agent
    px = ex.last_price("X")
    assert ag.run_tool("start_mission", {"goal": "10→100", "budget_usdt": 10, "target_usdt": 100, "days": 7, "plan": "p"})["ok"]
    # риск 20 USDT > бюджета 10 -> отказ
    r = ag.run_tool("place_order", {"symbol": "BTCUSDT", "side": "Buy", "qty": 1.0, "stop": px - 20, "leverage": 5, "reason": "t"})
    assert "rejected_by_RISK" in r
    # риск ~2 USDT, номинал ~px*0.1 -> ок
    r = ag.run_tool("place_order", {"symbol": "BTCUSDT", "side": "Buy", "usdt_notional": 50, "stop": px * 0.98, "leverage": 10, "reason": "t"})
    assert r.get("ok"), r
    # стоп за ликвидацией при плече 10 -> отказ
    r = ag.run_tool("place_order", {"symbol": "ETHUSDT", "side": "Buy", "usdt_notional": 20, "stop": px * 0.9, "leverage": 10, "reason": "t"})
    assert "rejected_by_RISK" in r
    # нельзя убрать стоп / нельзя без стопа
    r = ag.run_tool("place_order", {"symbol": "ETHUSDT", "side": "Buy", "usdt_notional": 20, "stop": 0, "reason": "t"})
    assert "rejected_by_RISK" in r or "error" in r


def test_mission_accounting_and_end(agent):
    ag, ex = agent
    ag.run_tool("start_mission", {"goal": "g", "budget_usdt": 10, "target_usdt": 30, "days": 7, "plan": "p"})
    px = ex.last_price("X")
    ag.run_tool("place_order", {"symbol": "BTCUSDT", "side": "Buy", "usdt_notional": 50, "stop": px * 0.98, "leverage": 10, "reason": "t"})
    ex.pos = []
    ex.closed = [{"symbol": "BTCUSDT", "orderId": "o1", "updatedTime": str(int(time.time() * 1000)), "closedPnl": "-9.9"}]
    msgs = ag.mission_tick()
    assert any("закрыта" in m for m in msgs)
    assert ag.m.last().status == "failed"


def test_forbidden_query(agent):
    ag, _ = agent
    assert "error" in ag.run_tool("bybit_query", {"method": "withdraw", "params": {}})
    assert "error" in ag.run_tool("bybit_query", {"method": "get_withdrawal_records"})
    assert ag.run_tool("bybit_query", {"method": "get_closed_pnl"}) == {"m": "get_closed_pnl"}


def test_halt_blocks_agent_orders(agent):
    ag, ex = agent
    ag.e.risk.halt("test")
    px = ex.last_price("X")
    r = ag.run_tool("place_order", {"symbol": "BTCUSDT", "side": "Buy", "usdt_notional": 10, "stop": px * 0.99, "reason": "t"})
    assert "rejected_by_RISK" in r


def make_init_data(token, uid, age=0):
    d = {"auth_date": str(int(time.time()) - age), "query_id": "q", "user": json.dumps({"id": uid, "first_name": "A"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    d["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(d)


def test_init_data_verification():
    tok = "123:abc"
    assert webapp.verify_init_data(make_init_data(tok, 42), tok)["id"] == 42
    assert webapp.verify_init_data(make_init_data(tok, 42), "999:zzz") is None
    assert webapp.verify_init_data(make_init_data(tok, 42, age=3 * 86400), tok) is None
    assert webapp.verify_init_data(make_init_data(tok, 42).replace("42", "43"), tok) is None


async def test_webapp_endpoints(aiohttp_client, agent, settings):
    ag, ex = agent
    settings.telegram_token = "123:abc"
    settings.allowed_user_ids = {42}
    sent = []
    async def notify(t): sent.append(t)
    app = webapp.build_app(settings, ag.e, ag, notify)
    cl = await aiohttp_client(app)
    assert (await cl.get("/api/state")).status == 403
    assert (await cl.get("/api/state", headers={"X-Init-Data": make_init_data("123:abc", 7)})).status == 403
    h = {"X-Init-Data": make_init_data("123:abc", 42)}
    r = await cl.get("/api/state", headers=h)
    assert r.status == 200 and "equity_usdt" in await r.json()
    r = await cl.post("/api/chat", headers=h, json={"text": "привет"})
    assert "ANTHROPIC_API_KEY" in (await r.json())["reply"]
    assert (await cl.get("/")).status == 200
    r = await cl.post("/api/kill", headers=h, json={})
    assert (await r.json())["ok"] and ag.e.risk.halted
