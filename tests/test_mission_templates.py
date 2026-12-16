"""Тесты шаблонных миссий «возьми X → сделай Y» и правило-движка (без Claude)."""
import time

import pytest

from tradebot.engine import Engine
from tradebot.exchange import Position
from tradebot.trader_agent import TraderAgent
from test_agent_webapp import Ex2
from test_bot import settings, synth  # noqa: F401


@pytest.fixture
def agent(settings):
    ex = Ex2(synth(drift=0.0, vol=0.004))
    return TraderAgent(Engine(settings, ex)), ex


def test_start_template_mission_ok(agent):
    ag, _ = agent
    res = ag.start_template_mission(10, 100, days=7)
    assert res["ok"] and res["budget"] == 10 and res["target"] == 100
    m = ag.m.active()
    assert m and m.status == "active" and m.budget == 10 and m.target == 100


def test_start_template_mission_rejects(agent):
    ag, _ = agent
    assert "error" in ag.start_template_mission(10, 10)          # цель не больше бюджета
    assert "error" in ag.start_template_mission(0, 100)          # нулевой бюджет
    assert "error" in ag.start_template_mission(10_000, 100_000)  # бюджет больше лимита
    assert ag.start_template_mission(5, 50)["ok"]
    assert "error" in ag.start_template_mission(10, 100)          # уже есть активная


def test_mission_drive_opens_within_budget(agent, monkeypatch):
    ag, ex = agent
    ag.start_template_mission(10, 100)
    px = ex.last_price("X")
    monkeypatch.setattr(ag, "_rank_for_mission", lambda *a, **k: [{"symbol": "SOLUSDT"}])
    monkeypatch.setattr(ag, "_analyze", lambda sym, interval=None: {
        "rule_signal": {"side": "Buy", "stop": px * 0.98, "t2": px * 1.05}})
    msgs = ag.mission_drive()
    assert msgs and "Миссия" in msgs[0]
    m = ag.m.active()
    assert "SOLUSDT" in m.symbols                       # сделка привязана к миссии
    pos = ex.positions()
    sol = next(p for p in pos if p.symbol == "SOLUSDT")
    # максимальный убыток по стопу не больше бюджета миссии
    assert (sol.entry - sol.stop) * sol.qty <= 10 + 1e-6


def test_mission_drive_waits_when_position_open(agent, monkeypatch):
    ag, ex = agent
    ag.start_template_mission(10, 100)
    m = ag.m.active()
    m.symbols = ["BTCUSDT"]
    ag.m.save(m)
    ex.pos = [Position("BTCUSDT", "Buy", 1.0, 100.0, 98.0, 110.0)]
    called = {"rank": False}
    monkeypatch.setattr(ag, "_rank_for_mission",
                        lambda *a, **k: called.__setitem__("rank", True) or [])
    assert ag.mission_drive() == []
    assert called["rank"] is False                      # не ищет новую пару, пока держит позицию


def test_mission_drive_stops_when_budget_exhausted(agent, monkeypatch):
    ag, ex = agent
    ag.start_template_mission(10, 100)
    m = ag.m.active()
    m.realized = -10.0                                  # бюджет исчерпан
    ag.m.save(m)
    monkeypatch.setattr(ag, "_rank_for_mission", lambda *a, **k: [{"symbol": "SOLUSDT"}])
    assert ag.mission_drive() == []


def test_mission_api_presets_filtered(settings):
    from tradebot import mission_api
    ex = Ex2(synth())
    ag = TraderAgent(Engine(settings, ex))
    ag.s.mission_max_budget = 15
    # пресеты фильтруются по лимиту бюджета
    allowed = [p for p in mission_api.PRESETS if p["budget"] <= ag.s.mission_max_budget]
    assert {p["budget"] for p in allowed} == {5, 10}


def test_legacy_directional_off_blocks_missions(settings, monkeypatch):
    """В проде (LEGACY_DIRECTIONAL=0) старый бот не открывает направленных сделок."""
    import dataclasses
    s = dataclasses.replace(settings, legacy_directional=False)
    ex = Ex2(synth(drift=0.0, vol=0.004))
    ag = TraderAgent(Engine(s, ex))
    assert "Omni-Quant" in ag.start_template_mission(10, 100)["error"]
    assert ag.mission_drive() == []
    assert ex.positions() == []


def test_load_defaults_legacy_directional_off(monkeypatch, tmp_path):
    from tradebot import config
    monkeypatch.delenv("LEGACY_DIRECTIONAL", raising=False)
    assert config.load(tmp_path / "none.env").legacy_directional is False
    monkeypatch.setenv("LEGACY_DIRECTIONAL", "1")
    assert config.load(tmp_path / "none.env").legacy_directional is True
