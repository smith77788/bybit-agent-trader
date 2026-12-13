"""Журнал сделок и статистика: только факты из журнала, без сети."""
import json

import pytest
from aiohttp import web

from test_bot import settings  # noqa: F401  (фикстура)
from tradebot import trade_log
from tradebot.engine import Engine
from tradebot.exchange import PaperExchange
from tradebot.indicators import Candle
from tradebot.journal import Journal

DAY = 86400


def row(i, ts, kind, sym="", **d):
    return (i, ts, kind, sym, json.dumps(d))


def closed(i, ts, sym, side, entry, exit_, pnl, qty=1.0, reason="stop", created=None):
    return row(i, ts, "closed", sym, side=side, qty=qty, entry=entry, exit=exit_, closedPnl=pnl, reason=reason,
               updatedTime=int(ts * 1000), createdTime=int((created or ts - 60) * 1000),
               avgEntryPrice=entry, avgExitPrice=exit_)


def test_pairs_every_entry_shape_with_its_close():
    t0 = 1_800_000_000
    rows = [
        # сигнал бота: analysis → order(plan) → autopilot_order
        row(1, t0, "analysis", "BTCUSDT", regime="trend", note="пробой"),
        row(2, t0 + 1, "order", "BTCUSDT", mode="paper", link="tb-1",
            plan={"side": "Buy", "qty": 2, "entry": 100, "stop": 95, "t1": 105, "t2": 110}, result={"avgPrice": 100}),
        row(3, t0 + 1, "autopilot_order", "BTCUSDT", plan={}),
        # агент
        row(4, t0 + 5, "order", "ETHUSDT", source="agent", qty=1, side="Sell", price=50, stop=55, tp=40,
            reason="перекупленность", result={}),
        # ручной демо-ордер
        row(5, t0 + 9, "order", "SOLUSDT", source="manual_demo", side="Buy", qty=4, price=10, stop=9, tp=12,
            result={"avgPrice": 10}),
        closed(6, t0 + 100, "BTCUSDT", "Buy", 100, 110, 19.6, qty=2, reason="take_profit", created=t0 + 1),
        closed(7, t0 + 200, "ETHUSDT", "Sell", 50, 55, -5.1, reason="stop", created=t0 + 5),
        closed(8, t0 + 300, "SOLUSDT", "Buy", 10, 10.5, 1.9, qty=4, reason="manual", created=t0 + 9),
    ]
    tr = trade_log.build_trades(rows)
    assert [t.symbol for t in tr] == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    btc, eth, sol = tr
    assert (btc.source, btc.stop, btc.target, btc.exit_reason) == ("autopilot", 95, 110, "take_profit")
    assert btc.reason == "trend · пробой"
    assert btc.risk_usdt == pytest.approx(10) and btc.r == pytest.approx(1.96)
    assert (eth.source, eth.side, eth.reason, eth.r) == ("agent", "Sell", "перекупленность", pytest.approx(-1.02))
    assert (sol.source, sol.stop, sol.target) == ("manual_demo", 9, 12)
    assert sol.r == pytest.approx(1.9 / 4)


def test_unmatched_close_is_reported_without_inventing_r():
    t0 = 1_800_000_000
    # закрытие с живой биржи: side — сторона закрывающего ордера, входа в журнале нет
    rows = [row(1, t0, "closed", "XUSDT", side="Sell", qty=1, closedPnl=3.0, avgEntryPrice=10, avgExitPrice=13,
                updatedTime=t0 * 1000, createdTime=(t0 - 60) * 1000)]
    (t,) = trade_log.build_trades(rows)
    assert (t.side, t.source, t.stop, t.r, t.risk_usdt) == ("Buy", "unknown", None, None, None)
    s = trade_log.compute_stats([t])
    assert s["avg_r"] is None and s["r_trades"] == 0 and s["trades"] == 1


def test_old_unfilled_order_does_not_steal_later_close():
    t0 = 1_800_000_000
    rows = [
        row(1, t0, "order", "BTCUSDT", source="agent", side="Buy", qty=1, price=100, stop=90, tp=120),
        closed(2, t0 + 50, "BTCUSDT", "Buy", 100, 90, -10, created=t0),
        row(3, t0 + 1000, "order", "BTCUSDT", source="manual_demo", side="Buy", qty=1, price=100, stop=98, tp=104),
        closed(4, t0 + 2000, "BTCUSDT", "Buy", 100, 104, 4, created=t0 + 1000, reason="take_profit"),
    ]
    a, b = trade_log.build_trades(rows)
    assert (a.source, a.r) == ("agent", pytest.approx(-1))
    assert (b.source, b.r) == ("manual_demo", pytest.approx(2))


def _t(pnl, ts, r=None, source="agent"):
    return trade_log.Trade(id=0, symbol="X", side="Buy", qty=1, entry=1, exit=1, pnl=pnl, opened=ts - 1, closed=ts,
                           exit_reason="stop", source=source, reason="", stop=None, target=None, risk_usdt=None, r=r)


def test_stats_are_plain_arithmetic():
    t0 = 1_800_000_000 - 1_800_000_000 % DAY      # полночь UTC
    trades = [_t(10, t0 + 10, 1.0), _t(-5, t0 + 20, -0.5), _t(-5, t0 + 30, -0.5),
              _t(20, t0 + DAY + 10, 2.0), _t(0, t0 + 8 * DAY, None, "manual_demo")]
    s = trade_log.compute_stats(trades, base_equity=1000)
    assert (s["trades"], s["wins"], s["losses"], s["flat"]) == (5, 2, 2, 1)
    assert s["winrate_pct"] == pytest.approx(40)
    assert s["net_pnl"] == pytest.approx(20) and s["gross_profit"] == 30 and s["gross_loss"] == -10
    assert s["profit_factor"] == pytest.approx(3) and s["expectancy"] == pytest.approx(4)
    assert s["avg_r"] == pytest.approx(0.5) and s["r_trades"] == 4
    # кривая: 10, 5, 0, 20, 20 → пик 10, дно 0
    assert s["max_dd_usdt"] == pytest.approx(10) and s["max_dd_pct"] == pytest.approx(10 / 1010 * 100)
    assert (s["max_win_streak"], s["max_loss_streak"]) == (1, 2)
    assert [g["pnl"] for g in s["by_day"]] == [0, 20, 0]     # новые дни первыми
    assert s["by_day"][-1]["trades"] == 3
    assert sum(g["trades"] for g in s["by_week"]) == 5
    assert {g["source"]: g["trades"] for g in s["by_source"]} == {"agent": 4, "manual_demo": 1}
    assert s["best"]["pnl"] == 20 and s["worst"]["pnl"] == -5


def test_empty_journal():
    s = trade_log.compute_stats([])
    assert s["trades"] == 0 and s["winrate_pct"] is None and s["max_dd_usdt"] == 0
    assert "нет" in trade_log.stats_text({"days": None, "mode": "paper", "stats": s})


class Market:
    price = 100.0
    bars = []

    def last_price(self, _s):
        return self.price

    def candles(self, *_a):
        return list(self.bars)


def test_paper_trade_end_to_end(settings, monkeypatch):  # noqa: F811
    """Настоящий paper-брокер и сопровождение движка пишут вход и выход; отчёт видит сделку с R."""
    clock = [1_800_000_000.0]
    monkeypatch.setattr("tradebot.exchange.time.time", lambda: clock[0])
    monkeypatch.setattr("tradebot.engine.time.time", lambda: clock[0])
    monkeypatch.setattr("tradebot.journal.time.time", lambda: clock[0])
    market = Market()
    ex = PaperExchange(market, settings.data_dir / "paper.json", 1000, 10)
    eng = Engine(settings, ex=ex)
    clock[0] += 5
    res = ex.market_order("BTCUSDT", "Buy", 1, 95, 110, "demo")
    eng.j.log("order", "BTCUSDT", source="manual_demo", side="Buy", qty=1, price=res["avgPrice"], stop=95, tp=110,
              result=res)
    clock[0] += 120
    market.bars = [Candle(int((clock[0] - 60) * 1000), 100, 111, 99, 110, 10)]
    market.price = 110
    eng.manage()
    rep = trade_log.report(eng)
    (t,) = rep["recent"]
    pnl = 10 - (100 + 110) * 0.001
    assert t["pnl"] == pytest.approx(pnl) and t["exit_reason"] == "take_profit"
    assert (t["entry"], t["exit"], t["stop"], t["target"]) == (100, 110, 95, 110)
    assert t["r"] == pytest.approx(pnl / 5, abs=1e-4)
    assert rep["stats"]["winrate_pct"] == 100 and rep["stats"]["trades"] == 1
    assert "LONG" in trade_log.trades_text(rep) and "тейк-профит" in trade_log.trades_text(rep)
    assert "Winrate: 100.0%" in trade_log.stats_text(rep)


async def test_stats_endpoint(settings, aiohttp_client):  # noqa: F811
    class Eng:
        j = Journal(settings.data_dir / "j.sqlite")
        s = settings

        class ex:
            equity = staticmethod(lambda: 1000.0)
            positions = staticmethod(lambda: [])

    Eng.j.log("order", "BTCUSDT", source="agent", side="Buy", qty=1, price=100, stop=99, tp=103)
    import time
    now = time.time()
    Eng.j.log("closed", "BTCUSDT", side="Buy", qty=1, closedPnl=2.5, avgEntryPrice=100, avgExitPrice=102.5,
              updatedTime=int(now * 1000), createdTime=int(now * 1000), reason="manual")
    app = web.Application()
    trade_log.register_routes(app, Eng)
    client = await aiohttp_client(app)
    data = await (await client.get("/api/stats?days=7")).json()
    assert data["days"] == 7 and data["stats"]["trades"] == 1
    assert data["recent"][0]["r"] == pytest.approx(2.5)
    assert data["stats"]["max_dd_pct"] == 0
    bad = await (await client.get("/api/stats?days=abc&limit=x")).json()
    assert bad["days"] is None


async def test_stats_requires_telegram_signature(aiohttp_client, tmp_path):
    from test_terminal import header, terminal_app
    app, engine, _ = terminal_app(tmp_path)
    trade_log.register_routes(app, engine)
    client = await aiohttp_client(app)
    assert (await client.get("/api/stats")).status == 403
    data = await (await client.get("/api/stats", headers=header())).json()
    assert data["stats"]["trades"] == 0 and data["mode"] == "paper"
