"""Telegram-bot bridge: mode mapping, key isolation, status rendering, routes."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tradebot.omniquant_bridge import LIVE_PHRASE, OmniQuantBridge, plan_mode, register_routes, status_text


@pytest.mark.parametrize("tm,bot_ok,oq,keys,forced,expect", [
    ("paper", True, LIVE_PHRASE, True, "", ("observe", False)),        # observation uses the real market
    ("testnet", False, "", False, "", ("observe", False)),
    ("testnet", False, "", True, "", ("trade", True)),
    ("testnet", False, "", True, "observe", ("observe", False)),
    ("live", True, "", True, "", ("observe", False)),
    ("live", False, LIVE_PHRASE, True, "", ("observe", False)),
    ("live", True, LIVE_PHRASE, False, "", ("observe", False)),
    ("live", True, LIVE_PHRASE, True, "", ("trade", False)),
])
def test_plan_mode(tm, bot_ok, oq, keys, forced, expect):
    mode, testnet, why = plan_mode(tm, bot_ok, oq, keys, forced)
    assert (mode, testnet) == expect and why


class FakeVault:
    enabled = True

    def __init__(self, data):
        self.data = data

    def get(self, k):
        return self.data.get(k)


def bridge(tmp_path, monkeypatch, mode="testnet", main_key="MAIN", vault=None, env=None):
    for k in ("OQ_BYBIT_API_KEY", "OQ_BYBIT_API_SECRET", "OQ_MODE", "OQ_LIVE_CONFIRM", "OQ_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("BYBIT_API_KEY", main_key)          # the bot's own key must never leak into the engine
    monkeypatch.setenv("BYBIT_API_SECRET", "MAINSECRET")
    s = SimpleNamespace(mode=mode, live_confirm=False, bybit_key=main_key, data_dir=tmp_path)
    return OmniQuantBridge(s, SimpleNamespace(vault=vault or FakeVault({})), lambda t: None)


def test_engine_never_gets_main_keys(tmp_path, monkeypatch):
    eng = bridge(tmp_path, monkeypatch).build()
    assert eng.mode.value == "observe" and eng.s.api_key.get_secret_value() == "" and not eng.s.testnet
    assert eng.s.db_path == tmp_path / "omniquant" / "omniquant.sqlite"
    # OQ keys equal to the main key are refused (shared account)
    eng = bridge(tmp_path, monkeypatch, env={"OQ_BYBIT_API_KEY": "MAIN", "OQ_BYBIT_API_SECRET": "x"}).build()
    assert eng.mode.value == "observe"


def test_dedicated_keys_from_env_or_vault(tmp_path, monkeypatch):
    eng = bridge(tmp_path, monkeypatch, env={"OQ_BYBIT_API_KEY": "SUB", "OQ_BYBIT_API_SECRET": "SUBS"}).build()
    assert eng.mode.value == "trade" and eng.s.testnet and eng.s.api_key.get_secret_value() == "SUB"
    eng = bridge(tmp_path, monkeypatch, vault=FakeVault({"oq_bybit_key": "V", "oq_bybit_secret": "VS"})).build()
    assert eng.mode.value == "trade" and eng.s.api_secret.get_secret_value() == "VS"


def test_status_text_escapes_and_summarises():
    st = {"mode": "trade", "network": "testnet", "regime": "low_vol_range", "locked": True, "lock_reason": "<dd>",
          "equity": "1000", "deployable": "800", "weights": {"funding": 0.7, "pairs": 0.3},
          "open_cycles": [{"strategy": "funding", "state": "HEDGED", "notional": "120"}], "models": {},
          "breakers": ["latency@*: p95"], "opportunities": [{"strategy": "funding", "key": "ETH", "net_ev_bps": 12.5}],
          "last_error": ""}
    t = status_text(st)
    assert "&lt;dd&gt;" in t and "funding 70%" in t and "HEDGED" in t and "эвристики" in t and "EV 12.5" in t


async def test_status_route_when_not_running(tmp_path, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    b = bridge(tmp_path, monkeypatch, env={"OQ_ENABLED": "0"})
    assert not b.enabled
    await b.start()
    app = web.Application()
    register_routes(app, b)
    async with TestClient(TestServer(app)) as client:
        r = await client.get("/api/oq/status")
        assert r.status == 200 and (await r.json())["running"] is False
    assert await b.kill("x") == "Omni-Quant не запущен"
