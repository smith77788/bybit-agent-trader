"""RISK: жёсткие правила в коде. Их не может отменить ни правило стратегии, ни Claude.
Любая неудача проверки = ордера нет."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path

from .agents import Signal
from .config import Settings
from .exchange import Instrument, Position
from .journal import Journal


@dataclass
class OrderPlan:
    symbol: str
    side: str
    qty: float
    entry: float
    stop: float
    t1: float
    t2: float
    notional: float
    risk_usdt: float
    checks: list[str] = field(default_factory=list)


def _day() -> int:
    return int(time.time() // 86400)


class RiskManager:
    def __init__(self, s: Settings, j: Journal):
        self.s, self.j, self.L = s, j, s.risk
        self.kill_file = s.data_dir / "KILL"

    # ----- состояние тормозов
    @property
    def halted(self) -> str | None:
        if self.kill_file.exists():
            return "найден файл KILL (аварийная остановка)"
        return self.j.get("halted")

    def halt(self, reason: str) -> None:
        self.j.set("halted", reason)
        self.j.log("brake", reason=reason)

    def resume(self) -> None:
        self.j.set("halted", None)
        self.j.set("paused_until", 0)
        self.j.set("peak_equity", None)      # после ручного рестарта пик считается заново
        if self.kill_file.exists():
            self.kill_file.unlink()
        self.j.log("resume")

    def paused_reason(self) -> str | None:
        until = self.j.get("paused_until", 0) or 0
        if until > time.time():
            return f"пауза до {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(until))} ({self.j.get('paused_why', '')})"
        return None

    def update_equity(self, eq: float) -> list[str]:
        """Вызывается регулярно. Возвращает список сработавших тормозов (для уведомления)."""
        if not math.isfinite(eq):
            raise ValueError("Недоступна оценка капитала")
        events = []
        if self.j.get("day") != _day():
            self.j.set("day", _day())
            self.j.set("day_start_equity", eq)
        start = self.j.get("day_start_equity", eq) or eq
        peak = max(self.j.get("peak_equity") or eq, eq)
        self.j.set("peak_equity", peak)
        self.j.set("last_equity", eq)
        day_loss = (start - eq) / start * 100 if start else 0
        dd = (peak - eq) / peak * 100 if peak else 0
        if dd >= self.L.max_drawdown_pct and not self.halted:
            self.halt(f"просадка {dd:.1f}% от пика ≥ лимита {self.L.max_drawdown_pct}%. Включение только вручную: /resume")
            events.append(self.halted)
        elif day_loss >= self.L.daily_loss_pct and not self.paused_reason():
            tomorrow = (_day() + 1) * 86400
            self.j.set("paused_until", tomorrow)
            self.j.set("paused_why", f"дневной убыток {day_loss:.1f}% ≥ {self.L.daily_loss_pct}%")
            self.j.log("brake", reason=self.j.get("paused_why"))
            events.append("Дневной лимит убытка: " + self.j.get("paused_why") + ". Новые сделки до 00:00 UTC запрещены.")
        return events

    def record_closed(self, pnl: float) -> str | None:
        streak = (self.j.get("loss_streak", 0) + 1) if pnl < 0 else 0
        self.j.set("loss_streak", streak)
        if streak >= self.L.cooloff_losses:
            self.j.set("loss_streak", 0)
            self.j.set("paused_until", time.time() + self.L.cooloff_hours * 3600)
            self.j.set("paused_why", f"{self.L.cooloff_losses} убыточных сделки подряд")
            self.j.log("brake", reason="cooloff")
            return f"Перерыв {self.L.cooloff_hours:g} ч после {self.L.cooloff_losses} убытков подряд."
        return None

    def stats(self) -> dict:
        eq = self.j.get("last_equity") or 0
        start = self.j.get("day_start_equity") or eq
        peak = self.j.get("peak_equity") or eq
        return {"equity": eq, "day_pnl_pct": (eq - start) / start * 100 if start else 0,
                "dd_pct": (peak - eq) / peak * 100 if peak else 0, "peak": peak}

    # ----- главная проверка перед КАЖДЫМ ордером
    def plan(self, sig: Signal, equity: float, inst: Instrument, positions: list[Position],
             committee_mult: float, price_now: float, data_age_min: float) -> tuple[OrderPlan | None, list[str]]:
        L, fails, ok = self.L, [], []

        def check(cond: bool, good: str, bad: str):
            (ok if cond else fails).append(good if cond else bad)

        if (sig.side not in ("Buy", "Sell") or not 0 < sig.size_mult <= 1
                or not all(math.isfinite(v) and v > 0 for v in
                           (price_now, equity, sig.atr, sig.entry, sig.stop, sig.t1, sig.t2))):
            return None, ["Неверные параметры сигнала, цены или капитала"]
        check(not self.halted, "бот не остановлен", f"бот остановлен: {self.halted}")
        pr = self.paused_reason()
        check(pr is None, "нет паузы", pr or "")
        if self.s.is_live:
            check(self.s.live_confirm, "реальная торговля подтверждена в .env",
                  "реальная торговля не подтверждена (LIVE_TRADING_CONFIRM)")
        check(0 < committee_mult <= 1, "комитет не наложил вето", "комитет: NO-GO")
        long = sig.side == "Buy"
        check(sig.stop > 0 and ((sig.stop < price_now) if long else (sig.stop > price_now)),
              "стоп стоит с правильной стороны", "стоп отсутствует или с неправильной стороны")
        check(0 <= data_age_min <= L.max_data_age_min, f"данные свежие ({data_age_min:.0f} мин)",
              f"данные устарели ({data_age_min:.0f} мин)")
        check(abs(price_now - sig.entry) <= 0.5 * sig.atr, "цена не убежала от точки входа",
              "цена ушла от точки входа больше чем на 0.5 ATR")
        sign = 1 if long else -1
        stop, t1, t2 = (inst.round_price(v) for v in (sig.stop, sig.t1, sig.t2))
        check(min(stop, t1, t2) > 0 and sign * (t2 - t1) >= 0 and
              sign * (t1 - price_now) > 0 and sign * (price_now - stop) > 0,
              "уровни округлены", "неверная сторона цели или стопа с учётом шага цены")
        rr = abs(t2 - price_now) / abs(price_now - stop) if price_now != stop else 0
        check(rr >= L.min_reward_risk, f"прибыль/риск {rr:.2f}", f"прибыль/риск {rr:.2f} < {L.min_reward_risk}")
        check(abs(price_now - stop) >= L.min_stop_atr * sig.atr, "стоп не слишком близко",
              f"стоп ближе {L.min_stop_atr} ATR")
        check(len(positions) < L.max_open_positions, "есть место для позиции",
              f"уже открыто {len(positions)} позиций (лимит {L.max_open_positions})")
        check(all(p.symbol != sig.symbol for p in positions), "по символу нет позиции", "по символу уже есть позиция")
        n = self.j.count_today("order")
        check(n < L.max_orders_per_day, "лимит ордеров на день не исчерпан", f"сегодня уже {n} ордеров")
        check(equity > 0, "капитал > 0", "капитал не определён")
        if fails:
            return None, fails

        risk_usdt = equity * L.risk_per_trade_pct / 100 * sig.size_mult * committee_mult
        per_unit = abs(price_now - stop) + (price_now + stop) * self.s.fee_bps / 10000
        if not math.isfinite(per_unit) or self.s.fee_bps < 0:
            return None, ["Не удалось рассчитать торговые расходы"]
        qty = risk_usdt / per_unit
        caps = [equity * L.max_position_pct / 100 / price_now,
                max(0.0, equity * L.max_leverage - sum(p.qty * p.entry for p in positions)) / price_now]
        if L.max_notional_usdt > 0:
            caps.append(L.max_notional_usdt / price_now)
        qty = inst.round_qty(min([qty] + caps))
        if qty < inst.min_qty or qty * price_now < inst.min_notional:
            return None, [f"размер {qty} меньше минимального на бирже (мин. {inst.min_qty}, {inst.min_notional} USDT): "
                          "капитала мало для такого риска"]
        plan = OrderPlan(sig.symbol, sig.side, qty, price_now, stop, t1, t2, qty * price_now, qty * per_unit, ok)
        return plan, []
