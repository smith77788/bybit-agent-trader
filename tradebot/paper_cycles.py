"""Bounded, one-position cycles for the local Paper financial ledger.
The owning exchange holds its lock and persists session/position in one snapshot.
Neither this module nor its UI-facing snapshot can submit an order.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Session:
    id: str
    deadline: float
    goal_profit: float
    loss_limit: float
    max_cycles: int

    def __post_init__(self):
        if not isinstance(self.id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", self.id):
            raise ValueError("invalid paper session ID")
        if not all(type(v) in (int, float) and math.isfinite(v) and v > 0
                   for v in (self.deadline, self.goal_profit, self.loss_limit)):
            raise ValueError("invalid paper session limits")
        if type(self.max_cycles) is not int or not 1 <= self.max_cycles <= 100:
            raise ValueError("invalid number of cycles")


class CycleRefused(ValueError):
    """Known pre-fill refusal. No cycle, fee, or position was written."""


def terms(state, spec, now=None):
    now = time.time() if now is None else now
    if state is not None and state["spec"] != asdict(spec):
        return "session_mismatch"
    rows = state["cycles"] if state else []
    if rows and rows[-1]["state"] == "open":
        return "position_open"
    pnl = sum(row["pnl"] for row in rows)
    if pnl >= spec.goal_profit:
        return "goal_reached"
    if pnl <= -spec.loss_limit + 1e-9:
        return "loss_limit"
    if sum(min(row["pnl"], 0) for row in rows) <= -spec.loss_limit + 1e-9:
        return "risk_exhausted"
    if now >= spec.deadline:
        return "expired"
    if len(rows) >= spec.max_cycles:
        return "cycle_limit"
    return "ready"


def budget(state, spec):
    reason = terms(state, spec)
    if reason != "ready":
        raise CycleRefused(reason)
    losses = sum(min(row["pnl"], 0) for row in state["cycles"]) if state else 0.0
    # Do not fund a risk increase with wins and do not increase size after a loss.
    return min(spec.loss_limit / spec.max_cycles, spec.loss_limit + losses)


def check_entry(state, spec, price, stop, qty, fee):
    stop_budget = budget(state, spec)
    if not all(math.isfinite(v) and v > 0 for v in (price, stop, qty)) or not math.isfinite(fee) or fee < 0:
        raise CycleRefused("invalid_risk")
    loss_at_stop = qty * (abs(price - stop) + (price + stop) * fee)
    if not math.isfinite(loss_at_stop) or loss_at_stop > stop_budget + 1e-9:
        raise CycleRefused("stop_budget")
    return loss_at_stop


def entry(state, spec, order_id, symbol, price, qty, stop_risk, opened):
    if state is None:
        state = {"spec": asdict(spec), "cycles": []}
    state["cycles"].append({"cycle": len(state["cycles"]) + 1, "state": "open",
                            "order_id": order_id, "symbol": symbol, "entry": price,
                            "qty": qty, "stop_risk": stop_risk, "opened_at": opened})
    return state


def settle(state, symbol, price, pnl, why, closed_at):
    if not state or not state["cycles"]:
        return None
    row = state["cycles"][-1]
    if row["state"] != "open" or row["symbol"] != symbol:
        return None
    row.update(state="closed", exit=price, pnl=pnl, reason=why, closed_at=closed_at)
    return row["order_id"]
