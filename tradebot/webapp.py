"""HTTP-сервер Telegram Mini App. Каждый запрос проверяется подписью Telegram (initData) и списком разрешённых id."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
MAX_AGE = 24 * 3600


def verify_init_data(init_data: str, bot_token: str, max_age: int = MAX_AGE) -> dict | None:
    """Проверка по документации Telegram: HMAC-SHA256 с ключом HMAC("WebAppData", token)."""
    if not init_data:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    got = pairs.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, got):
        return None
    if time.time() - int(pairs.get("auth_date", 0)) > max_age:
        return None
    try:
        return json.loads(pairs.get("user", "{}"))
    except ValueError:
        return None


def build_app(S, ENG, AGENT, notify) -> web.Application:
    app = web.Application(client_max_size=256 * 1024)

    @web.middleware
    async def auth(request: web.Request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)
        user = verify_init_data(request.headers.get("X-Init-Data", ""), S.telegram_token)
        if not user or int(user.get("id", 0)) not in S.allowed_user_ids:
            return web.json_response({"error": "нет доступа"}, status=403)
        request["uid"] = int(user["id"])
        try:
            return await handler(request)
        except Exception as e:
            log.exception("api error")
            return web.json_response({"error": f"{type(e).__name__}: {e}"[:500]}, status=500)

    app.middlewares.append(auth)

    async def index(_):
        resp = web.FileResponse(STATIC / "index.html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def health(_):
        return web.json_response({"ok": True})

    async def state(request):
        acc = await asyncio.to_thread(AGENT._account)
        mis = AGENT.m.last()
        day = time.strftime("%Y-%m-%d")
        acc["llm_cost_today"] = round(ENG.j.get(f"llm_cost:{day}", 0.0), 4)
        acc["autotrade"] = ENG.j.get("autotrade", S.autotrade)
        acc["model"] = S.claude_model
        if mis:
            pos = await asyncio.to_thread(ENG.ex.positions)
            acc["mission_full"] = {"id": mis.id, "status": mis.status, "goal": mis.goal, "budget": mis.budget,
                                   "target": mis.target, "realized": mis.realized, "plan": mis.plan,
                                   "equity": AGENT.m.equity(mis, pos) if mis.status == "active" else mis.budget + mis.realized,
                                   "deadline": mis.deadline, "llm_cost": mis.llm_cost, "log": mis.log[-60:]}
        acc["chat"] = ENG.j.get(f"chat:{request['uid']}", [])[-40:]
        return web.json_response(acc)

    async def chat(request):
        body = await request.json()
        text = str(body.get("text", "")).strip()[:4000]
        if not text:
            return web.json_response({"error": "пустое сообщение"}, status=400)
        key = f"chat:{request['uid']}"
        hist = ENG.j.get(key, [])
        reply, actions = await asyncio.to_thread(AGENT.chat, text, hist)
        hist += [{"role": "user", "text": text, "ts": time.time()},
                 {"role": "agent", "text": reply, "actions": actions, "ts": time.time()}]
        ENG.j.set(key, hist[-100:])
        if actions:
            await notify("🤖 Агент выполнил действия:\n" + "\n".join(actions)[:3500])
        return web.json_response({"reply": reply, "actions": actions})

    async def close(request):
        sym = (await request.json())["symbol"].upper()
        ok = await asyncio.to_thread(ENG.ex.close_position, sym)
        ENG.j.log("manual_close", sym, ok=ok)
        return web.json_response({"ok": ok})

    async def stop_mission(request):
        closed = await asyncio.to_thread(AGENT.finish_mission, "stopped", "остановлено пользователем")
        return web.json_response({"ok": True, "closed": closed})

    async def kill(request):
        closed = await asyncio.to_thread(ENG.kill)
        await asyncio.to_thread(AGENT.finish_mission, "stopped", "аварийная остановка")
        await notify(f"🛑 Аварийная остановка из Mini App. Закрыто: {', '.join(closed) or 'нет позиций'}")
        return web.json_response({"ok": True, "closed": closed})

    async def resume(request):
        ENG.risk.resume()
        return web.json_response({"ok": True})

    async def clear_chat(request):
        ENG.j.set(f"chat:{request['uid']}", [])
        return web.json_response({"ok": True})

    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/chat", chat)
    app.router.add_post("/api/close", close)
    app.router.add_post("/api/mission/stop", stop_mission)
    app.router.add_post("/api/kill", kill)
    app.router.add_post("/api/resume", resume)
    app.router.add_post("/api/chat/clear", clear_chat)
    return app


async def start_server(app: web.Application, port: int) -> web.AppRunner:
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Mini App сервер слушает порт %s", port)
    return runner
