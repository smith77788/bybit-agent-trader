"""Engine orchestration: mode guards, allocation-driven execution, outcome/funding bookkeeping, kill file, alerts."""
from __future__ import annotations

from decimal import Decimal as D

import pytest
from oq_fakes import PERP, SPOT

from omniquant.app import Engine, Mode, now_ms
from omniquant.config import Settings, StrategyName
from omniquant.core.math.gatekeeper import EvBreakdown
from omniquant.core.types import Category, Side, TickerSnapshot
from omniquant.execution.state_machine import Cycle, CycleState, Leg
from omniquant.ml.meta_allocator import Regime
from omniquant.ops.alerts import AlertDispatcher, format_alert
from omniquant.risk.killswitch import KillReport
from omniquant.strategies.base import AlphaOpportunity, BaseAlphaStrategy

KEYS = {"BYBIT_API_KEY": "k", "BYBIT_API_SECRET": "s"}


def settings(tmp_path, **kw) -> Settings:
    base = dict(db_path=tmp_path / "oq.sqlite", data_dir=tmp_path / "market", model_dir=tmp_path / "models",
                kill_file=tmp_path / "OQ_KILL", strategies=(StrategyName.FUNDING,))
    base.update(kw)
    return Settings(**base)


class StubStrategy(BaseAlphaStrategy):
    name = StrategyName.FUNDING
    tag = "fd"

    def __init__(self, ctx, opps):
        super().__init__(ctx)
        self.opps, self.executed, self.managed, self.budgets = opps, [], 0, []

    async def scan(self, budget, exposure):
        self.budgets.append(budget)
        return [o for o in self.opps if o.notional_usdt <= budget]

    async def execute(self, opp):
        self.executed.append(opp.key)
        c = Cycle(f"fd{len(self.executed)}", "funding", CycleState.INIT,
                  [Leg(1, Category.SPOT, "ETHUSDT", Side.BUY, D(1), avg_price=D(3000))], trace_id="t")
        await self.ctx.store.create_cycle(c)
        return c

    async def manage(self, cycles, best_new):
        self.managed += 1


def opp(key: str, score: float, notional: str = "100") -> AlphaOpportunity:
    return AlphaOpportunity(StrategyName.FUNDING, key, (SPOT, PERP), EvBreakdown(30, 10, 2, 0, 5), D(notional),
                            3600, score)


async def built(tmp_path, mode: Mode, **kw) -> Engine:
    eng = Engine(settings(tmp_path, **kw), mode, AlertDispatcher())
    await eng._build()
    eng.registry.update([SPOT, PERP])
    eng.ctx.tickers[(Category.LINEAR, "ETHUSDT")] = TickerSnapshot(Category.LINEAR, "ETHUSDT", D(3000), D(3000.1),
                                                                    D(3000), D(10**9))
    eng.ctx.equity = D(10_000)
    return eng


def test_mode_guards(tmp_path):
    with pytest.raises(ValueError, match="BYBIT_API_KEY"):
        Engine(settings(tmp_path), Mode.TRADE)
    with pytest.raises(ValueError, match="LIVE_CONFIRM"):
        Engine(settings(tmp_path, **KEYS), Mode.TRADE)
    Engine(settings(tmp_path, testnet=True, **KEYS), Mode.TRADE)
    Engine(settings(tmp_path), Mode.OBSERVE)


async def test_observe_mode_never_executes(tmp_path):
    eng = await built(tmp_path, Mode.OBSERVE)
    try:
        stub = StubStrategy(eng.ctx, [opp("ETH", 5.0)])
        eng.strategies = {StrategyName.FUNDING: stub}
        out = await eng.step()
        assert [o.key for o in out] == ["ETH"] and stub.executed == [] and stub.managed == 0
        assert eng.last_opportunities[0]["net_ev_bps"] == 18.0
        # deployable = 10k·(1−20 %) and FUNDING alone gets the whole allocation
        assert stub.budgets[0] == D("8000.00")
    finally:
        await eng.stop()


async def test_trade_step_executes_best_and_respects_locks(tmp_path):
    eng = await built(tmp_path, Mode.TRADE, testnet=True, **KEYS)
    try:
        stub = StubStrategy(eng.ctx, [opp("low", 1.0), opp("high", 9.0), opp("huge", 99.0, "999999")])
        eng.strategies = {StrategyName.FUNDING: stub}
        eng.state.locked = True
        await eng.step()
        assert stub.executed == [] and stub.managed == 1          # exits still managed while locked
        eng.state.locked = False
        await eng.step()
        # "huge" exceeds the budget; "high" wins; "low" shares the ETH coin → skipped in the same step
        assert stub.executed == ["high"]
        assert await eng.store.get_state("regime:fd1") == Regime.LOW_VOL_RANGE.value
        eng.cb.set("volatility", True, "test", scope="ETHUSDT")
        stub.executed.clear()
        await eng.step()
        assert stub.executed == []
    finally:
        await eng.stop()


async def test_outcomes_and_funding_attribution(tmp_path):
    eng = await built(tmp_path, Mode.OBSERVE, **KEYS)
    try:
        st = eng.store
        a = Cycle("ca", "funding", CycleState.INIT,
                  [Leg(1, Category.SPOT, "ETHUSDT", Side.BUY, D(3), filled_qty=D(3), avg_price=D(1000)),
                   Leg(2, Category.LINEAR, "ETHUSDT", Side.SELL, D(3), filled_qty=D(3), avg_price=D(1000))],
                  trace_id="a", opened_ms=1)
        b = Cycle("cb", "funding", CycleState.INIT,
                  [Leg(2, Category.LINEAR, "ETHUSDT", Side.SELL, D(1), filled_qty=D(1), avg_price=D(1000))],
                  trace_id="b", opened_ms=1)
        for c in (a, b):
            await st.create_cycle(c)

        t = now_ms() + 1000

        async def settlements(start, end):
            return [{"symbol": "ETHUSDT", "funding": "4", "feeRate": "0.0001", "transactionTime": str(t)},
                    {"symbol": "BTCUSDT", "funding": "9", "feeRate": "0.0001", "transactionTime": str(t + 1)}]

        eng.gw.funding_settlements = settlements
        await eng.record_funding()
        await eng.record_funding()                               # idempotent (unique per cycle/symbol/ts)
        assert await st.funding_total("ca") == D(3) and await st.funding_total("cb") == D(1)
        assert await st.get_state("funding_settlements_ms") == t + 1

        for state in (CycleState.LEG1_PENDING, CycleState.CLOSED):
            await st.transition(a, state, "test")
        a.realized_pnl = D(0)
        await st.save_legs(a)
        await eng.record_outcomes()
        outs = await st.strategy_outcomes()
        assert len(outs) == 1 and outs[0][0] == "funding" and outs[0][2] == pytest.approx(10.0)  # 3 / 3000 notional
        await eng.record_outcomes()
        assert len(await st.strategy_outcomes()) == 1            # watermark: recorded once
    finally:
        await eng.stop()


async def test_kill_file_triggers_kill(tmp_path):
    eng = await built(tmp_path, Mode.TRADE, testnet=True, **KEYS)
    try:
        reasons = []

        async def trigger(reason):
            reasons.append(reason)
            return KillReport(reason)

        eng.kill.trigger = trigger
        await eng._kill_file()
        assert reasons == []
        eng.s.kill_file.write_text("operator /kill", encoding="utf-8")
        await eng._kill_file()
        assert reasons == ["operator /kill"] and not eng.s.kill_file.exists()
        await eng.unlock("tester")
        assert not eng.state.locked
    finally:
        await eng.stop()


async def test_alert_dedup_and_sinks():
    clock = [0.0]
    d = AlertDispatcher(dedup_s=300, clock=lambda: clock[0])
    got = []

    async def sink(level, title, payload):
        got.append((level, title))

    d.add_sink(sink)
    await d("warning", "x", {})
    await d("warning", "x", {})
    await d("critical", "y", {})
    await d("critical", "y", {})
    clock[0] = 301
    await d("warning", "x", {})
    await d.drain()
    assert got == [("warning", "x"), ("critical", "y"), ("critical", "y"), ("warning", "x")]
    assert d.suppressed == 1
    assert format_alert("critical", "T", {"a": {"b": 1}}).startswith("🚨 [Omni-Quant] T\na: {\"b\":1}")
    await d.close()


async def test_risk_measures_and_defensive_mode(tmp_path):
    eng = await built(tmp_path, Mode.TRADE, testnet=True, strategies=(StrategyName.FUNDING, StrategyName.PAIRS),
                      **KEYS)
    try:
        t = lambda cat, bid, ask: TickerSnapshot(cat, "ETHUSDT", D(bid), D(ask), D(bid), D(10**9))
        eng.ctx.tickers[(Category.SPOT, "ETHUSDT")] = t(Category.SPOT, "2990", "2990")
        eng.ctx.tickers[(Category.LINEAR, "ETHUSDT")] = t(Category.LINEAR, "2995", "2995")
        carry = Cycle("fd1", "funding", CycleState.HEDGED,
                      [Leg(1, Category.SPOT, "ETHUSDT", Side.BUY, D(1), filled_qty=D(1), avg_price=D(3000)),
                       Leg(2, Category.LINEAR, "ETHUSDT", Side.SELL, D(1), filled_qty=D("0.9"), avg_price=D(3001))],
                      trace_id="t", meta={"hedge_mode": "base"})
        pair = Cycle("pr1", "pairs", CycleState.HEDGED,
                     [Leg(1, Category.LINEAR, "ETHUSDT", Side.BUY, D(1), filled_qty=D(1), avg_price=D(3000))],
                     trace_id="p", meta={"hedge_mode": "notional"})
        eng._open_cycles = [carry, pair]
        # carry MTM: spot (2990−3000)·1 + perp −0.9·(2995−3001) = −10 + 5.4
        assert eng.hedged_mtm_usdt() == D("-4.6")
        # only base-neutral cycles count toward unhedged delta: 0.1 ETH × 2990
        assert eng.net_delta_usdt() == D("299.0")

        closed = []

        async def force_close(c, reason, purpose=None):
            closed.append((c.cycle_id, reason))

        eng.executor.force_close = force_close
        eng.strategies[StrategyName.PAIRS] = StubStrategy(eng.ctx, [])
        await eng.store.create_cycle(pair)
        await eng._defensive(True, "drawdown 1.6%")
        assert eng.state.paused_strategies == {"pairs"} and closed == [("pr1", "defensive: drawdown 1.6%")]
        await eng._defensive(False, "recovered")
        assert eng.state.paused_strategies == set()
        st = await eng.status()
        assert st["risk_level"] == "NORMAL" and st["probation"] == ["pairs"]
    finally:
        await eng.stop()


async def test_trainer_waits_for_first_history_backfill(tmp_path):
    import asyncio
    eng = await built(tmp_path, Mode.OBSERVE)
    try:
        ran = []

        async def run(on_result=None, poll_s=600.0):
            ran.append(True)

        eng.trainer.run = run
        task = asyncio.ensure_future(eng._trainer_loop())
        await asyncio.sleep(0.05)
        assert ran == []                         # still waiting for history

        async def refresh(src, symbols, days=120, max_pages=20):
            raise RuntimeError("exchange down")

        eng.history.refresh = refresh
        with pytest.raises(RuntimeError):
            await eng.refresh_history()          # even a failed backfill releases the trainer
        await asyncio.wait_for(task, 1)
        assert ran == [True]
    finally:
        await eng.stop()
