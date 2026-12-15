"""Crash recovery: runs before any strategy starts.

For every cycle not CLOSED in the database:
  1. every ledger order that may still be alive (PendingSubmit / New / PartiallyFilled / Unknown) is looked up
     on the exchange by its client order id; resting ones are cancelled so the cycle starts from a known state;
  2. each leg's fills are rebuilt from the exchange's view of those orders;
  3. the cycle is driven to a safe state:
       * no exposure → CLOSED;
       * leg 1 filled but hedge incomplete → hedge completed (re-hedge), or EMERGENCY_UNWIND if that fails;
       * hedged → HEDGED (and the hedge topped up if it drifted);
       * EXITING / EMERGENCY_UNWIND → finished with taker orders.
"""
from __future__ import annotations

from ..core.ids import parse_order_id
from ..core.types import OrderStatus, Purpose
from ..ops.logging import get
from .executor import Executor
from .hedging import hedge_target
from .state_machine import Cycle, CycleState
from .store import LIVE_STATUSES, Store

log = get(__name__)


class Recovery:
    def __init__(self, executor: Executor, store: Store) -> None:
        self.ex, self.store = executor, store

    async def run(self) -> list[tuple[str, CycleState]]:
        out = []
        for c in await self.store.open_cycles():
            try:
                await self._recover(c)
            except Exception as exc:
                log.error("recovery_failed", cycle_id=c.cycle_id, error=str(exc))
                await self.ex.alert("critical", f"Recovery failed {c.cycle_id}", {"error": str(exc)})
                raise
            out.append((c.cycle_id, c.state))
        return out

    async def _sync_orders(self, c: Cycle) -> None:
        rows = await self.store.orders_for_cycle(c.cycle_id)
        self.ex.seed_attempts(c.cycle_id, rows)
        router = self.ex.router
        for row in rows:
            st = self.store.order_state(row)
            parsed = parse_order_id(st.client_order_id)
            if parsed is None:
                continue
            _, leg_index, purpose, _ = parsed
            if row["status"] in LIVE_STATUSES:
                fresh = await router.gw.get_order(st.category, st.symbol, st.client_order_id)
                if fresh is None:
                    st.status, st.reject_reason = OrderStatus.REJECTED, "absent on exchange after restart"
                    await self.store.update_order(st)
                elif not fresh.status.final:
                    fresh = await router.cancel(st.category, st.symbol, st.client_order_id, Purpose.UNWIND) or fresh
                    st = fresh
                else:
                    st = fresh
                router.events.publish_order(st)
                await self.store.update_order(st)
            else:
                router.events.publish_order(st)
            leg = c.leg(leg_index)
            self.ex._track(c.cycle_id, leg_index, router.events.latest(st.client_order_id) or st,
                           is_exit=st.side is not leg.side)
        for leg in c.legs:
            self.ex.refresh_leg(c, leg)

    async def _recover(self, c: Cycle) -> None:
        log.warning("recovering_cycle", cycle_id=c.cycle_id, state=c.state.value)
        await self._sync_orders(c)
        await self.store.save_legs(c)
        exposed = any(leg.filled_qty - leg.exit_filled_qty > 0 for leg in c.legs)
        if c.state is CycleState.INIT:
            await self.store.transition(c, CycleState.CLOSED, "recovered: never started")
            return
        if not exposed:
            if c.state is CycleState.HEDGED:
                await self.store.transition(c, CycleState.EXITING, "recovered: no exposure")
            if c.state is not CycleState.CLOSED:
                await self.store.transition(c, CycleState.CLOSED, "recovered: no exposure")
            return
        if c.state in (CycleState.EXITING, CycleState.EMERGENCY_UNWIND):
            await self.ex.force_close(c, f"recovered from {c.state.value}")
            return
        if len(c.legs) != 2:
            await self.ex.force_close(c, "recovered multi-leg cycle")
            return
        leg1, leg2 = c.legs
        inst2 = self.ex.registry.get(leg2.category, leg2.symbol)
        target = hedge_target(c, leg1, inst2)
        leg2.target_qty = target
        if c.state is CycleState.LEG1_PENDING:
            await self.store.transition(c, CycleState.LEG1_FILLED, "recovered: leg1 has fills")
        if c.state is CycleState.LEG1_FILLED:
            await self.store.transition(c, CycleState.LEG2_HEDGING, "recovered: re-hedge")
        if c.state is CycleState.LEG2_HEDGING:
            missing = target - leg2.filled_qty
            if missing >= inst2.min_qty:
                async with self.ex.lock(c.cycle_id):
                    ok = await self.ex._hedge(c, leg2, target)
                if not ok:
                    await self.ex.force_close(c, "recovered: re-hedge failed")
                    return
            await self.store.transition(c, CycleState.HEDGED, "recovered: hedged")
            return
        if c.state is CycleState.HEDGED:
            missing = target - (leg2.filled_qty - leg2.exit_filled_qty)
            if missing >= inst2.min_qty:
                log.warning("recovery_top_up_hedge", cycle_id=c.cycle_id, missing=str(missing))
                p = self.ex.params()
                async with self.ex.lock(c.cycle_id):
                    await self.ex._aggressive(c, leg2, leg2.side, missing, Purpose.HEDGE,
                                              self.ex.router.latency.adaptive_timeout_ms(p.hedge_timeout_ms, 30),
                                              p.max_hedge_slippage_bps)
                    self.ex.refresh_leg(c, leg2)
                if target - (leg2.filled_qty - leg2.exit_filled_qty) >= inst2.min_qty:
                    await self.ex.force_close(c, "recovered: hedge drift could not be closed")
                else:
                    await self.store.save_legs(c)
