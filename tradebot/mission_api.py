"""Бэкенд-эндпоинт запуска шаблонных миссий для Mini App — без Claude.

Фронтенд рисует кнопки-шаблоны («возьми X → сделай Y») и дёргает POST /api/mission/start.
Регистрируется из bot.py после build_app, не трогая webapp.py (зона фронтенда).
Проверку подписи Telegram для /api/* делает общий middleware webapp.build_app.
Остановка миссии уже есть на фронте: POST /api/mission/stop.
"""
from __future__ import annotations

# Шаблоны по умолчанию (бюджет USDT = максимальный убыток, цель USDT).
PRESETS = [{"budget": 5, "target": 50}, {"budget": 10, "target": 100},
           {"budget": 20, "target": 200}, {"budget": 50, "target": 500}]


def register_routes(app, agent, notify) -> None:
    from aiohttp import web

    def _presets():
        cap = agent.s.mission_max_budget
        return [p for p in PRESETS if p["budget"] <= cap]

    async def start(request):
        import asyncio
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"error": "ожидается объект"}, status=400)
        try:
            budget = float(body.get("budget"))
            target = float(body.get("target"))
        except (TypeError, ValueError):
            return web.json_response({"error": "нужны числа budget и target"}, status=400)
        days = float(body.get("days") or 7)
        res = await asyncio.to_thread(agent.start_template_mission, budget, target, days)
        if res.get("ok"):
            await notify(f"🎯 Миссия #{res['mission_id']}: взять {res['budget']:g}$ → цель {res['target']:g}$. "
                         f"Веду её к цели в рамках бюджета-риска (paper).")
            return web.json_response(res)
        return web.json_response(res, status=400)

    async def presets(request):
        return web.json_response({"presets": _presets(), "max_budget": agent.s.mission_max_budget})

    app.router.add_post("/api/mission/start", start)
    app.router.add_get("/api/mission/presets", presets)
