"""Disposable paper account only; no Telegram or exchange credentials."""
import asyncio
from threading import Event
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer
import pytest

from test_terminal import header, terminal_app
from tradebot import autopilot
from tradebot.risk import OrderPlan


def configured_engine(tmp_path, monkeypatch):
    app, engine, agent = terminal_app(tmp_path)
    notify = lambda *_: pytest.fail("a settings change must not send a notification")
    auto = autopilot.Autopilot(engine, agent)
    autopilot.register_routes(app, auto, notify)
    monkeypatch.setattr(agent,"_scan",lambda *a:[{
        "symbol":"BTCUSDT","chg24h_pct":1,"range24h_pct":2,"turnover_musd":500,"spread_bps":1}])
    plan = OrderPlan("BTCUSDT","Buy",.001,67431.,66000.,69000.,70000.,67.431,1.431)
    monkeypatch.setattr(engine,"analyze",lambda *a, **kw: SimpleNamespace(plan=plan))
    return app, engine, auto


async def test_signed_settings_start_actual_paper_tick_and_stop(tmp_path,monkeypatch):
    app, engine, auto = configured_engine(tmp_path,monkeypatch)
    async with TestClient(TestServer(app)) as c:
        path = "/api/autopilot"
        assert (await c.post(path,json={"enabled":True})).status == 403
        bad=await c.post(path,json={"enabled":"false"},headers=header())
        assert bad.status == 400
        assert not auto.config()["enabled"] and not engine.ex.positions()
        response=await c.post(path,json={"enabled":True},headers=header())
        assert response.status == 200 and (await response.json())["paper_control"] is True
        assert auto.config()["enabled"] and not engine.ex.positions()
        assert await asyncio.to_thread(auto.tick)
        assert len(engine.ex.positions()) == 1
        assert auto.status()["orders_today"] == 1
        response=await c.post(path,json={"enabled":False},headers=header())
        assert response.status==200 and (await response.json())["enabled"] is False
        assert await asyncio.to_thread(auto.tick)==[]
        assert len(engine.ex.positions()) == 1
        assert auto.status()["orders_today"] == 1


async def test_persisted_paper_enable_never_runs_after_mode_change(tmp_path,monkeypatch):
    app, engine, auto = configured_engine(tmp_path,monkeypatch)
    auto.set_config({"enabled":True})
    engine.s.mode = "live"
    monkeypatch.setattr(engine,"execute",lambda *_: pytest.fail("non-paper execute reached"))
    async with TestClient(TestServer(app)) as c:
        assert await asyncio.to_thread(auto.tick)==[]
        status=await c.get("/api/autopilot",headers=header())
        assert (await status.json())["paper_control"] is False
        res=await c.post("/api/autopilot",json={"enabled":True},headers=header())
        assert res.status==409


async def test_stop_during_scan_prevents_late_admission(tmp_path,monkeypatch):
    _, engine, auto = configured_engine(tmp_path,monkeypatch)
    auto.set_config({"enabled":True})
    entered, finish = Event(), Event()
    def deferred(*a,**kw):
        entered.set()
        assert finish.wait(timeout=3)
        return SimpleNamespace(plan=object())
    monkeypatch.setattr(engine,"analyze",deferred)
    monkeypatch.setattr(engine,"execute",lambda *_: pytest.fail("stopped scan reached execute"))
    task=asyncio.create_task(asyncio.to_thread(auto.tick))
    try:
        assert await asyncio.to_thread(entered.wait,2)
        await asyncio.to_thread(auto.set_config,{"enabled":False})
        # An explicit restart must also not resume the discontinued scan.
        await asyncio.to_thread(auto.set_config,{"enabled":True})
    finally:
        finish.set()
    assert await task==[]
    assert not engine.ex.positions()



async def test_admitted_action_with_unknown_receipt_never_tries_another_pair(tmp_path, monkeypatch):
    _, engine, auto = configured_engine(tmp_path, monkeypatch)
    auto.set_config({"enabled":True})
    monkeypatch.setattr(auto,"rank",lambda *_:[{"symbol":"BTCUSDT"},{"symbol":"ETHUSDT"}])
    calls = []
    actual = engine.execute
    def execute(symbol):
        calls.append(symbol)
        return actual(symbol)
    monkeypatch.setattr(engine,"execute",execute)
    journal = engine.j.log
    def broken(kind, *args, **kwargs):
        if kind == "autopilot_order":
            raise OSError("simulation: outcome receipt unavailable after commit")
        return journal(kind,*args,**kwargs)
    monkeypatch.setattr(engine.j,"log",broken)
    assert await asyncio.to_thread(auto.tick)==[]
    assert calls==["BTCUSDT"]
    assert len(engine.ex.positions())==1
