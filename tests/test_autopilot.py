"""Тесты режима Автотрейдинга (autopilot): конфигурация, лимиты, тормоза, учёт позиций."""
import types

import pytest

from tradebot.autopilot import POS_PREFIX, Autopilot
from tradebot.engine import Engine
from tradebot.exchange import Position
from test_agent_webapp import Ex2
from test_bot import settings, synth  # noqa: F401


class FakePlan:
    def __init__(self, sym, side="Buy"):
        self.symbol, self.side, self.qty, self.stop, self.risk_usdt = sym, side, 1.0, 90.0, 2.0
        self.__dict__.setdefault("entry", 100.0)


@pytest.fixture
def auto(settings):
    ex = Ex2(synth())
    eng = Engine(settings, ex)
    agent = types.SimpleNamespace(_scan=lambda mt, lim: [
        {"symbol": "SOLUSDT", "chg24h_pct": 6.0, "range24h_pct": 8.0, "turnover_musd": 300, "spread_bps": 2.0},
        {"symbol": "BTCUSDT", "chg24h_pct": 1.0, "range24h_pct": 2.0, "turnover_musd": 900, "spread_bps": 1.0},
        {"symbol": "WIDEUSDT", "chg24h_pct": 9.0, "range24h_pct": 9.0, "turnover_musd": 80, "spread_bps": 50.0},
    ])
    ap = Autopilot(eng, agent)
    return ap, eng, ex


def test_config_clamped_and_persisted(auto):
    ap, eng, _ = auto
    cfg = ap.set_config({"enabled": True, "max_positions": 99, "scan_top": 999, "min_turnover_musd": 10})
    assert cfg["enabled"] is True
    assert cfg["max_positions"] <= eng.s.risk.max_open_positions
    assert cfg["scan_top"] <= 25
    assert ap.config()["min_turnover_musd"] == 10.0          # сохранилось
    assert ap.set_config({"junk": 1}) and "junk" not in ap.config()


def test_rank_filters_wide_spread_and_orders_by_score(auto):
    ap, _, _ = auto
    ranked = [r["symbol"] for r in ap.rank(top=5, min_turnover=50, max_spread=8.0)]
    assert "WIDEUSDT" not in ranked                          # широкий спред отсеян
    assert ranked[0] == "SOLUSDT"                            # больше момент/размах -> выше


def test_disabled_does_nothing(auto):
    ap, _, _ = auto
    ap.set_config({"enabled": False})
    assert ap.tick() == []


def test_halted_blocks(auto):
    ap, eng, _ = auto
    ap.set_config({"enabled": True})
    eng.risk.halt("test")
    assert ap.tick() == []


def test_opens_one_trade_and_marks_it(auto, monkeypatch):
    ap, eng, ex = auto
    ap.set_config({"enabled": True})
    monkeypatch.setattr(eng, "analyze", lambda s, with_committee=True: types.SimpleNamespace(plan=object()))
    opened = {}
    def fake_exec(sym):
        p = FakePlan(sym)
        opened["sym"] = sym
        return p, []
    monkeypatch.setattr(eng, "execute", fake_exec)
    msgs = ap.tick()
    assert len(msgs) == 1 and opened["sym"] == "SOLUSDT"
    assert eng.j.get(POS_PREFIX + "SOLUSDT")                 # помечено как autopilot-позиция
    assert eng.j.count_today("autopilot_order") == 1


def test_respects_max_positions(auto, monkeypatch):
    ap, eng, ex = auto
    ap.set_config({"enabled": True, "max_positions": 1})
    ex.pos = [Position("SOLUSDT", "Buy", 1, 100, 90, 120)]
    eng.j.set(POS_PREFIX + "SOLUSDT", 1)                     # уже есть автопозиция
    monkeypatch.setattr(eng, "analyze", lambda s, **k: types.SimpleNamespace(plan=object()))
    monkeypatch.setattr(eng, "execute", lambda s: (FakePlan(s), []))
    assert ap.tick() == []                                   # лимит исчерпан


def test_cleanup_clears_closed(auto):
    ap, eng, ex = auto
    eng.j.set(POS_PREFIX + "SOLUSDT", 1)
    eng.j.log("autopilot_order", "SOLUSDT")
    ap.cleanup([])                                           # позиций нет -> метка снимается
    assert not eng.j.get(POS_PREFIX + "SOLUSDT")


def test_status_shape(auto):
    ap, _, _ = auto
    ap.set_config({"enabled": True})
    st = ap.status()
    assert st["enabled"] is True and "positions" in st and "orders_today" in st
