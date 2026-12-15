"""Offline BITCHANGE mission-cycle replay. No API, account, or order integration.

Input: JSON object {symbol: [Candle fields, …]}, already closed, UTC-aligned
same-interval candles. Output: JSON reports starting fresh for each scenario.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from tradebot.backtest import WARMUP, prepare
from tradebot.indicators import Candle


@dataclass(frozen=True)
class Limits:
    capital: float = 5.0
    goal: float = 50.0
    loss_limit: float = 1.0
    leverage: int = 1
    max_trades: int = 5
    max_bars: int = 48
    max_cycles: int = 3
    fee_bps: float = 5.5
    slip_bps: float = 3.0

    def validate(self):
        for x in (self.capital, self.goal, self.loss_limit, self.fee_bps, self.slip_bps):
            if type(x) not in (int, float) or not math.isfinite(x):
                raise ValueError("non-finite or invalid parameters")
        if not 0.01 <= self.capital < self.goal <= 1e9 or not 0 < self.loss_limit <= self.capital:
            raise ValueError("invalid budget, goal or loss limit")
        if self.fee_bps < 0 or self.slip_bps < 0 or self.fee_bps + self.slip_bps >= 1000:
            raise ValueError("invalid simulation costs")
        for x, lo, hi in ((self.leverage, 1, 100), (self.max_trades, 1, 100),
                          (self.max_bars, 1, 10000), (self.max_cycles, 1, 100)):
            if type(x) is not int or not lo <= x <= hi:
                raise ValueError("invalid discrete limit")


@dataclass(frozen=True)
class Candidate:
    symbol: str
    signal: object
    activity: float


@dataclass(frozen=True)
class BarSet:
    ts: int
    bars: dict
    candidates: tuple


def build_tape(data):
    if not isinstance(data, dict) or not 1 <= len(data) <= 12:
        raise ValueError("expected 1–12 aligned symbols")
    grid, by_symbol = None, {}
    for symbol, bars in sorted(data.items()):
        if not re.fullmatch(r"[A-Z0-9]{1,24}", symbol) or not WARMUP + 1 <= len(bars) <= 20_000:
            raise ValueError("invalid symbol or history length")
        ts = tuple(c.ts for c in bars)
        if any(type(t) is not int or t < 0 for t in ts):
            raise ValueError("invalid timestamps")
        step = ts[1] - ts[0]
        if step < 60_000 or ts[0] % step:
            raise ValueError("expected an aligned positive interval")
        if grid is not None and ts != grid:
            raise ValueError("symbol timelines must match exactly")
        grid = ts
        frames = prepare(bars, symbol)
        width = max(1, (86_400_000 + step - 1) // step)
        # Use up to 24h of *prior* completed bars. No current OHLC in scoring.
        by_symbol[symbol] = (bars, frames, width)
    for i, t in enumerate(grid[WARMUP:], WARMUP):
        current, candidates = {}, []
        for symbol, (bars, frames, width) in by_symbol.items():
            f = frames[i - WARMUP]
            current[symbol] = f.bar
            if f.signal:
                past = bars[max(0, i - width):i]
                lo = min(b.low for b in past)
                activity = 1.5 * abs(past[-1].close / past[0].open - 1)
                activity += 0.5 * (max(b.high for b in past) / lo - 1)
                candidates.append(Candidate(symbol, f.signal, activity))
        yield BarSet(t, current, tuple(candidates))


def select(candidates, opens, cost, policy):
    admitted, skipped = [], []
    if policy not in ("activity", "selective"):
        raise ValueError("unknown policy")
    for c in candidates:
        s, px = c.signal, opens[c.symbol]
        if s.side not in ("Buy", "Sell"):
            skipped.append((c.symbol, "side"))
            continue
        sign = 1 if s.side == "Buy" else -1
        per_unit = sign * (px - s.stop) + (px + s.stop) * cost
        net = sign * (s.t2 - px) - (px + s.t2) * cost
        if (min(px, s.stop, s.t2) <= 0 or not 0 < s.size_mult <= 1
                or sign * (px - s.stop) <= 0 or sign * (s.t1 - px) <= 0
                or sign * (s.t2 - s.t1) < 0 or per_unit <= 0 or net <= 0):
            skipped.append((c.symbol, "invalid_levels"))
            continue
        gross_r = sign * (s.t2 - px) / abs(px - s.stop)
        if gross_r < 1.5:
            skipped.append((c.symbol, "gross_rr"))
            continue
        net_r = net / per_unit
        if policy == "selective":
            if s.regime in ("nervous", "free_fall"):
                skipped.append((c.symbol, "regime"))
                continue
            if abs(px - s.stop) / px > 0.10 or net_r < 1.5:
                skipped.append((c.symbol, "stop_or_cost"))
                continue
        score = net_r if policy == "selective" else c.activity
        admitted.append((-score, c.symbol, c, sign, per_unit, net_r))
    best = min(admitted, default=None, key=lambda row: row[:2])
    return (best[2:] if best else None), skipped


def exit_on_bar(bar, sign, stop, target, risk_boundary):
    """Conservative inside a bar: adverse trigger wins; observed gaps fill at open."""
    if sign * (bar.open - risk_boundary) <= 0:
        return bar.open, "risk_gap"
    if sign * (bar.open - stop) <= 0:
        return bar.open, "stop_gap"
    if sign * (bar.open - target) >= 0:
        return target, "target"
    adverse = bar.low if sign == 1 else bar.high
    favorable = bar.high if sign == 1 else bar.low
    # On a continuous move the closer adverse trigger crosses first.
    if sign * (adverse - stop) <= 0 or sign * (adverse - risk_boundary) <= 0:
        return (risk_boundary, "risk_limit") if sign * (risk_boundary - stop) >= 0 else (stop, "stop")
    if sign * (favorable - target) >= 0:
        return target, "target"
    return None


def run(tape, cfg, policy):
    cfg.validate()
    if policy not in ("activity", "selective"):
        raise ValueError("unknown policy")
    if not tape:
        raise ValueError("no replay frames")
    cost = (cfg.fee_bps + cfg.slip_bps) / 10_000
    cash, results, cursor, peak, drawdown = cfg.capital, [], 0, cfg.capital, 0.0
    # Loss budget is global across cycles. Never increase risk to recover a loss.
    floor = cfg.capital - cfg.loss_limit
    trade_budget = cfg.loss_limit / cfg.max_trades
    while cursor < len(tape) and len(results) < cfg.max_cycles and floor < cash < cfg.goal:
        start, steps, skips, scanned, pos = cash, [], {}, 0, None
        until = min(len(tape), cursor + cfg.max_bars)
        started = tape[cursor].ts
        reason = "history_end" if until == len(tape) else "time_limit"
        while cursor < until:
            f = tape[cursor]
            cursor += 1
            if pos is None:
                scanned += 1
                choice, rejected = select(f.candidates, {s: b.open for s, b in f.bars.items()}, cost, policy)
                for _, why in rejected:
                    skips[why] = skips.get(why, 0) + 1
                if choice:
                    c, sign, per_unit, net_r = choice
                    px = f.bars[c.symbol].open
                    # Reserve entry and stressed exit costs from simulated cash.
                    qty = min(cash / (px * (1 / cfg.leverage + 2 * cost)),
                              min(trade_budget * c.signal.size_mult, cash - floor) / per_unit)
                    if qty > 0 and math.isfinite(qty):
                        pos = c, sign, qty, px, f.ts, net_r
            if pos:
                c, sign, qty, px, opened, net_r = pos
                bar = f.bars[c.symbol]
                # Solve net P&L, including both side costs, at the session loss floor.
                boundary = ((floor - cash) / qty + (sign + cost) * px) / (sign - cost)
                found = exit_on_bar(bar, sign, c.signal.stop, c.signal.t2, boundary)
                if not found and cursor == until:
                    found = bar.close, "cycle_end"
                if found:
                    price, detail = found
                    net = (sign * (price - px) - cost * (price + px)) * qty
                    before = cash
                    cash += net
                    if detail == "risk_limit":
                        cash = floor  # algebraically equal; do not let rounding reopen
                    peak = max(peak, cash)
                    drawdown = max(drawdown, (peak - cash) / peak)
                    steps.append(dict(symbol=c.symbol, strategy=c.signal.strategy, regime=c.signal.regime,
                                      side=c.signal.side, entry_ts=opened, exit_ts=f.ts, entry=px,
                                      exit=price, notional=qty * px, net_r_at_open=net_r,
                                      pnl=cash - before, reason=detail))
                    pos = None
                    if cash <= floor:
                        reason = "loss_limit"
                        break
                    if cash >= cfg.goal:
                        reason = "goal"
                        break
                    if len(steps) >= cfg.max_trades:
                        reason = "trade_limit"
                        break
        if not steps and reason in ("time_limit", "history_end"):
            detail = "no_signal"
        else:
            detail = reason
        results.append(dict(cycle=len(results) + 1, start_ts=started, end_ts=tape[cursor-1].ts,
                            pnl=cash-start, trades=len(steps), reason=detail,
                            end_condition=reason, scanned=scanned, rejects=skips, steps=steps))
    end = ("loss_limit" if cash <= floor else "goal" if cash >= cfg.goal else
           "history_end" if cursor == len(tape) else "cycle_limit")
    return dict(policy=policy, assumptions=asdict(cfg), ending_cash=cash, pnl=cash-cfg.capital,
                realized_drawdown_pct=100*drawdown, end=end, cycles=results)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("history", type=Path)
    p.add_argument("--from-ts", type=int, required=True, help="frozen evaluation start, UTC ms")
    p.add_argument("--leverage", type=int, nargs="+", default=[1, 5, 25, 50])
    p.add_argument("--capital", type=float, default=5)
    p.add_argument("--goal", type=float, default=50)
    p.add_argument("--loss-limit", type=float, default=1)
    p.add_argument("--max-bars", type=int, default=48)
    p.add_argument("--max-cycles", type=int, default=3)
    a = p.parse_args()
    if a.from_ts < 0 or len(a.leverage) > 8 or a.history.stat().st_size > 50_000_000:
        p.error("invalid timestamp, too many scenarios or history file too large")
    source = a.history.read_bytes()
    data = {s: [Candle(**b) for b in bars] for s, bars in json.loads(source).items()}
    tape = [f for f in build_tape(data) if f.ts >= a.from_ts]
    reports = []
    for lev in dict.fromkeys([1, *a.leverage]):
        for multiplier in (1, 2):
            cfg = Limits(capital=a.capital, goal=a.goal, loss_limit=a.loss_limit, leverage=lev,
                         max_bars=a.max_bars, max_cycles=a.max_cycles,
                         fee_bps=5.5*multiplier, slip_bps=3*multiplier)
            reports.extend(run(tape, cfg, policy) for policy in ("activity", "selective"))
    print(json.dumps(dict(mode="offline_replay", history_sha256=hashlib.sha256(source).hexdigest(),
                          evaluation_start=a.from_ts, scopes=[
        "Activity is a historical proxy, not production order-book ranking.",
        "No funding, order-book, lot minima, or exchange liquidation model.",
        "Loss floor is a simulated trigger, not a guaranteed bound; gaps can exceed it.",
        "The selective thresholds are hypotheses, not a claim of profitability.",
    ], reports=reports), allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
