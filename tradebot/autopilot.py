"""Автотрейдинг (Autopilot) — бэкенд-режим «агенты в фоне ищут лучшие пары и торгуют сами».

Отличие от job_scan: job_scan смотрит только фиксированный список S.symbols. Autopilot (SCOUT)
сканирует весь ликвидный рынок Bybit, ранжирует пары по моменту/ликвидности, и по лучшим кандидатам
прогоняет тот же конвейер REGIME→STRATEGIST→COMMITTEE→RISK. Ордер открывается ТОЛЬКО через ENG.execute,
то есть через риск-менеджер: размер от стопа, стоп обязателен, все лимиты в силе. Обойти их нельзя.

Этот модуль — бэкенд-зона. Фронтенд его не трогает: он лишь дергает /api/autopilot (см. docs/API_CONTRACT.md).
"""
from __future__ import annotations

from contextlib import closing
import json
import logging
import math
import os
import sqlite3
import time
from threading import Lock

from .exchange import PaperExchange
from .paper_cycles import CycleRefused, Session

log = logging.getLogger(__name__)

DEFAULT = {
    "enabled": False,          # по умолчанию выключено: реальная торговля — только по явному решению
    "max_positions": 2,        # сколько позиций autopilot держит одновременно
    "max_orders_per_day": 6,   # потолок новых автосделок в сутки
    "scan_top": 8,             # сколько верхних по обороту пар рассматривать за тик
    "min_turnover_musd": 50.0, # минимальный оборот за 24ч, млн USDT (ликвидность)
    "max_spread_bps": 8.0,     # не торгуем пары с широким спредом
}
KEY = "autopilot"
POS_PREFIX = "autopilot_sym:"
TICK_RECEIPT = "autopilot:last_tick"


def net_reward_risk(plan, entry, fee_bps):
    """Expected target/stop payoff net of configured taker fees (not win probability)."""
    if plan.side not in ("Buy", "Sell"):
        return None
    if not all(math.isfinite(v) and v > 0 for v in (entry, plan.stop, plan.t2)):
        return None
    if not math.isfinite(fee_bps) or not 0 <= fee_bps < 10_000:
        return None
    direction = 1 if plan.side == "Buy" else -1
    downside = direction * (entry - plan.stop)
    upside = direction * (plan.t2 - entry)
    if downside <= 0 or upside <= 0:
        return None
    cost = fee_bps / 10_000
    loss = downside + (entry + plan.stop) * cost
    reward = upside - (entry + plan.t2) * cost
    return reward / loss if reward > 0 and math.isfinite(reward / loss) else None


class Autopilot:
    def __init__(self, eng, agent):
        self.e = eng
        self.a = agent
        self.j = eng.j
        self._admission = Lock()
        self._revision = 0
        self._rank_net = os.getenv("PAPER_AUTOPILOT_RANK_NET") == "1"
        self._cycle_spec = None
        self._cycle_invalid = False
        raw = os.getenv("PAPER_AUTOPILOT_SESSION")
        self._managed_cycles = raw is None and os.getenv("PAPER_CYCLE_CONTROL") == "1"
        if self._managed_cycles:
            self._rank_net = True
        if raw is not None:
            try:
                self._cycle_spec = Session(**json.loads(raw))
                self._rank_net = True
            except (TypeError, ValueError):
                self._cycle_invalid = True
                log.warning("autopilot: invalid Paper session; entries disabled")
        if self.is_paper():
            log.info("Paper autopilot configuration: cycle_setup=%s fee_adjusted_rank=%s",
                     self._cycle_setup_config(), self._rank_net)

    def _cycle_setup_config(self):
        if self._cycle_invalid:
            return "invalid_config"
        if self._cycle_spec is not None:
            return "fixed_session"
        if not self._managed_cycles:
            return "off"
        if not isinstance(self.e.ex, PaperExchange):
            return "broker_unavailable"
        if len(self.e.s.allowed_user_ids) != 1:
            return "single_owner_required"
        return "available"

    def _receipt_path(self):
        # The Engine owns the KV schema. This receipt uses a separate SQLite
        # connection to the same DB, never the Engine's active transaction.
        return self.e.s.data_dir / "journal.sqlite"

    def _save_tick_receipt(self, receipt) -> None:
        with closing(sqlite3.connect(self._receipt_path(), timeout=0.1)) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (TICK_RECEIPT, json.dumps(receipt)))
                db.commit()
            except Exception:
                db.rollback()
                raise

    def _read_tick_receipt(self) -> dict | None:
        try:
            uri = self._receipt_path().resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
                row = db.execute("SELECT v FROM kv WHERE k=?", (TICK_RECEIPT,)).fetchone()
            data = json.loads(row[0]) if row else None
            return data if isinstance(data, dict) else None
        except (OSError, sqlite3.Error, ValueError, TypeError):
            # A damaged optional row must not turn a saved config change into an error.
            return None

    def is_paper(self) -> bool:
        # This release of the automatic scanner is explicitly a demo pilot.
        return self.e.s.mode == "paper"

    def _managed_spec(self):
        if (not self.is_paper() or not isinstance(self.e.ex, PaperExchange)
                or len(self.e.s.allowed_user_ids) != 1):
            raise CycleRefused("cycle_control_unavailable")
        return self.e.ex.configured_cycle()

    def create_cycle(self, owner, body):
        with self._admission:
            if not self._managed_cycles or self.e.s.allowed_user_ids != {owner}:
                raise PermissionError("owner-only Paper session")
            current = self._managed_spec()
            spec = Session(**body)
            if current is not None and current.id == spec.id and current == spec:
                return
            if self.config()["enabled"]:
                raise CycleRefused("stop_autopilot_first")
            if (spec.loss_limit > self.e.s.mission_max_budget or spec.goal_profit > 100_000
                    or spec.deadline > time.time() + 7 * 86400):
                raise ValueError("cycle bounds")
            self.e.ex.create_cycle_session(spec)
            self._revision += 1

    # ---------- конфигурация (хранится в журнале)
    def config(self) -> dict:
        return {**DEFAULT, **(self.j.get(KEY) or {})}

    def set_config(self, patch: dict) -> dict:
        with self._admission:
            if not self.is_paper():
                raise ValueError("Автотрейд доступен только на демосчёте")
            if "enabled" in patch and type(patch["enabled"]) is not bool:
                raise ValueError("enabled должен быть логическим значением")
            if self._managed_cycles and patch.get("enabled") is True:
                spec = self._managed_spec()
                if spec is None or self.e.ex.cycle_status(spec)["status"] != "ready":
                    raise CycleRefused("session_not_ready")
            cfg = self.config()
            previous = cfg.copy()
            for k, v in patch.items():
                if k not in DEFAULT:
                    continue
                if k == "enabled":
                    cfg[k] = v
                else:
                    cfg[k] = max(0, int(v)) if type(DEFAULT[k]) is int else max(0.0, float(v))
            cfg["max_positions"] = min(cfg["max_positions"], self.e.s.risk.max_open_positions)
            cfg["scan_top"] = min(cfg["scan_top"], 25)
            if cfg != previous:
                self.j.set(KEY, cfg)
                self._revision += 1
                self.j.log("autopilot_config", **cfg)
            return cfg

    # ---------- SCOUT: ранжирование пар по возможности быстрого движения
    def rank(self, top: int, min_turnover: float, max_spread: float) -> list[dict]:
        rows = self.a._scan(min_turnover, max(top * 3, 15))
        scored = []
        for r in rows:
            spread = r.get("spread_bps")
            if spread is None or not 0 <= spread <= max_spread:
                continue
            chg = abs(r.get("chg24h_pct") or 0)
            rng = r.get("range24h_pct") or 0
            # момент + внутридневной размах, с лёгким весом ликвидности
            score = chg * 1.5 + rng * 0.5 + min(r.get("turnover_musd") or 0, 500) / 500
            scored.append((score, r))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [r for _, r in scored[:top]]

    def _auto_positions(self, positions) -> list:
        return [p for p in positions if self.j.get(POS_PREFIX + p.symbol)]

    # ---------- один фоновый такт
    def tick(self) -> list[str]:
        with self._admission:
            if not self.is_paper():
                return []
            cfg = self.config()
            revision = self._revision
            try:
                cycle_spec = self._managed_spec() if self._managed_cycles else self._cycle_spec
            except CycleRefused:
                cycle_spec = None
        started = time.time()
        checked = candidates = 0
        msgs: list[str] = []

        outcome = None

        def finish(reason):
            nonlocal outcome
            outcome = reason
            return msgs

        def run():
            nonlocal candidates, checked
            if not cfg["enabled"] or not self.e.s.legacy_directional:
                return finish("disabled")
            if self._cycle_invalid or (self._managed_cycles and cycle_spec is None):
                return finish("disabled")
            if cycle_spec and self.e.ex.cycle_status(cycle_spec)["status"] != "ready":
                return finish("no_entry")
            if self.e.risk.halted or self.e.risk.paused_reason():
                return finish("risk_paused")
            if cfg["scan_top"] == 0:
                return finish("no_candidates")
            try:
                positions = self.e.ex.positions()
                if len(self._auto_positions(positions)) >= cfg["max_positions"]:
                    return finish("position_limit")
                if self.j.count_today("autopilot_order") >= cfg["max_orders_per_day"]:
                    return finish("daily_limit")
                rows = self.rank(cfg["scan_top"], cfg["min_turnover_musd"], cfg["max_spread_bps"])
            except Exception:
                finish("data_unavailable")
                raise
            candidates = len(rows)
            if not candidates:
                return finish("no_candidates")
            held = {p.symbol for p in positions}
            analysis_failed = False
            guard = None
            if self._rank_net:
                viable = []
                for cand in rows:
                    sym = cand["symbol"]
                    if sym in held:
                        continue
                    with self._admission:
                        if not self.is_paper() or self._revision != revision:
                            return finish("control_changed")
                    try:
                        checked += 1
                        analysis = self.e.analyze(sym, with_committee=False)
                        if analysis.plan is None or analysis.signal is None:
                            continue
                        score = net_reward_risk(analysis.plan, analysis.plan.entry, self.e.s.fee_bps)
                        if score is not None and score >= self.e.s.risk.min_reward_risk:
                            viable.append((-score, sym, analysis.signal))
                    except Exception:
                        analysis_failed = True
                        log.warning("autopilot: candidate evaluation did not complete")
                if not viable:
                    return finish("partial" if analysis_failed else "no_entry")
                _, selected, signal = min(viable, key=lambda row: row[:2])
                expected = (signal.symbol, signal.side, signal.strategy, signal.bar_ts)

                def guard(fresh, plan, price):
                    actual = (fresh.symbol, fresh.side, fresh.strategy, fresh.bar_ts)
                    score = net_reward_risk(plan, price, self.e.s.fee_bps)
                    return (self.is_paper() and actual == expected and score is not None
                            and score >= self.e.s.risk.min_reward_risk)

                rows = [{"symbol": selected}]
            for cand in rows:
                sym = cand["symbol"]
                if sym in held:
                    continue
                admitted = False
                try:
                    if guard is None:
                        checked += 1
                        a = self.e.analyze(sym, with_committee=False)
                        if not a.plan:
                            continue
                    # The existing revision fence still governs admission.
                    with self._admission:
                        if not self.is_paper() or self._revision != revision:
                            return finish("control_changed")
                        if self.j.count_today("autopilot_order") >= cfg["max_orders_per_day"]:
                            return finish("daily_limit")
                        current = self.e.ex.positions()
                        if len(self._auto_positions(current)) >= cfg["max_positions"]:
                            return finish("position_limit")
                        if any(p.symbol == sym for p in current):
                            continue
                        admitted = True
                        opts = {"cycle": cycle_spec} if cycle_spec is not None else {}
                        plan, _ = (self.e.execute(sym, entry_rule=guard, **opts) if guard is not None
                                   else self.e.execute(sym))
                        if plan:
                            self.j.set(POS_PREFIX + sym, int(time.time()))
                            self.j.log("autopilot_order", sym, plan=plan.__dict__)
                            msgs.append(f"🛰 Демо-автотрейд (направленный, бумага) открыл {sym}: "
                                        f"{'LONG' if plan.side == 'Buy' else 'SHORT'} {plan.qty:g} шт. "
                                        f"по ~{plan.entry:g}, стоп {plan.stop:g}, риск {plan.risk_usdt:.2f} USDT")
                            return finish("recorded_order")
                except Exception:
                    log.warning("autopilot: candidate evaluation did not complete")
                    # Post-admission exceptions must not result in a second attempt.
                    if admitted:
                        return finish("outcome_unknown")
                    analysis_failed = True
            return finish("partial" if analysis_failed else "no_entry")

        try:
            return run()
        finally:
            # Save after releasing the admission lock. Diagnostics never grant
            # execution, repeat it, or replace the earlier order acknowledgement.
            if outcome is not None and self.is_paper():
                try:
                    self._save_tick_receipt({"started_at": started, "finished_at": max(started, time.time()),
                                             "outcome": outcome, "candidates": candidates, "checked": checked})
                except Exception:
                    log.warning("autopilot: tick receipt not saved")

    def cleanup(self, positions) -> None:
        """Снять метки autopilot с символов, где позиция уже закрыта."""
        open_syms = {p.symbol for p in positions}
        for ts, _, sym, _ in self.j.recent(("autopilot_order",), 100):
            if sym not in open_syms and self.j.get(POS_PREFIX + sym):
                self.j.set(POS_PREFIX + sym, None)

    # ---------- для /api/autopilot
    def status(self, owner=None) -> dict:
        cfg = self.config()
        if not self.is_paper():
            return {**cfg, "enabled": False, "positions": [], "orders_today": 0,
                    "paper_control": False}
        try:
            positions = self.e.ex.positions()
            auto = [p.symbol for p in self._auto_positions(positions)]
        except Exception:
            auto = []
        out = {**cfg, "positions": auto, "orders_today": self.j.count_today("autopilot_order"),
               "paper_control": True, "last_tick": self._read_tick_receipt()}
        setup = self._cycle_setup_config()
        out["fee_adjusted_rank"] = self._rank_net
        out["cycle_setup"] = "owner_only" if setup == "available" and self.e.s.allowed_user_ids != {owner} else setup
        if self._cycle_invalid:
            out["cycle_session"] = {"status": "invalid_config"}
        elif out["cycle_setup"] == "available":
            spec = self._managed_spec()
            out["cycle_control"] = True
            out["cycle_session"] = (self.e.ex.cycle_status(spec) if spec else {"status": "not_configured"})
        elif self._cycle_spec is not None:
            out["cycle_session"] = self.e.ex.cycle_status(self._cycle_spec)
        return out


def register_routes(app, auto: "Autopilot", notify) -> None:
    """Регистрирует /api/autopilot на уже собранном приложении Mini App.

    Бэкенд добавляет свои эндпоинты отсюда, не трогая webapp.py (зона фронтенда). Проверка
    подписи Telegram и доступа выполняется общим middleware webapp.build_app (путь /api/*).
    """
    from aiohttp import web

    async def handler(request):
        from .webapp import UID
        owner = request.get(UID)
        if request.method == "GET":
            return web.json_response(await _run(auto.status, owner))
        if not auto.is_paper():
            return web.json_response({"error": "Автотрейд доступен только на демосчёте"}, status=409)
        body = await request.json()
        if not isinstance(body, dict):
            return web.json_response({"error": "ожидается объект настроек"}, status=400)
        try:
            if "create_cycle" in body:
                if set(body) != {"create_cycle"}:
                    raise ValueError("one operation per request")
                await _run(auto.create_cycle, owner, body["create_cycle"])
            else:
                await _run(auto.set_config, body)
        except PermissionError:
            return web.json_response({"error": "Нет доступа к настройкам циклов"}, status=403)
        except CycleRefused as err:
            return web.json_response({"error": "Сессия не может быть изменена", "reason": str(err)}, status=409)
        except (ValueError, TypeError, OverflowError):
            return web.json_response({"error": "Некорректные настройки демо-автотрейда"}, status=400)
        # The response confirms only the saved setting; no real trade/message.
        return web.json_response(await _run(auto.status, owner))

    async def _run(fn, *a):
        import asyncio
        return await asyncio.to_thread(fn, *a)

    app.router.add_get("/api/autopilot", handler)
    app.router.add_post("/api/autopilot", handler)
