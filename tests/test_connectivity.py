"""Диагностика Railway и отказы Bybit. Все запросы остаются локальными."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pybit.exceptions import FailedRequestError

from test_agent_webapp import agent, make_init_data
from test_bot import settings
from tradebot import bot, config, webapp
from tradebot.exchange import BybitExchange, CandlesUnavailable


def forbidden(headers=None):
    return FailedRequestError("GET kline", "forbidden", 403, "00:00:00", headers)


def test_domain_selection(monkeypatch, tmp_path):
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "my-balance.up.railway.app")
    monkeypatch.setenv("WEBAPP_URL", "https://old.up.railway.app")
    monkeypatch.setenv("PORT", "8080")
    s = config.load(tmp_path / "missing")
    assert s.webapp_url == "https://my-balance.up.railway.app"
    assert s.port == 8080
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "https://example.up.railway.app:8080/")
    assert config._webapp_url() == "https://example.up.railway.app"
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN")
    monkeypatch.setenv("WEBAPP_URL", "https://example.com/bot/")
    assert config._webapp_url() == "https://example.com/bot"
    monkeypatch.setenv("WEBAPP_URL", "http://insecure.example.com")
    assert config._webapp_url() == ""


@pytest.mark.parametrize("source", ["RAILWAY_PUBLIC_DOMAIN", "WEBAPP_URL"])
def test_renamed_production_domain(monkeypatch, tmp_path, source):
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)
    monkeypatch.delenv("WEBAPP_URL", raising=False)
    monkeypatch.setenv(source, "tradebot-production-4b705f62.up.railway.app")
    s = config.load(tmp_path / "missing")
    assert s.webapp_url == "https://my-balance.up.railway.app"
    monkeypatch.setattr(bot, "S", s, raising=False)
    assert bot.menu_kb().inline_keyboard[0][0].web_app.url == s.webapp_url
    monkeypatch.setenv(source, "tradebot-staging.up.railway.app")
    assert config._webapp_url() == "https://tradebot-staging.up.railway.app"


def test_403_stops_kline_calls_and_recovers(monkeypatch):
    ex = BybitExchange()
    clock = Mock(return_value=1000)
    monkeypatch.setattr("tradebot.exchange.time", SimpleNamespace(monotonic=clock))
    ex.http = Mock()
    ex.http.get_kline.side_effect = [forbidden({"Retry-After": "650"}), {"result": {"list": []}}]
    with pytest.raises(CandlesUnavailable) as err:
        ex.candles("BTCUSDT", "60")
    assert err.value.seconds == 650
    clock.return_value = 1610
    with pytest.raises(CandlesUnavailable):
        ex.candles("ETHUSDT", "60")
    assert ex.http.get_kline.call_count == 1
    ex.http.get_tickers.return_value = {"result": {"list": [{"lastPrice": "123"}]}}
    assert ex.last_price("BTCUSDT") == 123
    clock.return_value = 1651
    assert ex.candles("SOLUSDT", "60") == []
    assert ex.http.get_kline.call_count == 2


async def test_scan_stops_and_sends_one_alert(monkeypatch, agent, settings):
    ag, ex = agent
    settings.symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    settings.allowed_user_ids = {42}
    monkeypatch.setattr(bot, "S", settings, raising=False)
    monkeypatch.setattr(bot, "ENG", ag.e, raising=False)
    ex.candles = Mock(side_effect=CandlesUnavailable(600))
    ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.job_scan(ctx)
    assert ex.candles.call_count == 1 and not ex.orders
    await bot.job_scan(ctx)
    ctx.bot.send_message.assert_awaited_once()
    assert "HTTP 403" in ctx.bot.send_message.call_args.args[1]
    assert "/diag" in ctx.bot.send_message.call_args.args[1]


async def test_miniapp_reachable_during_outage(aiohttp_client, agent, settings, monkeypatch):
    ag, ex = agent
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "abcdef0123456789")
    settings.allowed_user_ids = {42}
    client = await aiohttp_client(webapp.build_app(settings, ag.e, ag, AsyncMock()))
    ag.e.j.set("chat:42", [{"text": "история"}])
    ex.positions = Mock(side_effect=forbidden())
    ex.candles = Mock(side_effect=CandlesUnavailable(500))
    assert await webapp.public_status(str(client.make_url("/"))) == "OK · HTTP 200"
    assert "404" in await webapp.public_status(str(client.make_url("/not-found")))
    health = await client.get("/health")
    assert await health.json() == {"ok": True}
    assert health.headers["X-Tradebot-Version"] == "abcdef0123"
    assert (await client.get("/api/state")).status == 403
    h = {"X-Init-Data": make_init_data(settings.telegram_token, 42)}
    state = await (await client.get("/api/state", headers=h)).json()
    assert "403" in state["account_error"] and "equity_usdt" not in state
    assert state["chat"] == [{"text": "история"}]
    assert (await (await client.get("/api/symbols", headers=h)).json())["symbols"] == settings.symbols
    chart = await client.get("/api/chart", headers=h)
    assert chart.status == 503 and "500 с" in (await chart.json())["error"]


async def test_diag_and_telegram_button(monkeypatch, settings, agent):
    ag, ex = agent
    monkeypatch.setattr(bot, "S", settings, raising=False)
    monkeypatch.setattr(bot, "ENG", ag.e, raising=False)
    monkeypatch.setenv("RAILWAY_REPLICA_REGION", "europe-west4")
    monkeypatch.setattr(webapp, "public_status", AsyncMock(return_value="OK · HTTP 200"))
    settings.webapp_url = "https://my-balance.up.railway.app"
    settings.allowed_user_ids = {42}
    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=42), message=msg, effective_message=msg)
    await bot.cmd_app(update, None)
    assert msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].web_app.url == settings.webapp_url
    ag.e.record_agent("analysis", "ETHUSDT")
    await bot.cmd_diag(update, None)
    text = msg.reply_text.call_args.args[0]
    assert "Анализ стратегии — ETHUSDT" in text and "Claude · агент — отключён" in text
    assert "europe-west4" in text and "HTTP 200" in text and "Свечи Bybit BTCUSDT · OK" in text
    assert not ex.orders
