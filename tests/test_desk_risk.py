"""Offline risk checks through the same entry points used in production."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from test_agent_webapp import Ex2
from test_bot import settings, synth  # noqa: F401
from tradebot import terminal
from tradebot.autopilot import Autopilot
from tradebot.desk import rules
from tradebot.engine import Engine
from tradebot.exchange import ExchangeError, PaperExchange
from tradebot.risk import OrderPlan
from tradebot.trader_agent import TraderAgent


@pytest.fixture
def market():
    return Ex2(synth(n=401, drift=0, vol=.004))


@pytest.fixture
def paper(settings, market):
    ex = PaperExchange(market, settings.data_dir / "test.json", 1000, settings.fee_bps)
    return TraderAgent(Engine(settings, ex))


def order(market, side="Buy"):
    price = market.last_price("BTCUSDT")
    sign = 1 if side == "Buy" else -1
    return dict(symbol="BTCUSDT", side=side, qty=.5, amount=50,
                stop=price * (1 - sign * .02), target=price * (1 + sign * .05))


def test_quantity_capped_by_volume_fees_and_gap(market):
    inst = market.instrument("BTCUSDT")
    def limit(vol, atr, risk):
        bars = [replace(b, volume=vol) for b in market.c[-20:]]
        return rules.limit(bars, 5, 100, 99, atr, 1000, 10, risk, inst)

    assert limit(10, 1, .5).qty == .1
    assert limit(10, 1, .5).participation == pytest.approx(1)
    with_fees = limit(1000, 1, .5)
    assert with_fees.qty < 5 and with_fees.loss <= 5
    gap = limit(1000, 20, 2)
    assert gap.gap <= 30 and gap.qty < 1 and gap.verdict == "GO SMALLER"
    assert limit(0, 1, .5) is None
    assert limit(float("nan"), 1, .5) is None


@pytest.mark.parametrize("bad", ["missing", "stale", "volume"])
def test_unreliable_series_never_triggers_new_order(bad, paper, market):
    req = order(market)
    if bad == "missing":
        market.c.pop(-5)
    elif bad == "stale":
        market.c.pop()
    else:
        market.c[-1].volume = float("nan")
    assert "error" in paper._analyze("BTCUSDT")
    assert "error" in paper._committee("BTCUSDT", "Buy", 90, 120)
    assert terminal.chart_data(market, "BTCUSDT", "60")["analysis"] is None
    with pytest.raises(ExchangeError):
        paper.e.analyze("BTCUSDT")
    with pytest.raises(terminal.InputError):
        terminal.preview(paper.e, paper, req)
    assert "rejected_by_RISK" in paper.run_tool("place_order", req)
    assert not paper.e.ex.positions()


def test_no_unfinished_bar_or_blind_discard_of_last_closed(paper, market):
    old = paper._analyze("BTCUSDT")
    last = market.c[-1]
    assert old["close"] == last.close
    market.c.append(replace(last, ts=last.ts + 3600000, close=last.close * 3))
    assert paper._analyze("BTCUSDT") == old


def test_fill_rechecks_halt_after_leverage(paper, market, monkeypatch):
    monkeypatch.setattr(paper.e.ex, "set_leverage_exact", lambda *_: paper.e.risk.halt("abort"))
    assert "rejected_by_RISK" in paper.run_tool("place_order", order(market))
    assert not paper.e.ex.positions()


@pytest.mark.parametrize("side", ["Buy", "Sell"])
def test_fill_rechecks_paper_price_and_stop_lock(side, paper, market, monkeypatch):
    req = order(market, side)
    px = market.last_price("BTCUSDT")
    with monkeypatch.context() as mp:
        mp.setattr(paper.e.ex, "set_leverage_exact", lambda *_: mp.setattr(market, "last_price", lambda _: px * 1.3))
        assert "rejected_by_RISK" in paper.run_tool("place_order", req)
        assert not paper.e.ex.positions()
    assert paper.run_tool("place_order", req)["ok"]
    assert "rejected_by_RISK" in paper.run_tool("place_order", req)
    assert "rejected_by_RISK" in paper.run_tool("set_tpsl", {"symbol": req["symbol"], "stop": 0})
    worse = px + 2 * (req["stop"] - px)
    assert "rejected_by_RISK" in paper.run_tool("set_tpsl", {"symbol": req["symbol"], "stop": worse})
    assert paper.e.ex.positions()[0].stop != worse


def test_manual_quote_rechecks_liquidity_and_mission(paper, market):
    quote = terminal.preview(paper.e, paper, order(market))
    assert quote.gap > quote.risk > quote.fees > 0
    market.c[-1].volume = 0
    with pytest.raises(terminal.InputError):
        terminal.fill_demo(paper.e, paper, quote)
    market.c[-1].volume = 100
    assert paper.start_template_mission(10, 100)["ok"]
    with pytest.raises(terminal.InputError):
        terminal.fill_demo(paper.e, paper, quote)
    assert not paper.e.ex.positions()


def mission_signal(market):
    req = order(market)
    return {"rule_signal": dict(side="Buy", stop=req["stop"], t2=req["target"], bar_ts=market.c[-1].ts)}


def test_stopped_mission_cannot_enter_as_chat_or_new_mission(paper, market, monkeypatch):
    assert paper.start_template_mission(10, 100)["ok"]
    monkeypatch.setattr(paper, "_rank_for_mission", lambda: [{"symbol": "BTCUSDT"}])
    def interrupt(symbol):
        paper.finish_mission("stopped", "test")
        assert paper.start_template_mission(10, 100)["ok"]
        return mission_signal(market)
    monkeypatch.setattr(paper, "_analyze", interrupt)
    assert not paper.mission_drive()
    assert not paper.e.ex.positions() and not paper.m.active().symbols


@pytest.mark.parametrize("mode", ["testnet", "live"])
def test_template_mission_does_not_cross_paper_boundary(mode, paper, market, monkeypatch):
    assert paper.start_template_mission(10, 100)["ok"]
    paper.e.s.mode = mode
    monkeypatch.setattr(paper, "_rank_for_mission", lambda: pytest.fail("unexpected scan"))
    assert not paper.mission_drive()
    paper.finish_mission("stopped", "test")
    assert "error" in paper.start_template_mission(10, 100)


def test_scanner_consumes_signal_once_even_after_close(paper, market, monkeypatch):
    e = paper.e
    price = market.last_price("BTCUSDT")
    def analyze(symbol, **kw):
        plan = OrderPlan(symbol, "Buy", .5, price, price*.98, price*1.03, price*1.05, price*.5, price*.01)
        return SimpleNamespace(plan=plan)
    monkeypatch.setattr(e, "analyze", analyze)
    auto = Autopilot(e, paper)
    monkeypatch.setattr(auto, "rank", lambda *_: [{"symbol": "BTCUSDT"}])
    auto.set_config({"enabled": True})
    assert auto.tick()
    assert e.ex.close_position("BTCUSDT")
    assert not auto.tick()
    assert not e.execute("BTCUSDT")[0]
    assert not e.ex.positions()
    assert e.j.count_today("order") == 1


def test_missing_or_negative_spread_not_admitted(paper, monkeypatch):
    monkeypatch.setattr(paper, "_scan", lambda *_: [
        {"symbol": s, "spread_bps": v} for s, v in [("A", None), ("B", -1), ("C", 2)]])
    assert [r["symbol"] for r in Autopilot(paper.e, paper).rank(3, 0, 8)] == ["C"]
    assert [r["symbol"] for r in paper._rank_for_mission()] == ["C"]
