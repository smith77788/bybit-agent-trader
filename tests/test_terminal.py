"""Испытания закрытой версии с локальными котировками, без реальных заявок."""
import asyncio
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from test_agent_webapp import make_init_data
from test_bot import synth
from tradebot import terminal, webapp
from tradebot.config import Settings
from tradebot.engine import Engine, INTERVAL_MIN
from tradebot.exchange import Instrument, PaperExchange
from tradebot.trader_agent import TraderAgent


class Quotes:
    prices = {"BTCUSDT": 67431.2, "ETHUSDT": 3241.55, "SOLUSDT": 147.88, "XRPUSDT": .54,
              "DOGEUSDT": .13, "LINKUSDT": 17.321, "AVAXUSDT": 26.11, "LTCUSDT": 74.22}
    calls = 0

    def tickers(self):
        self.calls += 1
        return [{"symbol": s, "lastPrice": str(p), "price24hPcnt": str(change),
                 "turnover24h": str(2_100_000_000 / (i+1)**2), "fundingRate": ".0001",
                 "highPrice24h": str(p*1.012), "lowPrice24h": str(p*.966),
                 "markPrice": str(p + 1), "indexPrice": str(p - 1),
                 "openInterest": str(1200+i), "openInterestValue": str(250_000+i*1_500),
                 "nextFundingTime": str(int((time.time()+3600)*1000))}
                for i, ((s, p), change) in enumerate(zip(self.prices.items(),
                          [.0247, .0139, -.0172, .0055, -.0332, .0182, .0405, -.0033]))]

    def candles(self, symbol, iv, limit):
        px = self.last_price(symbol)
        bars = synth(min(limit, 1800), .00014, .002, seed=7, start=px, step_ms=INTERVAL_MIN[iv]*60000)
        ratio = px / bars[-1].close
        for i, bar in enumerate(bars):
            bar.open *= ratio
            bar.close *= ratio
            bar.high *= ratio
            bar.low *= ratio
            bar.volume = 50 + (i * 71 % 115) + abs(bar.open - bar.close)/px*60000
        return bars

    def instrument(self, symbol):
        return Instrument(symbol, .001, .001, .01, 5)

    def last_price(self, symbol):
        return self.prices[symbol]

    def orderbook(self, symbol, depth):
        px = self.last_price(symbol)
        return {"ts": int(time.time() * 1000),
                **{side: [[round(px + sign * i / 10, 2), i * 2] for i in range(1, depth)]
                   for side, sign in (("b", -1), ("a", 1))}}


async def no_book_network(_book):
    await asyncio.Event().wait()


def terminal_app(tmp, *, book_connect=no_book_network):
    s = Settings(telegram_token="test-local", allowed_user_ids={42, 43}, data_dir=tmp)
    ex = PaperExchange(Quotes(), tmp / "paper.json", 1000, s.fee_bps)
    engine = Engine(s, ex)
    agent = TraderAgent(engine)
    app = webapp.build_app(s, engine, agent, AsyncMock(), "test_bot", book_connect=book_connect)
    return app, engine, agent


def header(uid=42):
    return {"X-Init-Data": make_init_data("test-local", uid)}


@pytest.fixture
async def desk(aiohttp_client, tmp_path):
    app, engine, agent = terminal_app(tmp_path)
    return await aiohttp_client(app), engine, agent


ORDER = dict(symbol="ETHUSDT", side="Buy", amount=100, stop=3200, target=3350)


async def test_favorites_and_feed(desk):
    client, engine, _ = desk
    for path in ("markets", "favorites", "lab", "book"):
        assert (await client.get("/api/"+path)).status == 403
    assert (await client.post("/api/favorites", json={"symbols": ["ETHUSDT"]}, headers=header())).status == 200
    for uid, expected in ((42, ["ETHUSDT"]), (43, [])):
        assert (await (await client.get("/api/favorites", headers=header(uid))).json())["symbols"] == expected
        data = await (await client.get("/api/markets", headers=header(uid))).json()
        assert data["tickers"][0]["symbol"] == "BTCUSDT"
    assert engine.ex.m.calls == 1
    book = await (await client.get("/api/book?symbol=BTCUSDT", headers=header())).json()
    assert len(book["bids"]) == 12 and book["asks"][0][0] > book["bids"][0][0]
    chart = await (await client.get("/api/chart?symbol=SOLUSDT", headers=header())).json()
    assert chart["candles"][-1]["volume"] and chart["analysis"]["close_time"] <= time.time()


async def test_confirm_only_once(desk):
    client, engine, _ = desk
    q = await (await client.post("/api/demo/preview", json=ORDER, headers=header())).json()
    assert not engine.ex.positions() and q["risk"] <= 5
    data = {"token": q["token"]}
    assert (await client.post("/api/demo/confirm", json=data, headers=header(43))).status == 400
    res = await asyncio.gather(*(client.post("/api/demo/confirm", json=data, headers=header()) for _ in range(2)))
    assert sorted(x.status for x in res) == [200, 400]
    assert engine.j.count_today("order") == 1
    pos, = engine.ex.positions()
    assert pos.side == "Buy" and pos.stop == 3200 and pos.take_profit == 3350
    assert (await client.post("/api/close", json={"symbol": "ETHUSDT"}, headers=header())).status == 200
    assert not engine.ex.positions()


@pytest.mark.parametrize("param", [dict(stop=3300), dict(amount="NaN"), dict(target=-5), dict(amount=600),
                                   dict(amount=0), dict(side="Other"), dict(target=3245)])
async def test_reject_invalid_orders(desk, param):
    client, engine, _ = desk
    r = await client.post("/api/demo/preview", json={**ORDER, **param}, headers=header())
    assert r.status == 400
    assert not engine.ex.positions()


async def test_quote_expiration_and_stop(desk):
    _, e, ag = desk
    q = terminal.preview(e, ag, ORDER)
    with pytest.raises(terminal.InputError):
        terminal.fill_demo(e, ag, replace(q, expires=0))
    e.risk.halt("test")
    with pytest.raises(terminal.InputError):
        terminal.fill_demo(e, ag, q)
    assert not e.ex.positions()


@pytest.mark.parametrize("mode", ["testnet", "live"])
async def test_demo_is_paper_only(desk, mode):
    client, engine, _ = desk
    q = await (await client.post("/api/demo/preview", json=ORDER, headers=header())).json()
    engine.s.mode = mode
    assert (await client.post("/api/demo/preview", json=ORDER, headers=header())).status == 400
    assert (await client.post("/api/demo/confirm", json=q, headers=header())).status == 400
    assert not engine.ex.positions()


async def test_lab_shared_lock_and_restore(desk):
    client, engine, _ = desk
    async with engine.history_lock:
        assert (await client.post("/api/lab", json={"symbol": "ETHUSDT"}, headers=header())).status == 409
    r = await (await client.post("/api/lab", json={"symbol": "ETHUSDT"}, headers=header())).json()
    assert r["symbol"] == "ETHUSDT" and len(r["report"]["trials"]) == 7
    assert (await (await client.get("/api/lab", headers=header())).json())["report"] == r["report"]
    assert not engine.ex.positions()


async def test_short_fixed_qty_and_price_limit(desk):
    _, e, ag = desk
    q = terminal.preview(e, ag, {**ORDER, "side": "Sell", "stop": 3290, "target": 3130})
    e.ex.m.prices = {**e.ex.m.prices, q.symbol: q.entry + 8}
    with pytest.raises(terminal.InputError):
        terminal.fill_demo(e, ag, q)
    assert not e.ex.positions()
    e.ex.m.prices[q.symbol] = q.entry + 0.1
    terminal.fill_demo(e, ag, q)
    pos, = e.ex.positions()
    assert pos.qty == q.qty and pos.side == "Sell"


async def test_operator_activity(desk):
    client, engine, _ = desk
    q = await (await client.post("/api/demo/preview", json=ORDER, headers=header())).json()
    data = {"token": q["token"]}
    for status in (200, 400):
        response = await client.post("/api/demo/confirm", json=data, headers=header())
        assert response.status == status
    for uid in (42, 43):
        state = await (await client.get("/api/state", headers=header(uid))).json()
        assert [a["status"] for a in state["activity"]] == ["rejected", "ok"]
        assert all(a["mine"] == (uid == 42) and "actor" not in a for a in state["activity"])
    logs = engine.j.recent(("operator",))
    assert len(logs) == 4 and all(q["token"] not in row[3] for row in logs)


async def test_observed_calls(desk):
    from tradebot.agents import CommitteeResult

    client, engine, _ = desk
    assert not engine.agent_events
    engine.record_committee(CommitteeResult("GO", 1, "rules"))
    assert not engine.agent_events
    engine.record_committee(CommitteeResult("NO_GO", 0, "error", by_llm=True))
    assert engine.agent_events["committee"]["status"] == "без вердикта"
    engine.record_committee(CommitteeResult("NO_GO", 0, "normal", by_llm=True, received_verdict=True))
    engine.record_agent("chat", "получен ответ")
    state = await (await client.get("/api/state", headers=header())).json()
    assert state["agent_events"]["committee"]["status"] == "NO_GO"
    assert state["agent_events"]["chat"]["time"] <= time.time()
    assert not engine.ex.positions()



async def test_market_context_uses_same_ticker_snapshot_and_preserves_missing_values(desk, monkeypatch):
    client, engine, _ = desk
    current = engine.ex.m.tickers()
    current[0]["openInterest"] = "0"
    current[0]["fundingRate"] = "-0.000075"
    current[1].update(markPrice="Infinity", indexPrice="0", openInterest="-9",
                      openInterestValue="NaN", fundingRate="missing", nextFundingTime="1000")
    simulated = iter([current])
    reads = 0

    def tickers():
        nonlocal reads
        reads += 1
        return next(simulated)

    monkeypatch.setattr(engine.ex.m, "tickers", tickers)
    first = await client.get("/api/markets", headers=header())
    second = await client.get("/api/markets", headers=header(43))
    assert first.status == second.status == 200
    data = await first.json()
    assert data == await second.json()
    assert reads == 1
    by_symbol = {ticker["symbol"]: ticker for ticker in data["tickers"]}
    assert by_symbol["BTCUSDT"]["context"] == {
        "mark": current[0]["markPrice"], "index": current[0]["indexPrice"],
        "open_interest": "0", "open_interest_value": "250000",
        "funding": "-0.000075", "next_funding_ms": int(current[0]["nextFundingTime"]),
    }
    assert by_symbol["ETHUSDT"]["context"] == {
        "mark": None, "index": None, "open_interest": None,
        "open_interest_value": None, "funding": None, "next_funding_ms": None,
    }
    assert not engine.ex.positions()


@pytest.mark.parametrize(("side", "fill"), [("Buy", 3350.0), ("Sell", 3350.0)])
async def test_paper_close_response_matches_committed_fill(desk, side, fill):
    client, engine, _ = desk
    ex = engine.ex
    entry, qty = 3241.55, .1
    ex.market_order("ETHUSDT", side, qty, 3200 if side == "Buy" else 3400, 3500, "first")
    p, = ex.positions()
    body = {"symbol": p.symbol, "opened": p.opened}
    assert (await client.post("/api/close", json=body)).status == 403
    assert (await client.post("/api/close", json={**body, "opened": p.opened + 1},
                              headers=header())).status == 409
    ex.m.prices = {**ex.m.prices, p.symbol: fill}
    closed = await client.post("/api/close", json=body, headers=header())
    data = await closed.json()
    assert closed.status == 200 and data["status"] == "filled" and data["ok"]
    receipt = data["receipt"]
    fee = (entry + fill) * qty * ex.fee
    expected = (fill - entry) * qty * (1 if side == "Buy" else -1) - fee
    assert receipt == {"symbol": p.symbol, "qty": qty, "entry": entry, "exit": fill,
                       "fee_usdt": pytest.approx(fee), "fee_estimated": False, "pnl": pytest.approx(expected)}
    assert not ex.positions()
    reopened = PaperExchange(ex.m, engine.s.data_dir / "paper.json", 1000, engine.s.fee_bps)
    assert reopened.closed_pnl(1)[0]["closedPnl"] == pytest.approx(expected)
    assert (await client.post("/api/close", json=body, headers=header())).status == 409


async def test_paper_close_rolls_back_when_snapshot_cannot_save(desk, monkeypatch):
    _, engine, _ = desk
    ex = engine.ex
    ex.market_order("ETHUSDT", "Buy", .1, 3200, 3500, "first")

    def fail():
        raise OSError("fake snapshot failure")

    monkeypatch.setattr(ex, "_save", fail)
    with pytest.raises(OSError, match="fake snapshot failure"):
        ex.close_position_receipt("ETHUSDT")
    assert [p.symbol for p in ex.positions()] == ["ETHUSDT"]
    assert ex.closed_pnl() == []


async def test_paper_close_with_snapshot_cannot_fall_through_to_live(desk, monkeypatch):
    client, engine, _ = desk
    engine.s.mode = "live"
    called = []
    monkeypatch.setattr(engine.ex, "close_position", lambda sym: called.append(sym) or True)
    assert (await client.post("/api/close", json={"symbol": "ETHUSDT", "opened": 123},
                              headers=header())).status == 400
    assert called == []
    r = await client.post("/api/close", json={"symbol": "ETHUSDT"}, headers=header())
    assert await r.json() == {"ok": True, "status": "submitted"}
    assert called == ["ETHUSDT"]
