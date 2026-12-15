"""TriangularArbitrageStrategy: intra-exchange conversion cycles USDT → A → B → USDT on spot.

Screening: a currency graph is built from every spot instrument; each tradeable direction is an edge with
weight −ln(rate after taker fee) at the touch. Bellman-Ford from USDT finds negative cycles (∏ rates > 1).
Validation: every candidate cycle of length 3 through USDT is re-priced by walking the L2 books for the actual
trade size, carrying base-coin fees and lot rounding from leg to leg. The Gatekeeper admits it only if the
net result in USDT beats the threshold. Execution: three capped IOC legs in sequence; any shortfall converts
every leftover coin back to USDT (emergency unwind).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

from ..config import StrategyName
from ..core.ids import CycleIdFactory
from ..core.math import gatekeeper
from ..core.math.precision import floor_to
from ..core.types import ZERO, Category, Instrument, Side
from ..execution.state_machine import Cycle, CycleState, Leg
from ..ops.logging import get
from .base import AlphaOpportunity, BaseAlphaStrategy, MarketContext

log = get(__name__)
QUOTE = "USDT"


@dataclass(frozen=True, slots=True)
class Edge:
    src: str
    dst: str
    inst: Instrument
    side: Side          # BUY: src is quote, dst is base; SELL: src is base, dst is quote
    weight: float       # −ln(rate)


def build_edges(instruments: list[Instrument], prices: dict[str, tuple[float, float]],
                taker: dict[str, float]) -> list[Edge]:
    edges = []
    for inst in instruments:
        if not inst.trading or inst.symbol not in prices:
            continue
        bid, ask = prices[inst.symbol]
        f = taker.get(inst.symbol, 0.001)
        if ask > 0:
            edges.append(Edge(inst.quote, inst.base, inst, Side.BUY, -math.log((1 / ask) * (1 - f))))
        if bid > 0:
            edges.append(Edge(inst.base, inst.quote, inst, Side.SELL, -math.log(bid * (1 - f))))
    return edges


def bellman_ford_cycles(edges: list[Edge], source: str, max_len: int = 3) -> list[list[Edge]]:
    """Negative cycles reachable from ``source`` that pass through it, with at most ``max_len`` edges.

    Standard Bellman-Ford relaxation (|V|−1 rounds) followed by one more round: every edge that still relaxes
    lies on or leads to a negative cycle; the cycle is recovered by walking predecessors |V| steps back.
    """
    nodes = {e.src for e in edges} | {e.dst for e in edges}
    dist = {n: math.inf for n in nodes}
    pred: dict[str, Edge | None] = {n: None for n in nodes}
    dist[source] = 0.0
    for _ in range(len(nodes) - 1):
        changed = False
        for e in edges:
            if dist[e.src] + e.weight < dist[e.dst] - 1e-15:
                dist[e.dst] = dist[e.src] + e.weight
                pred[e.dst] = e
                changed = True
        if not changed:
            break
    cycles: list[list[Edge]] = []
    seen: set[tuple[str, ...]] = set()
    for e in edges:
        if dist[e.src] + e.weight >= dist[e.dst] - 1e-15:
            continue
        node = e.dst
        pred[node] = e
        for _ in range(len(nodes)):
            pe = pred[node]
            if pe is None:
                break
            node = pe.src
        cycle: list[Edge] = []
        cur = node
        for _ in range(len(nodes) + 1):
            pe = pred[cur]
            if pe is None:
                cycle = []
                break
            cycle.append(pe)
            cur = pe.src
            if cur == node:
                break
        cycle.reverse()
        if not cycle or len(cycle) > max_len or source not in {c.src for c in cycle}:
            continue
        while cycle[0].src != source:
            cycle.append(cycle.pop(0))
        key = tuple(c.inst.symbol + c.side.value for c in cycle)
        if key not in seen:
            seen.add(key)
            cycles.append(cycle)
    return cycles


def triangles(edges: list[Edge], source: str) -> list[list[Edge]]:
    """All 3-edge cycles through ``source`` with ∏ rates > 1 at the touch (exhaustive complement to B-F,
    which reports at most one cycle per relaxed edge)."""
    out_of: dict[str, list[Edge]] = {}
    for e in edges:
        out_of.setdefault(e.src, []).append(e)
    found = []
    for e1 in out_of.get(source, []):
        for e2 in out_of.get(e1.dst, []):
            if e2.dst == source:
                continue
            for e3 in out_of.get(e2.dst, []):
                if e3.dst == source and e1.weight + e2.weight + e3.weight < 0:
                    found.append([e1, e2, e3])
    return found


class TriangularArbitrageStrategy(BaseAlphaStrategy):
    name = StrategyName.TRIANGULAR
    tag = "tri"

    def __init__(self, ctx: MarketContext, max_cycles_checked: int = 10) -> None:
        super().__init__(ctx)
        self.max_cycles_checked = max_cycles_checked
        self.ids = CycleIdFactory()
        self._watch: list[tuple[Category, str]] = []

    def symbols_of_interest(self) -> list[tuple[Category, str]]:
        return self._watch

    def _edges(self) -> list[Edge]:
        prices, taker = {}, {}
        insts = self.ctx.registry.all(Category.SPOT)
        for inst in insts:
            t = self.ctx.ticker(Category.SPOT, inst.symbol)
            if t is not None and t.bid > 0 and t.ask > 0:
                prices[inst.symbol] = (float(t.bid), float(t.ask))
            taker[inst.symbol] = float(self.ctx.fees.get(Category.SPOT, inst.symbol).taker)
        return build_edges(insts, prices, taker)

    def simulate(self, cycle: list[Edge], start_quote: Decimal) -> tuple[Decimal, list[Decimal], float, float] | None:
        """Walk L2 books leg by leg. Returns (final USDT, leg quantities, touch-gross bps, slippage bps)."""
        amount = start_quote
        qtys: list[Decimal] = []
        slip_total = 0.0
        for e in cycle:
            book = self.ctx.book(e.inst)
            if book is None:
                return None
            f = Decimal(str(self.ctx.fees.get(Category.SPOT, e.inst.symbol).taker))
            if e.side is Side.BUY:
                qty = floor_to(amount / Decimal(str(book.best_ask())), e.inst.step)
                est = book.simulate_execution(True, float(qty)) if qty >= e.inst.min_qty else None
                while est is not None and est.complete and qty * Decimal(str(est.vwap_price)) > amount:
                    qty = floor_to(amount / Decimal(str(est.vwap_price)), e.inst.step)    # spend ≤ what we hold
                    est = book.simulate_execution(True, float(qty)) if qty >= e.inst.min_qty else None
                if est is None or not est.complete:
                    return None
                amount = qty * (1 - f)                       # base-coin fee on a spot buy
            else:
                qty = floor_to(amount, e.inst.step)
                if qty < e.inst.min_qty:
                    return None
                est = book.simulate_execution(False, float(qty))
                if not est.complete:
                    return None
                amount = qty * Decimal(str(est.vwap_price)) * (1 - f)
            slip_total += est.slippage_bps
            qtys.append(qty)
        gross = 1.0
        for e in cycle:
            book = self.ctx.book(e.inst)
            assert book is not None
            gross *= (1 / book.best_ask()) if e.side is Side.BUY else book.best_bid()
        return amount, qtys, (gross - 1) * 10_000, slip_total

    async def scan(self, budget: Decimal, exposure: dict[str, Decimal]) -> list[AlphaOpportunity]:
        ctx = self.ctx
        edges = self._edges()
        cands = bellman_ford_cycles(edges, QUOTE) + triangles(edges, QUOTE)
        uniq: dict[tuple[str, ...], list[Edge]] = {}
        for cyc in cands:
            uniq.setdefault(tuple(e.inst.symbol + e.side.value for e in cyc), cyc)
        cands = sorted(uniq.values(), key=lambda c: sum(e.weight for e in c))[: self.max_cycles_checked]
        self._watch = sorted({(Category.SPOT, e.inst.symbol) for c in cands for e in c})
        out = []
        for cyc in cands:
            if len(cyc) != 3 or not all(ctx.cb.allows_new_risk(e.inst.symbol) for e in cyc):
                continue
            cap = min(budget, Decimal(str(ctx.settings.max_single_order_equity_frac)) * ctx.equity)
            if cap <= 0:
                continue
            sim = self.simulate(cyc, cap)
            if sim is None:
                continue
            final, qtys, gross_bps, slip_bps = sim
            fees_bps = sum(float(ctx.fees.get(Category.SPOT, e.inst.symbol).taker) for e in cyc) * 10_000
            ev = gatekeeper.evaluate(gross_bps, fees_bps, slip_bps, 0.0, ctx.settings.min_ev_bps,
                                     (f"net={float((final / cap - 1) * 10_000):.2f}bps",))
            if not ev.admitted or final <= cap:
                continue
            key = "→".join([cyc[0].src] + [e.dst for e in cyc])
            out.append(AlphaOpportunity(self.name, key, tuple(e.inst for e in cyc), ev, cap, 1.0,
                                        ev.net_ev_bps * 3600,
                                        {"sides": [e.side.value for e in cyc], "qtys": [str(q) for q in qtys]}))
        out.sort(key=lambda o: o.score, reverse=True)
        return out[:1]

    async def execute(self, opp: AlphaOpportunity) -> Cycle | None:
        legs = [Leg(i + 1, Category.SPOT, inst.symbol, Side(side), Decimal(q))
                for i, (inst, side, q) in enumerate(zip(opp.instruments, opp.plan["sides"], opp.plan["qtys"]))]
        cid = self.ids.new(self.tag)
        c = Cycle(cid, self.name.value, CycleState.INIT, legs, trace_id=cid, entry_ev_bps=opp.ev.net_ev_bps,
                  meta={"unwind": "to_quote", "quote": QUOTE, "path": opp.key})
        return await self.ctx.executor.run_sequence(c, slippage_bps=20.0)

    async def manage(self, cycles: list[Cycle], best_new: list[AlphaOpportunity]) -> None:
        for c in cycles:
            if c.state is not CycleState.CLOSED:
                await self.ctx.executor.force_close(c, "stale triangular cycle")
