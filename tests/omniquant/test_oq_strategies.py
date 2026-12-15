from __future__ import annotations

import math
from decimal import Decimal as D

import numpy as np
import pytest

from oq_fakes import PERP, SPOT, book_msg
from test_oq_execution import OPEN_STORES, _close_stores, make_stack  # noqa: F401
from omniquant.config import Settings
from omniquant.core.math.fees import FeeBook, FeeRate
from omniquant.core.market_data.vpin import VPIN
from omniquant.core.types import Category, Instrument, Side, TickerSnapshot
from omniquant.execution.state_machine import CycleState
from omniquant.ml.signals import FillSignals, FundingHistory, FundingSignals, heuristic_persistence
from omniquant.strategies.base import MarketContext
from omniquant.strategies.funding import DeltaNeutralFundingStrategy
from omniquant.strategies.market_maker import avellaneda_stoikov
from omniquant.strategies.pairs import KalmanPairsArbitrageStrategy, engle_granger, half_life
from omniquant.strategies.triangular import (TriangularArbitrageStrategy, bellman_ford_cycles, build_edges,
                                             triangles)

FEES = FeeBook({Category.SPOT: FeeRate(D("0.001"), D("0.001")), Category.LINEAR: FeeRate(D("0.0002"), D("0.00055"))})
NOW = 1_800_000_000_000


def ctx_for(s, settings=None, equity=D(100_000)) -> MarketContext:
    return MarketContext(settings or Settings(min_24h_turnover_usdt=1e6, max_spread_bps=5), s.ex.registry,
                         s.ex.books, FEES, s.router.latency, s.router.cb, s.router.state, s.ex, s.store,
                         equity=equity, available=equity, clock_ms=lambda: NOW)


# ------------------------------------------------------------------ funding
def test_heuristic_persistence():
    assert heuristic_persistence([0.0001] * 30, 0.00005, 3, 0.0001) > 0.8
    assert heuristic_persistence([0.0001, -0.0002] * 15, 0.00005, 3, 0.0001) < 0.2
    assert heuristic_persistence([0.0001] * 30, 0.00005, 3, 0.00001) == 0.0


async def test_funding_scan_admits_carry_and_rejects_negative(tmp_path):
    s = await make_stack(tmp_path)
    ctx = ctx_for(s)
    hist = FundingHistory()
    for i in range(30):
        hist.add("ETHUSDT", NOW - (30 - i) * 8 * 3_600_000, 0.0015)
    strat = DeltaNeutralFundingStrategy(ctx, FundingSignals(hist, 3))
    # 0.15 %/8h: enough to pay 0.1 % spot fees both ways plus perp taker fees within K=3 settlements
    tick = lambda cat, rate, bid, ask: TickerSnapshot(cat, "ETHUSDT", D(bid), D(ask), D(ask), D(10**9),
                                                     D(str(rate)), NOW + 3_600_000)
    ctx.tickers = {(Category.SPOT, "ETHUSDT"): tick(Category.SPOT, 0, "3000.00", "3000.01"),
                   (Category.LINEAR, "ETHUSDT"): tick(Category.LINEAR, 0.0015, "3001.50", "3001.51")}
    opps = await strat.scan(D(5_000), {})
    assert len(opps) == 1
    o = opps[0]
    assert o.ev.admitted and o.ev.net_ev_bps > 5 and o.plan["prob"] > 0.6
    assert o.notional_usdt <= D(5_000)
    ctx.tickers[(Category.LINEAR, "ETHUSDT")] = tick(Category.LINEAR, -0.0004, "3001.50", "3001.51")
    assert await strat.scan(D(5_000), {}) == []
    # executing the admitted plan ends hedged and delta neutral
    ctx.tickers[(Category.LINEAR, "ETHUSDT")] = tick(Category.LINEAR, 0.0015, "3001.50", "3001.51")
    c = await strat.execute(o)
    assert c.state is CycleState.HEDGED
    assert abs(s.fx.net_position("spot") + s.fx.net_position("linear")) < PERP.step


async def test_funding_exit_when_rate_flips(tmp_path):
    s = await make_stack(tmp_path)
    ctx = ctx_for(s)
    hist = FundingHistory()
    for i in range(30):
        hist.add("ETHUSDT", NOW - (30 - i) * 8 * 3_600_000, 0.0015)
    strat = DeltaNeutralFundingStrategy(ctx, FundingSignals(hist, 3))
    t = lambda cat, rate: TickerSnapshot(cat, "ETHUSDT", D("3001.50"), D("3001.51"), D("3001.5"), D(10**9),
                                         D(str(rate)), NOW + 3_600_000)
    ctx.tickers = {(Category.SPOT, "ETHUSDT"): t(Category.SPOT, 0), (Category.LINEAR, "ETHUSDT"): t(Category.LINEAR, 1.5e-3)}
    c = await strat.execute((await strat.scan(D(5_000), {}))[0])
    ctx.tickers[(Category.LINEAR, "ETHUSDT")] = t(Category.LINEAR, -1e-4)
    s.fx.behaviour[("spot", "X")] = "fill"
    # a single mildly negative print while the cycle is still under water (fees not yet earned): hold
    await strat.manage([c], [])
    assert c.state is CycleState.HEDGED
    # once received funding covers the exit, the same signal exits passively in profit
    await s.store.funding_payment(c.cycle_id, "ETHUSDT", D("0.0015"), D(1), D(100), NOW)
    await strat.manage([c], [])
    assert c.state is CycleState.CLOSED and s.fx.net_position("linear") == 0


async def test_funding_sustained_negative_exits_even_at_a_loss(tmp_path):
    s = await make_stack(tmp_path)
    ctx = ctx_for(s)
    hist = FundingHistory()
    for i in range(30):
        hist.add("ETHUSDT", NOW - (30 - i) * 8 * 3_600_000, 0.0015)
    strat = DeltaNeutralFundingStrategy(ctx, FundingSignals(hist, 3))
    t = lambda cat, rate: TickerSnapshot(cat, "ETHUSDT", D("3001.50"), D("3001.51"), D("3001.5"), D(10**9),
                                         D(str(rate)), NOW + 3_600_000)
    ctx.tickers = {(Category.SPOT, "ETHUSDT"): t(Category.SPOT, 0), (Category.LINEAR, "ETHUSDT"): t(Category.LINEAR, 1.5e-3)}
    c = await strat.execute((await strat.scan(D(5_000), {}))[0])
    hist.add("ETHUSDT", NOW + 1, -2e-4)
    hist.add("ETHUSDT", NOW + 2, -2e-4)
    ctx.tickers[(Category.LINEAR, "ETHUSDT")] = t(Category.LINEAR, -1e-4)
    s.fx.behaviour[("spot", "X")] = "fill"
    await strat.manage([c], [])                 # bleeding every settlement: cut it
    assert c.state is CycleState.CLOSED


# ------------------------------------------------------------------ pairs
def test_engle_granger_and_half_life():
    rng = np.random.default_rng(11)
    x = np.cumsum(rng.normal(0, 0.01, 3000)) + 4
    ou = np.zeros(3000)
    for i in range(1, 3000):
        ou[i] = 0.95 * ou[i - 1] + rng.normal(0, 0.002)
    y = 0.5 + 1.3 * x + ou
    beta, p, resid = engle_granger(y, x)
    assert beta == pytest.approx(1.3, abs=0.02) and p < 0.01
    assert half_life(resid) == pytest.approx(-math.log(2) / math.log(0.95), rel=0.3)
    _, p_rw, _ = engle_granger(np.cumsum(rng.normal(0, 0.01, 3000)), x)
    assert p_rw > 0.05


async def test_pairs_selection_finds_cointegrated_pair(tmp_path):
    s = await make_stack(tmp_path)
    a = Instrument(Category.LINEAR, "AAAUSDT", "AAA", "USDT", D("0.001"), D("0.1"), D("0.1"), D(10**6), D(5),
                   funding_interval_min=480)
    b = Instrument(Category.LINEAR, "BBBUSDT", "BBB", "USDT", D("0.001"), D("0.1"), D("0.1"), D(10**6), D(5),
                   funding_interval_min=480)
    c_ = Instrument(Category.LINEAR, "CCCUSDT", "CCC", "USDT", D("0.001"), D("0.1"), D("0.1"), D(10**6), D(5),
                    funding_interval_min=480)
    s.ex.registry.update([a, b, c_])
    ctx = ctx_for(s)
    strat = KalmanPairsArbitrageStrategy(ctx, {}, min_samples=500, min_corr=0.5)
    rng = np.random.default_rng(3)
    x = np.cumsum(rng.normal(0, 0.002, 1500)) + math.log(10)
    ou = np.zeros(1500)
    for i in range(1, 1500):
        ou[i] = 0.9 * ou[i - 1] + rng.normal(0, 0.0008)
    y = 1.1 * x + ou - 0.2
    z = np.cumsum(rng.normal(0, 0.002, 1500)) + math.log(5)
    for sym, series in (("AAAUSDT", y), ("BBBUSDT", x), ("CCCUSDT", z)):
        strat.seed(sym, [(i * 1000, float(math.exp(v))) for i, v in enumerate(series)])
    strat.universe = [a, b, c_]
    strat.select_pairs()
    assert list(strat.pairs) == ["AAAUSDT/BBBUSDT"]
    pm = strat.pairs["AAAUSDT/BBBUSDT"]
    assert pm.last is not None and pm.last.beta == pytest.approx(1.1, abs=0.15)
    assert pm.hurst < 0.45 and pm.half_life_s < 60


# ------------------------------------------------------------------ market making
def test_avellaneda_stoikov_inventory_skew():
    r0, d0 = avellaneda_stoikov(100.0, 0.01, 0.0, 5.0, 0.1, 1.5, 60)
    r_long, _ = avellaneda_stoikov(100.0, 0.01, 0.8, 5.0, 0.1, 1.5, 60)
    r_short, _ = avellaneda_stoikov(100.0, 0.01, -0.8, 5.0, 0.1, 1.5, 60)
    assert r0 == 100.0 and r_long < r0 < r_short                # long inventory → quote lower to sell it
    expected = (0.1 * 25 * 60 + (2 / 0.1) * math.log(1 + 0.1 / 1.5)) * 0.01
    assert d0 == pytest.approx(expected)


def test_fill_signals_heuristic_flags_toxic_flow():
    fs = FillSignals()
    _, calm, _ = fs.evaluate("X", {"vpin": 0.2, "ofi_z_5": 0.5, "spread_ticks": 1})
    _, toxic, _ = fs.evaluate("X", {"vpin": 0.9, "ofi_z_5": 3.5, "spread_ticks": 1})
    assert calm < 0.3 < 0.6 < toxic
    v = VPIN(100, 10)
    for _ in range(20):
        v.add_trade(100, True)
    assert v.value == 1.0


# ------------------------------------------------------------------ triangular
def _insts():
    btc = Instrument(Category.SPOT, "BTCUSDT", "BTC", "USDT", D("0.01"), D("0.000001"), D("0.000001"), D(100), D(1))
    eth = Instrument(Category.SPOT, "ETHUSDT", "ETH", "USDT", D("0.01"), D("0.0001"), D("0.0001"), D(10_000), D(1))
    ethbtc = Instrument(Category.SPOT, "ETHBTC", "ETH", "BTC", D("0.000001"), D("0.0001"), D("0.0001"), D(10_000),
                        D("0.00001"))
    return btc, eth, ethbtc


def test_bellman_ford_detects_negative_cycle():
    btc, eth, ethbtc = _insts()
    # USDT→BTC at 60000, BTC→ETH at 0.04 BTC/ETH, ETH→USDT at 2460: 1/60000/0.04*2460 = 1.025 before fees
    prices = {"BTCUSDT": (59_999.0, 60_000.0), "ETHBTC": (0.03999, 0.04), "ETHUSDT": (2460.0, 2460.1)}
    edges = build_edges([btc, eth, ethbtc], prices, {})
    cycles = bellman_ford_cycles(edges, "USDT") + triangles(edges, "USDT")
    paths = {tuple(e.dst for e in c) for c in cycles}
    assert ("BTC", "ETH", "USDT") in paths
    fair = {"BTCUSDT": (59_999.0, 60_000.0), "ETHBTC": (0.03999, 0.04), "ETHUSDT": (2399.0, 2400.0)}
    assert not triangles(build_edges([btc, eth, ethbtc], fair, {s: 0.001 for s in fair}), "USDT")


async def test_triangular_scan_and_execute(tmp_path):
    s = await make_stack(tmp_path)
    btc, eth, ethbtc = _insts()
    s.ex.registry.update([btc, eth, ethbtc])
    books = s.ex.books
    books.on_message("spot", book_msg("spot", "BTCUSDT", 59_999.0, 60_000.0, size=5))
    msg = book_msg("spot", "ETHBTC", 0.0399, 0.04, size=100)
    msg["data"]["b"] = [[f"{0.0399 - i * 0.000001:.6f}", "100"] for i in range(20)]
    msg["data"]["a"] = [[f"{0.04 + i * 0.000001:.6f}", "100"] for i in range(20)]
    books.on_message("spot", msg)
    books.on_message("spot", book_msg("spot", "ETHUSDT", 2460.0, 2460.01, size=100))
    ctx = ctx_for(s)
    ctx.tickers = {(Category.SPOT, sym): TickerSnapshot(Category.SPOT, sym, D(str(b)), D(str(a)), D(str(a)), D(10**9))
                   for sym, (b, a) in {"BTCUSDT": (59_999.0, 60_000.0), "ETHBTC": (0.0399, 0.04),
                                       "ETHUSDT": (2460.0, 2460.01)}.items()}
    strat = TriangularArbitrageStrategy(ctx)
    opps = await strat.scan(D(2_000), {})
    assert opps and opps[0].key == "USDT→BTC→ETH→USDT"
    assert opps[0].ev.net_ev_bps > 100
    s.fx.prices.update({"BTCUSDT": (D("59999"), D("60000")), "ETHBTC": (D("0.0399"), D("0.04")),
                        "ETHUSDT": (D("2460"), D("2460.01"))})
    c = await strat.execute(opps[0])
    assert c.state is CycleState.CLOSED
    assert [t[1] for t in await s.store.transitions(c.cycle_id)][-1] == "CLOSED"
    assert c.realized_pnl > 0


async def test_triangular_shortfall_liquidates_to_usdt(tmp_path):
    s = await make_stack(tmp_path)
    btc, eth, ethbtc = _insts()
    s.ex.registry.update([btc, eth, ethbtc])
    from omniquant.execution.state_machine import Cycle, Leg
    from omniquant.core.ids import CycleIdFactory
    s.fx.prices.update({"BTCUSDT": (D("59999"), D("60000")), "ETHBTC": (D("0.0399"), D("0.04")),
                        "ETHUSDT": (D("2460"), D("2460.01"))})
    s.ex.books.on_message("spot", book_msg("spot", "BTCUSDT", 59_999.0, 60_000.0, size=5))
    s.fx.behaviour[("spot", "H")] = "none"                  # second leg (BTC→ETH) never fills
    cid = CycleIdFactory().new("tri")
    c = Cycle(cid, "triangular", CycleState.INIT,
              [Leg(1, Category.SPOT, "BTCUSDT", Side.BUY, D("0.01")),
               Leg(2, Category.SPOT, "ETHBTC", Side.BUY, D("0.2497")),
               Leg(3, Category.SPOT, "ETHUSDT", Side.SELL, D("0.2494"))],
              trace_id=cid, meta={"unwind": "to_quote", "quote": "USDT"})
    await s.ex.run_sequence(c, 20.0)
    assert c.state is CycleState.CLOSED
    bal = s.ex.chain_balances(c)
    assert bal.get("BTC", D(0)) < btc.step and bal.get("ETH", D(0)) <= D(0)
    assert any(o["symbol"] == "BTCUSDT" and o["side"] == "Sell" for o in s.fx.orders.values())
