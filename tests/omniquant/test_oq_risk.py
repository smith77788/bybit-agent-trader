from __future__ import annotations

from decimal import Decimal as D

import pytest

from oq_fakes import SPOT
from test_oq_execution import OPEN_STORES, _close_stores, carry_cycle, make_stack, net_delta  # noqa: F401
from omniquant.core.ids import CycleIdFactory, order_id
from omniquant.core.errors import TradingLockedError
from omniquant.core.types import Category, OrderRequest, OrderType, Purpose, Side, WalletSnapshot
from omniquant.execution.hedging import hedge_target
from omniquant.execution.state_machine import CycleState
from omniquant.risk import circuit_breaker as cbm
from omniquant.risk.circuit_breaker import ApiErrorMonitor, CircuitBreaker, VolatilityMonitor
from omniquant.risk.fat_finger import FatFingerError, FatFingerGuard
from omniquant.risk.killswitch import LOCK_KEY, KillSwitch, load_lock, unlock_system
from omniquant.risk.reconciliation import Reconciler
from omniquant.risk.state import TradingState
from omniquant.risk.watchdog import CAUTION_TRIP, MARGIN_TRIP, HardRiskWatchdog, LadderParams, Level


async def hedged(s, base=D("1.0")):
    c = carry_cycle(base)
    await s.ex.open_cycle(c, lambda cy, l1, i2: hedge_target(cy, l1, i2))
    assert c.state is CycleState.HEDGED
    return c


def kill_switch(s):
    return KillSwitch(s.fx, s.router, s.ex, s.store, s.ex.registry, s.router.state,
                      s.ex.alert)


def watchdog(s, ks, clock=lambda: 1_000_000.0, **kw):
    return HardRiskWatchdog(s.fx, s.store, s.ex, ks, s.router.cb, s.router.state, s.router.guard,
                            ladder=LadderParams.from_pct(0.5, 1.5, 3.0, 3600, 0.05, 60), margin_warn=0.5,
                            margin_crit=0.7, reserve=0.2, interval_ms=1000, clock=clock, **kw)


def wallet(equity, available=None):
    return WalletSnapshot(D(equity), D(available if available is not None else equity * 0.8), D("0.01"),
                          D("0.005"), {})


def entry(symbol="ETHUSDT"):
    return OrderRequest(order_id(CycleIdFactory().new("t"), 1, Purpose.ENTRY, 0), Category.SPOT, symbol, Side.BUY,
                        OrderType.LIMIT, D("0.01"), Purpose.ENTRY, D("3000"))


# ------------------------------------------------------------------ kill switch
async def test_kill_switch_flattens_everything_and_locks(tmp_path):
    s = await make_stack(tmp_path)
    await hedged(s)
    await hedged(s, D("0.5"))
    report = await kill_switch(s).trigger("operator")
    assert report.clean, report.errors
    assert len(report.cycles_closed) == 2
    assert s.fx.net_position("linear") == 0
    assert s.fx.net_position("spot") < SPOT.step * 2           # only dust that cannot be traded
    assert all(c.state is CycleState.CLOSED for c in await s.store.recent_closed())
    assert not await s.store.open_cycles()
    assert set(s.fx.cancel_all_calls) == {"linear", "spot"}
    assert (await s.store.get_state(LOCK_KEY))["locked"] is True
    with pytest.raises(TradingLockedError):
        await s.router.submit(entry(), "x", 1, 0, D("3000"))
    # lock survives a restart and needs an explicit unlock
    st = TradingState()
    await load_lock(s.store, st)
    assert st.locked
    await unlock_system(s.store, s.router.state, "owner")
    assert s.router.state.allows(Purpose.ENTRY)


async def test_kill_switch_sells_residual_coins(tmp_path):
    s = await make_stack(tmp_path)
    s.fx.wallet_override = WalletSnapshot(D(10_000), D(9_000), D(0), D(0), {"USDT": D(9_000), "ETH": D("0.3")})
    report = await kill_switch(s).trigger("test")
    assert report.coins_sold == ["ETH"]
    sold = [o for o in s.fx.orders.values() if o["category"] == "spot" and o["side"] == "Sell"]
    assert sold and D(sold[0]["qty"]) == D("0.3")


# ------------------------------------------------------------------ watchdog
async def test_ladder_pauses_defends_recovers_and_hard_stops(tmp_path):
    s = await make_stack(tmp_path)
    await hedged(s)
    now = [1_000_000.0]
    events = []

    async def defensive(active, why):
        events.append(active)

    wd = watchdog(s, kill_switch(s), clock=lambda: now[0], on_defensive=defensive)
    s.fx.wallet_override = wallet(10_000)
    await wd.check_once()
    assert wd.hwm == D(10_000) and wd.level is Level.NORMAL
    s.fx.wallet_override = wallet(9_960)                        # −0.4 %: nothing happens
    await wd.check_once()
    assert wd.level is Level.NORMAL and s.router.state.allows(Purpose.ENTRY)
    s.fx.wallet_override = wallet(9_940)                        # −0.6 %: no new entries, positions kept
    await wd.check_once()
    assert wd.level is Level.CAUTION and s.router.cb.blocks(names=(CAUTION_TRIP,))
    assert not s.router.state.locked and s.fx.net_position("linear") != 0
    s.fx.wallet_override = wallet(9_980)                        # back above the resume band → auto clear
    await wd.check_once()
    assert wd.level is Level.NORMAL and not s.router.cb.blocks(names=(CAUTION_TRIP,))
    s.fx.wallet_override = wallet(9_840)                        # −1.6 %: defensive
    await wd.check_once()
    assert wd.level is Level.DEFENSIVE and events == [True]
    s.fx.wallet_override = wallet(9_990)                        # recovered, but cooldown not elapsed
    await wd.check_once()
    assert wd.level is Level.DEFENSIVE
    now[0] += 3601
    await wd.check_once()
    assert wd.level is Level.NORMAL and events == [True, False]
    # restart restores an active level
    s.fx.wallet_override = wallet(9_930)
    await wd.check_once()
    wd2 = watchdog(s, kill_switch(s), clock=lambda: now[0])
    await wd2.load()
    assert wd2.level is Level.CAUTION and wd2.hwm == D(10_000)
    s.fx.wallet_override = wallet(9_690)                        # −3.1 %: hard stop
    await wd2.check_once()
    assert wd2.level is Level.HARD and s.router.state.locked and "hard stop" in s.router.state.lock_reason
    assert s.fx.net_position("linear") == 0
    assert "KILL" in [e["kind"] for e in await s.store.recent_risk_events(30)]
    await wd2.rebase("unlock")
    assert wd2.hwm == D(9_690) and wd2.level is Level.HARD


async def test_hedged_basis_noise_is_not_a_loss_and_profit_raises_hwm(tmp_path):
    s = await make_stack(tmp_path)
    noise = [D(0)]
    wd = watchdog(s, kill_switch(s), hedged_mtm_usdt=lambda: noise[0])
    s.fx.wallet_override = wallet(10_000)
    await wd.check_once()
    noise[0] = D(-400)                          # basis moved against a fully hedged carry: equity −4 %
    s.fx.wallet_override = wallet(9_600)
    await wd.check_once()
    assert wd.level is Level.NORMAL and wd.drawdown == 0 and not s.router.state.locked
    noise[0] = D(0)                             # real profit: the high-water mark follows it (no daily reset)
    s.fx.wallet_override = wallet(10_300)
    await wd.check_once()
    assert wd.hwm == D(10_300)


async def test_unhedged_delta_beyond_grace_kills(tmp_path):
    s = await make_stack(tmp_path)
    now = [1_000_000.0]
    delta = [D(800)]                            # 8 % of equity unhedged
    wd = watchdog(s, kill_switch(s), clock=lambda: now[0], net_delta_usdt=lambda: delta[0])
    s.fx.wallet_override = wallet(10_000)
    await wd.check_once()
    assert not s.router.state.locked            # within grace: reconciliation gets its chance
    delta[0] = D(10)
    now[0] += 30
    await wd.check_once()
    delta[0] = D(800)
    now[0] += 30
    await wd.check_once()
    now[0] += 59
    await wd.check_once()
    assert not s.router.state.locked            # grace restarted when the hedge came back
    now[0] += 2
    await wd.check_once()
    assert s.router.state.locked and "unhedged" in s.router.state.lock_reason


async def test_margin_guard_trips_and_cuts_both_legs(tmp_path):
    s = await make_stack(tmp_path)
    c = await hedged(s, D("2.0"))
    wd = watchdog(s, kill_switch(s))
    s.fx.wallet_override = WalletSnapshot(D(10_000), D(5_000), D("0.3"), D("0.55"), {})
    await wd.check_once()
    assert s.router.cb.blocks(names=(MARGIN_TRIP,))
    fresh = await s.store.get_cycle(c.cycle_id)
    assert fresh.state is CycleState.HEDGED
    spot_left = s.fx.net_position("spot")
    perp_left = -s.fx.net_position("linear")
    assert perp_left == D("1.50")                        # 25% cut of a 2.00 short
    assert abs(spot_left - perp_left) < D("0.02")       # still neutral after the cut
    s.fx.wallet_override = WalletSnapshot(D(10_000), D(5_000), D("0.3"), D("0.1"), {})
    await wd.check_once()
    assert not s.router.cb.blocks(names=(MARGIN_TRIP,))


async def test_free_margin_reserve_blocks_entries(tmp_path):
    s = await make_stack(tmp_path)
    wd = watchdog(s, kill_switch(s))
    s.fx.wallet_override = WalletSnapshot(D(10_000), D(1_000), D("0.3"), D("0.1"), {})
    await wd.check_once()
    with pytest.raises(TradingLockedError):
        await s.router.submit(entry(), "x", 1, 0, D("3000"))


# ------------------------------------------------------------------ reconciliation
async def test_reconciliation_rehedges_after_adl(tmp_path):
    s = await make_stack(tmp_path)
    await hedged(s)
    rec = Reconciler(s.fx, s.store, s.ex, s.ex.registry, D(5), 5.0)
    assert await rec.run_once() == {}
    s.fx.linear_offset = D("0.30")                       # exchange auto-deleveraged 0.3 of the short
    first = await rec.run_once()
    assert "ETHUSDT" in first and rec.repairs == 0       # one run could be a missed event: no trade yet
    await rec.run_once()
    assert rec.repairs == 1
    total_perp = s.fx.net_position("linear") + s.fx.linear_offset
    assert abs(s.fx.net_position("spot") + total_perp) < D("0.02")
    assert await rec.run_once() == {}


# ------------------------------------------------------------------ circuit breaker & fat finger
def test_circuit_breaker_conditions():
    cb = CircuitBreaker()
    cbm.check_latency(cb, 300, 250)
    cbm.check_drift(cb, 260, 250)
    assert {t.name for t in cb.active} == {cbm.LATENCY, cbm.CLOCK_DRIFT}
    cbm.check_latency(cb, 100, 250)
    cbm.check_drift(cb, 10, 250)
    assert cb.allows_new_risk()
    cbm.check_negative_funding(cb, "XUSDT", -0.0005, 1_000_000 + 100_000, 1_000_000, 300)
    assert not cb.allows_new_risk("XUSDT") and cb.allows_new_risk("YUSDT")
    cbm.check_drift(cb, float("inf"), 250)                # sync failure counts as drift
    assert not cb.allows_new_risk()


def test_volatility_sigma_trip_and_cooldown():
    cb = CircuitBreaker()
    now = [0.0]
    vm = VolatilityMonitor(cb, 4.0, cooldown_s=60, clock=lambda: now[0])
    price = 100.0
    for i in range(200):
        price *= 1.0005 if i % 2 else 0.9995
        vm.observe("BTC", price)
    assert cb.allows_new_risk("BTC")
    vm.observe("BTC", price * 1.02)
    assert not cb.allows_new_risk("BTC")
    now[0] = 61
    vm.observe("BTC", price * 1.02)
    assert cb.allows_new_risk("BTC")


def test_api_error_monitor():
    cb = CircuitBreaker()
    m = ApiErrorMonitor(cb, window=20, max_ratio=0.3)
    for i in range(20):
        m.record(i % 2 == 0)
    assert not cb.allows_new_risk()


def test_fat_finger_caps():
    now = [0.0]
    g = FatFingerGuard(6, 120, 0.05, clock=lambda: now[0])
    g.set_equity(D(10_000))
    big = entry()
    big.qty = D("1")
    with pytest.raises(FatFingerError):
        g.check(big, D("3000"))                           # 3000 > 5% of 10k
    for _ in range(6):
        g.check(entry(), D("3000"))
    with pytest.raises(FatFingerError):
        g.check(entry(), D("3000"))                       # 7th entry within a minute
    now[0] = 61
    g.check(entry(), D("3000"))
    kill = entry()
    kill.purpose, kill.qty = Purpose.KILL, D("100")
    g.check(kill, D("3000"))                              # kill orders are never throttled
