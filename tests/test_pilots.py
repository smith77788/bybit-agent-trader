"""Доступ приглашённых ограничен их симуляторами. Тесты не используют биржу."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_terminal import Quotes, ORDER, header
from tradebot import autopilot, bot, config, mission_api, pilots, services_api, webapp
from tradebot.engine import Engine
from tradebot.exchange import PaperExchange
from tradebot.indicators import Candle
from tradebot.trader_agent import TraderAgent


@pytest.fixture
def pilot_app(monkeypatch, tmp_path):
    monkeypatch.setattr(pilots, "BybitExchange", lambda *, testnet: Quotes())
    monkeypatch.setenv("DESK_OPENAI_MODEL", "test-model")
    monkeypatch.setenv("OPENAI_API_KEY", "test-local")
    # Оператор и два независимых гостя. Открытие пилотного счёта не должно
    # читать торговые ключи оператора или менять его настройки.
    settings = config.Settings(mode="live", live_confirm=True, data_dir=tmp_path,
                               telegram_token="test-local", allowed_user_ids={42}, demo_user_ids={43, 44},
                               bybit_key="operator-only", bybit_secret="not-a-real-key", anthropic_enabled=True,
                               autotrade=True, webapp_url="https://example.org")
    engine = Engine(settings, PaperExchange(Quotes(), tmp_path / "paper.json", 3200, settings.fee_bps))
    agent = TraderAgent(engine)
    notify = AsyncMock()

    def new_app():
        app = webapp.build_app(settings, engine, agent, notify, "demo")
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), notify)
        mission_api.register_routes(app, agent, notify)
        services_api.register_routes(app, settings, engine, agent)
        return app

    return new_app, engine, notify


def test_roles_are_separate(monkeypatch, tmp_path):
    missing = tmp_path / "none"
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "100")
    monkeypatch.delenv("TELEGRAM_DEMO_USER_IDS", raising=False)
    assert not config.load(missing).demo_user_ids
    monkeypatch.setenv("TELEGRAM_DEMO_USER_IDS", " 200, 201,200")
    s = config.load(missing)
    assert s.demo_user_ids == {200, 201} and s.allowed_user_ids == {100}
    for invalid in ("200,100", "-5", "0", "200,oops"):
        monkeypatch.setenv("TELEGRAM_DEMO_USER_IDS", invalid)
        with pytest.raises(SystemExit, match="TELEGRAM_DEMO_USER_IDS"):
            config.load(missing)


async def test_bot_pilot_invitation_only(monkeypatch, pilot_app):
    _, engine, _ = pilot_app
    monkeypatch.setattr(bot, "S", engine.s, raising=False)
    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=43), message=msg, callback_query=None)
    for handler in (bot.cmd_start, bot.cmd_app):
        await handler(update, None)
        assert "Личный демо-счёт" in msg.reply_text.call_args.args[0]
        kb = msg.reply_text.call_args.kwargs["reply_markup"]
        assert kb.inline_keyboard[0][0].web_app.url == engine.s.webapp_url
    for handler in (bot.on_text, bot.cmd_status, bot.cmd_kill, bot.cmd_diag):
        await handler(update, None)
        assert "доступны /start и /app" in msg.reply_text.call_args.args[0]
    update.callback_query = SimpleNamespace(answer=AsyncMock())
    await bot.on_button(update, None)
    update.callback_query.answer.assert_awaited_once()
    assert not engine.risk.halted


async def test_personal_isolation_and_no_operator_rights(aiohttp_client, pilot_app):
    new_app, engine, notify = pilot_app
    client = await aiohttp_client(new_app())

    async def get(path, uid=43):
        resp = await client.get("/api/" + path, headers=header(uid))
        assert resp.status == 200
        return await resp.json()

    async def post(path, data, uid=43):
        return await client.post("/api/" + path, json=data, headers=header(uid))

    assert (await client.get("/api/state", headers=header(45))).status == 403
    assert (await get("state", 42))["mode"] == "live"
    owner = await get("me", 42)
    profile = await get("me")
    assert owner["keys_set"] and not profile["keys_set"] and not profile["key_hint"]
    assert profile["personal_demo"] and not owner["personal_demo"]
    assert profile["mode"] == "paper" and not profile["live_confirmed"]
    assert profile["user"]["id"] == 43
    assert (await get("mission/presets"))["presets"] == []
    assert not (await get("autopilot"))["paper_control"]
    assert not (await get("desk?symbol=BTCUSDT"))["review_enabled"]
    initial = await get("state")
    assert initial["personal_demo"] and initial["mode"] == "paper"
    assert not initial["autotrade"] and not initial["agent_enabled"]
    assert initial["equity_usdt"] == 1000 and not initial["activity"]
    assert not (await get("settings"))["vault"]
    for path in ("keys", "desk/review", "chat", "autopilot", "mission/start",
                 "mission/stop", "funds/transfer", "convert/confirm", "report"):
        assert (await post(path, {"enabled": True})).status == 409
    assert (await post("prefs", {"nickname": "alice"})).status == 200
    assert (await get("prefs"))["nickname"] == "alice"
    assert (await get("prefs", 44))["nickname"] == ""
    assert (await post("funds/paper", {"action": "deposit", "amount": 33})).status == 200
    assert (await get("wallet"))["accounts"][0]["equity"] == 1033
    assert (await get("wallet", 44))["accounts"][0]["equity"] == 1000
    q = await (await post("demo/preview", ORDER)).json()
    payload = {"token": q["token"]}
    assert (await post("demo/confirm", payload, 44)).status == 400
    assert (await post("demo/confirm", payload)).status == 200
    assert len((await get("state"))["positions"]) == 1
    assert (await get("state", 44))["positions"] == []
    assert (await get("chart?symbol=ETHUSDT", 44))["position"] is None
    assert (await get("chart?symbol=ETHUSDT"))["position"]["side"] == "Buy"
    assert (await post("kill", {}, 44)).status == 200
    assert (await get("state", 44))["halted"]
    assert not (await get("state"))["halted"]
    assert (await post("resume", {}, 44)).status == 200
    assert not (await get("state", 44))["halted"]
    assert not engine.ex.positions() and engine.ex.equity() == 3200
    assert not engine.risk.halted and not engine.j.recent(("operator",))
    notify.assert_not_awaited()


async def test_demo_restore_and_background_stop(aiohttp_client, pilot_app, monkeypatch):
    new_app, engine, _ = pilot_app
    c = await aiohttp_client(new_app())
    q = await (await c.post("/api/demo/preview", json=ORDER, headers=header(43))).json()
    assert (await c.post("/api/demo/confirm", json={"token": q["token"]}, headers=header(43))).status == 200
    await c.close()
    # После перезагрузки цена уже ниже стопа — контроль возобновляется без
    # открытия пользователем Mini App и не затрагивает основной движок.
    monkeypatch.setattr(Quotes, "candles", lambda *args: [
        Candle(int(time.time()*1000)-100, 3000, 3000, 3000, 3000, 500)])
    managed = asyncio.Event()
    loop = asyncio.get_running_loop()
    manage = Engine.manage

    def track(e):
        result = manage(e)
        if e.s.personal_demo:
            loop.call_soon_threadsafe(managed.set)
        return result

    monkeypatch.setattr(Engine, "manage", track)
    c2 = await aiohttp_client(new_app())
    await asyncio.wait_for(managed.wait(), timeout=3)
    state = await (await c2.get("/api/state", headers=header(43))).json()
    assert state["orders_today"] == 1 and not state["positions"]
    assert state["closed"][0]["pnl"] < 0
    assert engine.ex.equity() == 3200
