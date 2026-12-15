from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
from decimal import Decimal as D
from pathlib import Path

import pytest

from oq_fakes import PERP, SPOT, FakeExchange, make_books, make_registry
from omniquant.core.exchange.gateway import ExecutionEvents
from omniquant.core.ids import CycleIdFactory
from omniquant.core.market_data.rate_limiter import RateLimits
from omniquant.core.market_data.time_sync import LatencyTracker
from omniquant.core.math.precision import plan_spot_perp_hedge
from omniquant.core.types import Category, OrderStatus, Side
from omniquant.execution.executor import ExecParams, Executor
from omniquant.execution.hedging import BASE, hedge_target, mirror_exit_qty
from omniquant.execution.recovery import Recovery
from omniquant.execution.router import OrderRouter
from omniquant.execution.state_machine import Cycle, CycleState, IllegalTransition, Leg
from omniquant.execution.store import Store
from omniquant.risk.circuit_breaker import CircuitBreaker
from omniquant.risk.fat_finger import FatFingerGuard
from omniquant.risk.state import TradingState

ROOT = Path(__file__).resolve().parents[2]


OPEN_STORES: list[Store] = []


@pytest.fixture(autouse=True)
async def _close_stores():
    yield
    while OPEN_STORES:
        await OPEN_STORES.pop().close()


class Stack:
    def __init__(self, store: Store, fx: FakeExchange, ex: Executor, router: OrderRouter, alerts: list) -> None:
        self.store, self.fx, self.ex, self.router, self.alerts = store, fx, ex, router, alerts


async def make_stack(tmp: Path, state_file: Path | None = None, params: ExecParams | None = None) -> Stack:
    store = await Store(tmp / "oq.sqlite").open()
    OPEN_STORES.append(store)
    events = ExecutionEvents()
    fx = FakeExchange(events, state_file)
    guard = FatFingerGuard(6, 120, 0.10)
    guard.set_equity(D(100_000))
    router = OrderRouter(fx, store, events, RateLimits(), guard, CircuitBreaker(), TradingState(), LatencyTracker())
    alerts: list = []

    async def alert(level, title, payload):
        alerts.append((level, title, payload))

    p = params or ExecParams(chase_step_ms=20, chase_max_ms=200, hedge_timeout_ms=200)
    ex = Executor(router, store, make_books(), make_registry(), lambda: p, alert)
    return Stack(store, fx, ex, router, alerts)


def carry_cycle(target_base: D = D("1.0")) -> Cycle:
    plan = plan_spot_perp_hedge(SPOT, PERP, target_base, D("0.001"))
    cid = CycleIdFactory().new("fd")
    return Cycle(cid, "funding", CycleState.INIT,
                 [Leg(1, Category.SPOT, "ETHUSDT", Side.BUY, plan.spot_gross_qty),
                  Leg(2, Category.LINEAR, "ETHUSDT", Side.SELL, plan.perp_qty)],
                 trace_id=cid, meta={"hedge_mode": BASE})


def net_delta(fx: FakeExchange) -> D:
    return fx.net_position("spot") + fx.net_position("linear")


# ------------------------------------------------------------------ state machine
def test_illegal_transitions_are_refused():
    from omniquant.execution.state_machine import check
    check(CycleState.INIT, CycleState.LEG1_PENDING)
    with pytest.raises(IllegalTransition):
        check(CycleState.INIT, CycleState.HEDGED)
    with pytest.raises(IllegalTransition):
        check(CycleState.CLOSED, CycleState.EXITING)


async def test_store_optimistic_concurrency(tmp_path):
    from omniquant.execution.store import ConcurrentModification
    store = await Store(tmp_path / "a.sqlite").open()
    c = carry_cycle()
    await store.create_cycle(c)
    stale = await store.get_cycle(c.cycle_id)
    await store.transition(c, CycleState.LEG1_PENDING, "go")
    with pytest.raises(ConcurrentModification):
        await store.transition(stale, CycleState.LEG1_PENDING, "dup")
    assert (await store.transitions(c.cycle_id)) == [("INIT", "LEG1_PENDING", "go")]
    cur = await store.db.execute("pragma journal_mode")
    assert (await cur.fetchone())[0] == "wal"
    await store.close()


# ------------------------------------------------------------------ entry
async def test_carry_entry_reaches_hedged_with_zero_delta(tmp_path):
    s = await make_stack(tmp_path)
    c = carry_cycle()
    await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
    assert c.state is CycleState.HEDGED
    leg1, leg2 = c.legs
    # spot net base after the 0.1% base-coin fee equals the short, up to sub-step dust
    assert leg1.fee_base == leg1.filled_qty * D("0.001")
    assert D(0) <= net_delta(s.fx) < SPOT.step
    assert abs(c.legs[0].net_base_delta + c.legs[1].net_base_delta) < SPOT.step
    stored = await s.store.get_cycle(c.cycle_id)
    assert stored.state is CycleState.HEDGED and stored.legs[1].filled_qty == leg2.filled_qty
    assert [t[1] for t in await s.store.transitions(c.cycle_id)] == [
        "LEG1_PENDING", "LEG1_FILLED", "LEG2_HEDGING", "HEDGED"]
    await s.router.flush()
    rows = await s.store.orders_for_cycle(c.cycle_id)
    assert {r["status"] for r in rows} == {"Filled"}
    assert len(await s.store.fills_for_order(rows[0]["client_order_id"])) == 1


async def test_leg_risk_emergency_unwind_when_hedge_does_not_fill(tmp_path):
    s = await make_stack(tmp_path)
    s.fx.behaviour[("linear", "H")] = "none"           # hedge IOCs never fill
    c = carry_cycle()
    t0 = asyncio.get_running_loop().time()
    await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
    elapsed = asyncio.get_running_loop().time() - t0
    assert c.state is CycleState.CLOSED
    states = [t[1] for t in await s.store.transitions(c.cycle_id)]
    assert "EMERGENCY_UNWIND" in states and states[-1] == "CLOSED"
    assert s.fx.net_position("linear") == 0
    assert s.fx.net_position("spot") < SPOT.step           # spot leg sold back, only dust
    assert any(a[0] == "critical" and "Emergency Unwind" in a[1] for a in s.alerts)
    assert elapsed < 2.0
    assert c.realized_pnl < 0                                 # paid spread + fees to get out


async def test_leg1_unfilled_closes_without_exposure(tmp_path):
    s = await make_stack(tmp_path)
    s.fx.behaviour[("spot", "E")] = "none"                  # post-only rests, never fills
    c = carry_cycle()
    await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
    assert c.state is CycleState.CLOSED
    assert net_delta(s.fx) == 0
    assert all(o["status"] == "Cancelled" for o in s.fx.orders.values())
    assert not any(cid.split("_")[1][1] == "H" for cid in s.fx.placed)


async def test_partial_leg1_is_hedged_for_the_filled_amount(tmp_path):
    s = await make_stack(tmp_path)
    s.fx.behaviour[("spot", "E")] = "partial:0.5"
    c = carry_cycle(D("2.0"))
    await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
    assert c.state is CycleState.HEDGED
    assert D(0) <= net_delta(s.fx) < PERP.step


async def test_timed_out_hedge_is_resolved_not_resent(tmp_path):
    s = await make_stack(tmp_path)
    s.fx.behaviour[("linear", "H")] = "timeout_filled"     # write times out but the order did fill
    c = carry_cycle()
    await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
    assert c.state is CycleState.HEDGED
    hedges = [cid for cid in s.fx.placed if cid.split("_")[1] == "2H"]
    assert len(hedges) == 1                                   # idempotent: no duplicate hedge
    assert D(0) <= net_delta(s.fx) < SPOT.step


async def test_passive_maker_exit_closes_both_legs(tmp_path):
    s = await make_stack(tmp_path)
    c = carry_cycle()
    await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
    s.fx.behaviour[("spot", "X")] = "fill"
    await s.ex.passive_exit(c, mirror_exit_qty)
    assert c.state is CycleState.CLOSED
    assert s.fx.net_position("linear") == 0
    assert abs(s.fx.net_position("spot")) < SPOT.step
    exits = [cid for cid in s.fx.placed if cid.split("_")[1] == "1X"]
    assert exits and s.fx.orders[exits[0]]["tif"] == "PostOnly"


async def test_force_close_for_risk_uses_taker(tmp_path):
    s = await make_stack(tmp_path)
    c = carry_cycle()
    await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
    await s.ex.force_close(c, "margin")
    assert c.state is CycleState.CLOSED and s.fx.net_position("linear") == 0


async def test_locked_system_blocks_entries(tmp_path):
    s = await make_stack(tmp_path)
    s.router.state.locked, s.router.state.lock_reason = True, "drawdown"
    c = carry_cycle()
    await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
    assert c.state is CycleState.CLOSED and not s.fx.placed


# ------------------------------------------------------------------ crash recovery
async def test_recovery_rehedges_unhedged_leg(tmp_path):
    s = await make_stack(tmp_path)
    s.fx.behaviour[("linear", "H")] = "none"
    c = carry_cycle()
    # simulate: process died right after leg 1 filled, before the hedge went out
    await s.store.create_cycle(c)
    await s.store.transition(c, CycleState.LEG1_PENDING, "x")
    await s.ex._chase(c, c.legs[0])
    s.ex.refresh_leg(c, c.legs[0])
    await s.store.transition(c, CycleState.LEG1_FILLED, "x")
    await s.store.save_legs(c)
    await s.router.flush()
    # fresh process: new executor stack over the same DB and exchange
    s2 = await make_stack(tmp_path)
    s2.fx.orders, s2.fx.placed = s.fx.orders, list(s.fx.placed)
    result = await Recovery(s2.ex, s2.store).run()
    assert result == [(c.cycle_id, CycleState.HEDGED)]
    assert D(0) <= net_delta(s2.fx) < SPOT.step


SIGKILL_SCRIPT = textwrap.dedent("""
    import asyncio, sys
    from pathlib import Path
    sys.path[:0] = [{root!r}, {tests!r}]
    from test_oq_execution import make_stack, carry_cycle
    from omniquant.execution.hedging import hedge_target

    async def main():
        tmp = Path({tmp!r})
        s = await make_stack(tmp, tmp / "exchange.json")
        s.fx.behaviour[("linear", "H")] = "kill"      # SIGKILL ourselves as the hedge is about to be sent
        c = carry_cycle()
        print(c.cycle_id, flush=True)
        await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))

    asyncio.run(main())
""")


async def test_crash_recovery_after_sigkill(tmp_path):
    script = tmp_path / "victim.py"
    script.write_text(SIGKILL_SCRIPT.format(root=str(ROOT), tests=str(ROOT / "tests" / "omniquant"),
                                            tmp=str(tmp_path)))
    proc = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert proc.returncode == -9, proc.stderr
    cycle_id = proc.stdout.split()[0]
    s = await make_stack(tmp_path, tmp_path / "exchange.json")
    before = await s.store.get_cycle(cycle_id)
    assert before.state is CycleState.LEG2_HEDGING
    assert s.fx.net_position("spot") > 0 and s.fx.net_position("linear") == 0   # naked spot leg
    result = await Recovery(s.ex, s.store).run()
    assert result == [(cycle_id, CycleState.HEDGED)]
    assert D(0) <= net_delta(s.fx) < SPOT.step
    after = await s.store.get_cycle(cycle_id)
    assert after.state is CycleState.HEDGED
    # the hedge attempt recorded before the kill was not reused: attempt numbering continued
    hedge_ids = sorted(cid for cid in s.fx.orders if cid.split("_")[1] == "2H")
    assert len(hedge_ids) == 1 and not hedge_ids[0].endswith("_0")
    killed_row = [r for r in await s.store.orders_for_cycle(cycle_id) if r["client_order_id"].endswith("_2H_0")]
    assert killed_row and killed_row[0]["status"] == OrderStatus.REJECTED.value
