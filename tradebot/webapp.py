"""HTTP-сервер Telegram Mini App. Каждый запрос проверяется подписью Telegram (initData) и списком разрешённых id."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from .exchange import BYBIT_DENIED, CandlesUnavailable, denied

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
MAX_AGE = 24 * 3600
UID = web.RequestKey("uid", int)


def release() -> str:
    return os.getenv("RAILWAY_GIT_COMMIT_SHA", "")[:10] or "local"


async def public_status(url: str) -> str:
    """Проверяем ровно тот адрес, который получает Telegram. Без данных пользователя."""
    if not url:
        return "нет публичного домена"
    try:
        async with ClientSession(timeout=ClientTimeout(total=6)) as session:
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    return f"HTTP {response.status} — проверьте домен и порт в Networking"
                version = response.headers.get("X-Tradebot-Version")
                if version != release():
                    return "HTTP 200, но адрес не подтвердил текущую версию терминала"
                return "OK · HTTP 200"
    except (ClientError, TimeoutError, ValueError):
        return "нет ответа от публичного адреса"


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
        request[UID] = int(user["id"])
        try:
            return await handler(request)
        except Exception as e:
            if denied(e):
                msg = str(e) if isinstance(e, CandlesUnavailable) else BYBIT_DENIED
                return web.json_response({"error": msg}, status=503)
            log.exception("api error")
            return web.json_response({"error": f"{type(e).__name__}: {e}"[:500]}, status=500)

    app.middlewares.append(auth)

    async def index(_):
        resp = web.FileResponse(STATIC / "index.html")
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Tradebot-Version"] = release()
        return resp

    async def health(_):
        return web.json_response({"ok": True}, headers={"X-Tradebot-Version": release(), "Cache-Control": "no-store"})

    async def state(request):
        mis = AGENT.m.last()
        try:
            acc = await asyncio.to_thread(AGENT._account)
            if mis and mis.status == "active":
                pos = await asyncio.to_thread(ENG.ex.positions)
        except Exception as exc:
            if not denied(exc):
                raise
            # Сохраняем доступ к истории чата и настройкам. Не подменяем неизвестный баланс нулём.
            acc = {"mode": S.mode, "account_error": BYBIT_DENIED}
            mis = None
        day = time.strftime("%Y-%m-%d")
        acc["llm_cost_today"] = round(ENG.j.get(f"llm_cost:{day}", 0.0), 4)
        acc["autotrade"] = ENG.j.get("autotrade", S.autotrade)
        acc["model"] = S.claude_model
        if mis:
            acc["mission_full"] = {"id": mis.id, "status": mis.status, "goal": mis.goal, "budget": mis.budget,
                                   "target": mis.target, "realized": mis.realized, "plan": mis.plan,
                                   "equity": AGENT.m.equity(mis, pos) if mis.status == "active" else mis.budget + mis.realized,
                                   "deadline": mis.deadline, "llm_cost": mis.llm_cost, "log": mis.log[-60:]}
        acc["chat"] = ENG.j.get(f"chat:{request[UID]}", [])[-40:]
        return web.json_response(acc)

    async def chat(request):
        body = await request.json()
        text = str(body.get("text", "")).strip()[:4000]
        if not text:
            return web.json_response({"error": "пустое сообщение"}, status=400)
        if AGENT.lock.locked():   # защита от двойной отправки: агент уже работает над задачей
            return web.json_response({"error": "агенты ещё работают над прошлой задачей"}, status=409)
        key = f"chat:{request[UID]}"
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
        ENG.j.set(f"chat:{request[UID]}", [])
        return web.json_response({"ok": True})

    async def chart(request):
        sym = request.query.get("symbol", S.symbols[0]).upper()
        iv = request.query.get("interval", "15")
        if iv not in {"1", "5", "15", "60", "240", "D"} or not sym.isalnum():
            return web.json_response({"error": "неверные параметры"}, status=400)
        c = await asyncio.to_thread(ENG.ex.candles, sym, iv, 300)
        markers = []
        for ts, kind, s_, data in ENG.j.recent(("order", "closed"), 300):
            if s_ != sym:
                continue
            d = json.loads(data)
            if kind == "order":
                side = d.get("side") or (d.get("plan") or {}).get("side")
                markers.append({"time": int(ts), "kind": "entry", "side": side,
                                "text": f"{'LONG' if side == 'Buy' else 'SHORT'}"})
            else:
                pnl = float(d.get("closedPnl") or 0)
                markers.append({"time": int(int(d.get("updatedTime") or ts * 1000) / 1000), "kind": "exit",
                                "pnl": pnl, "text": f"{pnl:+.2f}"})
        pos = [p for p in await asyncio.to_thread(ENG.ex.positions) if p.symbol == sym]
        return web.json_response({
            "symbol": sym, "interval": iv,
            "candles": [{"time": x.ts // 1000, "open": x.open, "high": x.high, "low": x.low, "close": x.close} for x in c],
            "markers": sorted(markers, key=lambda m: m["time"]),
            "position": ({"side": pos[0].side, "entry": pos[0].entry, "stop": pos[0].stop, "tp": pos[0].take_profit}
                         if pos else None)})

    async def symbols(request):
        try:
            pos = await asyncio.to_thread(ENG.ex.positions)
        except Exception as exc:
            if not denied(exc):
                raise
            pos = []
        return web.json_response({"symbols": list(dict.fromkeys([p.symbol for p in pos] + S.symbols))})

    async def keys(request):
        body = await request.json()
        k, sec = str(body.get("key", "")).strip(), str(body.get("secret", "")).strip()
        if not (k and sec) or len(k) > 128 or len(sec) > 256:
            return web.json_response({"error": "укажите ключ и секрет"}, status=400)
        errs = await asyncio.to_thread(ENG.set_keys, k, sec)
        if errs:
            return web.json_response({"error": "; ".join(errs)}, status=400)
        await notify("🔑 Ключи Bybit обновлены через Mini App.")
        return web.json_response({"ok": True})

    async def settings_info(request):
        return web.json_response({"mode": S.mode, "vault": ENG.vault.enabled,
                                  "keys_set": bool(S.bybit_key and S.bybit_secret),
                                  "key_hint": (S.bybit_key[:4] + "…" + S.bybit_key[-3:]) if S.bybit_key else ""})

    app.router.add_get("/api/chart", chart)
    app.router.add_get("/api/symbols", symbols)
    app.router.add_post("/api/keys", keys)
    app.router.add_get("/api/settings", settings_info)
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
