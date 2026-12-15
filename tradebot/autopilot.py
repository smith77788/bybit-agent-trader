"""Автотрейдинг (Autopilot) — бэкенд-режим «агенты в фоне ищут лучшие пары и торгуют сами».

Отличие от job_scan: job_scan смотрит только фиксированный список S.symbols. Autopilot (SCOUT)
сканирует весь ликвидный рынок Bybit, ранжирует пары по моменту/ликвидности, и по лучшим кандидатам
прогоняет тот же конвейер REGIME→STRATEGIST→COMMITTEE→RISK. Ордер открывается ТОЛЬКО через ENG.execute,
то есть через риск-менеджер: размер от стопа, стоп обязателен, все лимиты в силе. Обойти их нельзя.

Этот модуль — бэкенд-зона. Фронтенд его не трогает: он лишь дергает /api/autopilot (см. docs/API_CONTRACT.md).
"""
from __future__ import annotations

import logging
import time
from threading import Lock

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


class Autopilot:
    def __init__(self, eng, agent):
        self.e = eng
        self.a = agent
        self.j = eng.j
        self._admission = Lock()
        self._revision = 0

    def is_paper(self) -> bool:
        # This release of the automatic scanner is explicitly a demo pilot.
        return self.e.s.mode == "paper"

    # ---------- конфигурация (хранится в журнале)
    def config(self) -> dict:
        return {**DEFAULT, **(self.j.get(KEY) or {})}

    def set_config(self, patch: dict) -> dict:
        with self._admission:
            if not self.is_paper():
                raise ValueError("Автотрейд доступен только на демосчёте")
            if "enabled" in patch and type(patch["enabled"]) is not bool:
                raise ValueError("enabled должен быть логическим значением")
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
        if not cfg["enabled"]:
            return []
        if self.e.risk.halted or self.e.risk.paused_reason():
            return []
        positions = self.e.ex.positions()
        if len(self._auto_positions(positions)) >= cfg["max_positions"]:
            return []
        if self.j.count_today("autopilot_order") >= cfg["max_orders_per_day"]:
            return []
        held = {p.symbol for p in positions}
        msgs: list[str] = []
        for cand in self.rank(cfg["scan_top"], cfg["min_turnover_musd"], cfg["max_spread_bps"]):
            sym = cand["symbol"]
            if sym in held:
                continue
            admitted = False
            try:
                a = self.e.analyze(sym, with_committee=False)   # дешёвый проход без Claude
                if not a.plan:
                    continue
                # A stop accepted after the scan must prevent any later admission.
                # If already inside execute(), let that one simulated action finish.
                with self._admission:
                    if not self.is_paper() or self._revision != revision:
                        break
                    if self.j.count_today("autopilot_order") >= cfg["max_orders_per_day"]:
                        break
                    current = self.e.ex.positions()
                    if len(self._auto_positions(current)) >= cfg["max_positions"]:
                        break
                    if any(p.symbol == sym for p in current):
                        continue
                    admitted = True
                    plan, _ = self.e.execute(sym)
                    if plan:
                        self.j.set(POS_PREFIX + sym, int(time.time()))
                        self.j.log("autopilot_order", sym, plan=plan.__dict__)
                        msgs.append(f"🛰 Демо-автотрейд открыл {sym}: {'LONG' if plan.side == 'Buy' else 'SHORT'} "
                                    f"{plan.qty:g}, стоп {plan.stop:g}, риск {plan.risk_usdt:.2f} USDT")
                        break
            except Exception as exc:
                log.warning("autopilot %s: %s", sym, exc)
                # An exception after execution admission does not prove that
                # no paper action happened. Do not try a second pair this tick.
                if admitted:
                    break
        return msgs

    def cleanup(self, positions) -> None:
        """Снять метки autopilot с символов, где позиция уже закрыта."""
        open_syms = {p.symbol for p in positions}
        for ts, _, sym, _ in self.j.recent(("autopilot_order",), 100):
            if sym not in open_syms and self.j.get(POS_PREFIX + sym):
                self.j.set(POS_PREFIX + sym, None)

    # ---------- для /api/autopilot
    def status(self) -> dict:
        cfg = self.config()
        if not self.is_paper():
            return {**cfg, "enabled": False, "positions": [], "orders_today": 0,
                    "paper_control": False}
        try:
            positions = self.e.ex.positions()
            auto = [p.symbol for p in self._auto_positions(positions)]
        except Exception:
            auto = []
        return {**cfg, "positions": auto, "orders_today": self.j.count_today("autopilot_order"),
                "paper_control": True}


def register_routes(app, auto: "Autopilot", notify) -> None:
    """Регистрирует /api/autopilot на уже собранном приложении Mini App.

    Бэкенд добавляет свои эндпоинты отсюда, не трогая webapp.py (зона фронтенда). Проверка
    подписи Telegram и доступа выполняется общим middleware webapp.build_app (путь /api/*).
    """
    from aiohttp import web

    async def handler(request):
        if request.method == "GET":
            return web.json_response(await _run(auto.status))
        if not auto.is_paper():
            return web.json_response({"error": "Автотрейд доступен только на демосчёте"}, status=409)
        body = await request.json()
        if not isinstance(body, dict):
            return web.json_response({"error": "ожидается объект настроек"}, status=400)
        try:
            await _run(auto.set_config, body)
        except (ValueError, TypeError, OverflowError):
            return web.json_response({"error": "Некорректные настройки демо-автотрейда"}, status=400)
        # The response confirms only the saved setting; no real trade/message.
        return web.json_response(await _run(auto.status))

    async def _run(fn, *a):
        import asyncio
        return await asyncio.to_thread(fn, *a)

    app.router.add_get("/api/autopilot", handler)
    app.router.add_post("/api/autopilot", handler)
