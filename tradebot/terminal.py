"""Рыночные данные терминала и ручные сделки строго на бумажном счёте."""
from __future__ import annotations

import math
import re
import time
import uuid
from dataclasses import dataclass

from . import agents
from .engine import INTERVAL_MIN
from .desk import rules
from .exchange import PaperExchange
from .indicators import atr


class InputError(ValueError):
    pass


def symbol_of(raw) -> str:
    symbol = str(raw).upper()
    if not re.fullmatch(r"[A-Z0-9]{1,24}USDT", symbol):
        raise InputError("Укажите пару с USDT")
    return symbol


def _ticker_number(raw, *, positive=False, signed=False):
    # Bybit V5 ticker amounts are decimal strings. Keep the reported precision.
    if not isinstance(raw, str) or len(raw) > 40 or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", raw):
        return None
    n = float(raw)
    if (positive and n <= 0) or (not signed and n < 0):
        return None
    return raw


def _market_context(ticker):
    raw_time = ticker.get("nextFundingTime")
    next_time = int(raw_time) if isinstance(raw_time, str) and re.fullmatch(r"[0-9]{13}", raw_time) else None
    return dict(
        mark=_ticker_number(ticker.get("markPrice"), positive=True),
        index=_ticker_number(ticker.get("indexPrice"), positive=True),
        open_interest=_ticker_number(ticker.get("openInterest")),
        open_interest_value=_ticker_number(ticker.get("openInterestValue")),
        funding=_ticker_number(ticker.get("fundingRate"), signed=True),
        next_funding_ms=next_time,
    )


def markets(ex):
    rows = []
    for t in ex.tickers():
        sym = t.get("symbol", "")
        if not re.fullmatch(r"[A-Z0-9]{1,24}USDT", sym) or not t.get("lastPrice"):
            continue
        rows.append(dict(symbol=sym, price=t["lastPrice"], change=t.get("price24hPcnt"),
                         high=t.get("highPrice24h"), low=t.get("lowPrice24h"),
                         turnover=t.get("turnover24h"), funding=t.get("fundingRate"),
                         context=_market_context(t)))
    rows.sort(key=lambda t: float(t["turnover"] or 0), reverse=True)
    return {"tickers": rows, "time": int(time.time())}


def chart_data(ex, symbol, interval):
    bars = ex.candles(symbol, interval, 401)
    now = time.time()
    step = INTERVAL_MIN[interval] * 60000
    closed = [b for b in bars if b.ts + step <= now * 1000][-400:]
    analysis = None
    if len(closed) >= 250 and closed[-1].ts + 2 * step > now * 1000 and rules.continuous(closed, step):
        reg = agents.detect_regime(closed)
        sig, note, snap = agents.strategist(symbol, closed, reg.regime)
        analysis = dict(regime=agents.REGIMES_RU[reg.regime], note=note, why=reg.why,
                        rsi=snap.rsi, atr=snap.atr, close_time=(closed[-1].ts + step) // 1000)
        if sig:
            analysis.update(side=sig.side, entry=sig.entry, stop=sig.stop, target=sig.t2, rr=sig.reward_risk)
    return dict(candles=[dict(time=x.ts // 1000, open=x.open, high=x.high, low=x.low, close=x.close,
                              volume=x.volume) for x in bars[-300:]], analysis=analysis, time=int(now))


@dataclass(frozen=True)
class DemoOrder:
    symbol: str
    side: str
    qty: float
    entry: float
    stop: float
    target: float
    risk: float
    fees: float
    gap: float
    expires: float


def require_demo(engine):
    if engine.s.mode != "paper" or not isinstance(engine.ex, PaperExchange):
        raise InputError("Ручные заявки доступны только в деморежиме")


def _check(engine, agent, symbol, side, amount, stop, target, *, fixed_qty=None):
    require_demo(engine)
    if agent.m.active():
        raise InputError("Завершите активную миссию перед ручной сделкой")
    ex = engine.ex
    inst = ex.instrument(symbol)
    bars, age = engine.closed_candles(symbol)
    step = INTERVAL_MIN[engine.s.interval] * 60_000
    if (not rules.continuous(bars, step)
            or not rules.fresh(bars[-1].ts, step, engine.s.risk.max_data_age_min)):
        raise InputError("Нужна свежая непрерывная история для проверки риска")
    px = ex.last_price(symbol)
    stop, target = inst.round_price(stop), inst.round_price(target)
    direction = 1 if side == "Buy" else -1
    if not (px > 0 and target > 0 and stop > 0 and direction * (px - stop) > 0 and direction * (target - px) > 0):
        raise InputError("Стоп и цель должны быть по разные стороны текущей цены с учётом направления")
    volatility = atr(bars)[-1]
    sig = agents.Signal(symbol, side, "manual_demo", px, stop, target, target, volatility)
    equity = ex.equity()
    engine.risk.update_equity(equity)
    positions = ex.positions()
    plan, rejects = engine.risk.plan(sig, equity, inst, positions, 1, px, age)
    if not plan:
        raise InputError(" · ".join(rejects))
    qty = fixed_qty if fixed_qty is not None else inst.round_qty(amount / px)
    if qty < inst.min_qty or qty * px < inst.min_notional:
        raise InputError(f"Минимальный объём около {max(inst.min_qty * px, inst.min_notional):.2f} USDT, шаг {inst.qty_step:g}")
    cap = rules.limit(bars, qty, px, stop, volatility, equity, engine.s.fee_bps,
                      engine.s.risk.risk_per_trade_pct, inst)
    if not cap or cap.qty < qty:
        raise InputError("Уменьшите объём. Не пройдена проверка ликвидности или риска с комиссиями и разрывом цены")
    fees = (px + stop) * qty * ex.fee
    risk = qty * abs(px - stop) + fees
    budget = equity * engine.s.risk.risk_per_trade_pct / 100
    available = ex.available_balance()
    if qty > plan.qty or risk > budget or px * qty * (1 + ex.fee) > available:
        raise InputError(f"Уменьшите объём. Лимит риска {budget:.2f} USDT, доступный объём до {plan.notional:.2f} USDT")
    def validate_fill(price):
        # Runs under the paper broker lock. Use the snapshots read above.
        permitted, _ = engine.risk.plan(sig, equity, inst, positions, 1, price, age)
        if (not permitted or qty > permitted.qty or price * qty * (1 + ex.fee) > available
                or not rules.fresh(bars[-1].ts, step, engine.s.risk.max_data_age_min)):
            raise InputError("Изменились лимит или время свечи. Обновите расчёт")

    order = DemoOrder(symbol, side, qty, px, stop, target, risk, fees, cap.gap, time.monotonic() + 30)
    return order, validate_fill


def preview(engine, agent, body):
    require_demo(engine)
    symbol = symbol_of(body.get("symbol"))
    side = body.get("side")
    try:
        amount, stop, target = (float(body[k]) for k in ("amount", "stop", "target"))
    except (KeyError, TypeError, ValueError, OverflowError):
        raise InputError("Введите объём, стоп и цель") from None
    if side not in ("Buy", "Sell") or not all(0 < n <= 1e12 and math.isfinite(n) for n in (amount, stop, target)):
        raise InputError("Проверьте направление, объём и цены")
    order, _ = _check(engine, agent, symbol, side, amount, stop, target)
    return order


def fill_demo(engine, agent, order: DemoOrder):
    with engine.entry_lock:
        return _fill_demo(engine, agent, order)


def _fill_demo(engine, agent, order):
    if not agent.lock.acquire(blocking=False):
        raise InputError("Агент занят, обновите расчёт позже")
    try:
        require_demo(engine)
        ex = engine.ex
        if time.monotonic() >= order.expires:
            raise InputError("Расчёт устарел. Повторите проверку")
        current, validate_fill = _check(engine, agent, order.symbol, order.side, order.qty * order.entry,
                                        order.stop, order.target, fixed_qty=order.qty)

        def validate(price):
            loss = order.qty * (abs(price - order.stop) + (price + order.stop) * ex.fee)
            if (not math.isfinite(price) or price <= 0 or time.monotonic() >= order.expires
                    or abs(price / order.entry - 1) > .001
                    or loss > min(current.risk, order.risk) + 1e-8
                    or (price - order.stop) * (order.target - price) <= 0
                    or engine.risk.halted or engine.risk.paused_reason() or agent.m.active()):
                raise InputError("Цена, риск или статус счёта изменились. Обновите расчёт")
            validate_fill(price)

        result = ex.market_order(order.symbol, order.side, order.qty, order.stop, order.target,
                                 uuid.uuid4().hex, validate=validate)
        ex.set_leverage_exact(order.symbol, 1)
        engine.j.set(f"t1:{order.symbol}", None)
        engine.j.log("order", order.symbol, source="manual_demo", side=order.side, qty=order.qty,
                     price=result["avgPrice"], stop=order.stop, tp=order.target, result=result)
        return dict(ok=True, price=result["avgPrice"])
    finally:
        agent.lock.release()
