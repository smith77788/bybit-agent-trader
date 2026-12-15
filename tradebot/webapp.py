"""HTTP-сервер Telegram Mini App. Каждый запрос проверяется подписью Telegram (initData) и списком разрешённых id."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import asdict
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

from . import book_stream, terminal, research
from .desk import committee, funding
from .engine import INTERVAL_MIN
from .exchange import BYBIT_DENIED, EXCHANGE_BUSY, CandlesUnavailable, PaperExchange, denied, exchange_unreachable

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
    if not init_data or not bot_token:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    got = pairs.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not got.isascii() or not hmac.compare_digest(calc, got):
        return None
    try:
        if not -60 <= time.time() - int(pairs.get("auth_date", 0)) <= max_age:
            return None
        user = json.loads(pairs.get("user", "{}"))
        if isinstance(user, dict) and type(user.get("id")) is int:
            return user
        return None
    except ValueError:
        return None


def build_app(S, ENG, AGENT, notify, bot_name="", *, personal=False, book_connect=book_stream.upstream) -> web.Application:
    app = web.Application(client_max_size=256 * 1024)

    pilots = None
    if not personal and getattr(S, "demo_user_ids", set()):
        from .pilots import Pilots
        pilots = Pilots(S, ENG, bot_name)
        app.cleanup_ctx.append(pilots.lifecycle)

    actions = {
        "/api/demo/confirm": "Подтверждение демо-сделки",
        "/api/close": "Закрытие позиции",
        "/api/kill": "Аварийная остановка",
        "/api/resume": "Снятие паузы",
        "/api/mission/stop": "Остановка миссии",
        "/api/keys": "Подключение Bybit",
        "/api/chat": "Команда агенту",
        "/api/desk/review": "Второе мнение OpenAI",
    }

    @web.middleware
    async def audit(request, handler):
        # В журнал не попадают содержимое запроса, ключи, initData или текст чата.
        action = actions.get(request.path) if request.method == "POST" else None
        if action and UID in request:
            ref = secrets.token_hex(8)
            def record(status):
                ENG.j.log("operator", action=action, actor=request[UID], ref=ref, status=status, mode=S.mode)
            record("started")
            try:
                result = await handler(request)
            except terminal.InputError:
                record("rejected")
                raise
            except (Exception, asyncio.CancelledError):
                record("unknown")
                raise
            record("ok" if result.status < 400 else "rejected")
            return result
        return await handler(request)

    @web.middleware
    async def auth(request: web.Request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)
        user = verify_init_data(request.headers.get("X-Init-Data", ""), S.telegram_token)
        guest = bool(user and pilots and user["id"] in S.demo_user_ids)
        if not user or (not guest and user["id"] not in S.allowed_user_ids):
            return web.json_response({"error": "нет доступа"}, status=403)
        request[UID] = int(user["id"])
        try:
            response = await pilots.dispatch(request) if guest else await handler(request)
            response.headers["Cache-Control"] = "private, no-store"
            return response
        except terminal.InputError as e:
            return web.json_response({"error": str(e)}, status=400)
        except web.HTTPException:
            raise
        except json.JSONDecodeError:
            return web.json_response({"error": "Неверный формат запроса"}, status=400)
        except Exception as e:
            if denied(e):
                msg = str(e) if isinstance(e, CandlesUnavailable) else BYBIT_DENIED
                return web.json_response({"error": msg}, status=503)
            if exchange_unreachable(e):
                log.warning("api %s: биржа не ответила: %s", request.path, e)
                return web.json_response({"error": EXCHANGE_BUSY}, status=503)
            log.error("api %s: %s", request.path, type(e).__name__)
            return web.json_response({"error": "Запрос не выполнен. Проверьте соединение и состояние счёта."}, status=500)

    app.middlewares.extend([auth, audit])

    async def index(_):
        source = (STATIC / "index.html").read_text(encoding="utf-8")
        resp = web.Response(text=source.replace("__BOT_NAME__", bot_name or "").replace("__BUILD__", release()),
                            content_type="text/html")
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Tradebot-Version"] = release()
        return resp

    async def health(_):
        return web.json_response({"ok": True}, headers={"X-Tradebot-Version": release(), "Cache-Control": "no-store"})

    # Только публичные данные биржи. Состояние счёта, сделки и чаты сюда не попадают.
    cache = {}
    locks = {}
    STALE_OK = 60   # при сбое биржи отдаём последний ответ не старше минуты вместо ошибки

    async def cached(kind, key, ttl, fn, *args):
        # Замок на каждую пару (вид, ключ): график BTC не ждёт загрузки графика ETH.
        lock = locks.setdefault((kind, key), asyncio.Lock())
        async with lock:
            item = cache.get((kind, key))
            if item and item[0] > time.monotonic():
                return item[1]
            try:
                value = await asyncio.to_thread(fn, *args)
            except Exception as exc:
                if kind in {"market", "chart", "book"} and item and item[0] + STALE_OK - ttl > time.monotonic() and not denied(exc):
                    log.warning("%s %s: биржа не ответила (%s), отдаю прошлый ответ", kind, key, exc)
                    return item[1]
                raise
            if len(cache) >= 64:
                old = next(iter(cache))
                cache.pop(old)
                if (old_lock := locks.get(old)) is not None and not old_lock.locked():
                    locks.pop(old, None)
            cache[kind, key] = time.monotonic() + ttl, value
            return value

    async def market(request):
        data = await cached("market", "", 5, terminal.markets, ENG.ex)
        return web.json_response(data)

    async def book(request):
        symbol = terminal.symbol_of(request.query.get("symbol"))
        raw = await cached("book", symbol, 2, ENG.ex.orderbook, symbol, 25)
        return web.json_response(dict(bids=raw.get("b", [])[:12], asks=raw.get("a", [])[:12],
                                      ts=raw.get("ts"), server_ts=time.time_ns() // 1_000_000))

    hub = book_stream.Hub(book_connect)
    app.on_shutdown.append(hub.shutdown)

    async def book_socket(request):
        # Browser WebSocket has no custom headers. Require same origin and a
        # signed first frame; never put Telegram credentials in a URL.
        try:
            origin = urlsplit(request.headers.get("Origin", ""))
            if origin.netloc != request.host or origin.scheme not in {"https", "http"}:
                return web.Response(status=403)
        except ValueError:
            return web.Response(status=403)
        if len(hub.sockets) >= 24:
            return web.Response(status=503)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=8192)
        if not ws.can_prepare(request).ok:
            return web.Response(status=400)
        hub.sockets.add(ws)
        symbol = None
        try:
            await ws.prepare(request)
            msg = await ws.receive(timeout=3)
            if msg.type != WSMsgType.TEXT:
                return ws
            hello = json.loads(msg.data)
            if not isinstance(hello, dict) or not isinstance(hello.get("init"), str):
                return ws
            user = verify_init_data(hello["init"], S.telegram_token)
            if not user or user["id"] not in (S.allowed_user_ids | getattr(S, "demo_user_ids", set())):
                await ws.close(code=1008)
                return ws
            wanted = terminal.symbol_of(hello.get("symbol"))
            book = hub.acquire(wanted)
            if not book:
                await ws.close(code=1013)
                return ws
            symbol = wanted
            loop = asyncio.get_running_loop()
            # Periodically re-authenticate long sessions; the browser opens a
            # fresh socket only while the selected market is visible.
            deadline = loop.time() + 300
            last = object()
            while loop.time() < deadline:
                data = book.payload()
                version = (book.u, book.seq, book.ts) if data else None
                if version != last:
                    await asyncio.wait_for(ws.send_json(data or {"type": "unavailable", "symbol": symbol}), 3)
                    last = version
                try:
                    # Receive control frames/peer close; never accept any commands
                    # after the single authenticated selection.
                    msg = await ws.receive(timeout=0.25)
                except TimeoutError:
                    continue
                if msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR}:
                    break
                await ws.close(code=1008)
                break
        except (ValueError, TypeError, TimeoutError, terminal.InputError, ConnectionError):
            pass
        finally:
            if symbol:
                await hub.release(symbol)
            hub.sockets.discard(ws)
            if ws.prepared and not ws.closed:
                await ws.close()
        return ws

    reviews = {}
    next_review = {}
    reviewer = asyncio.Lock()

    async def funding_history(request):
        symbol = terminal.symbol_of(request.query.get("symbol"))
        if S.mode == "testnet":
            return web.json_response({"error": "История фандинга недоступна в testnet"}, status=409)
        try:
            data = await cached("funding", symbol, 120, funding.history, symbol)
        except funding.Unavailable:
            return web.json_response({"error": "Нет ответа Bybit по истории фандинга"}, status=503)
        return web.json_response(data)

    async def desk(request):
        symbol = terminal.symbol_of(request.query.get("symbol"))
        interval = S.interval
        try:
            data = await cached("desk", (symbol, interval), 8, committee.snapshot, ENG.ex, symbol, interval,
                                INTERVAL_MIN[interval], S.fee_bps)
        except ValueError as exc:
            raise terminal.InputError(str(exc)) from exc
        result = dict(**data, review_enabled=not personal and committee.configured())
        if result["review_enabled"]:
            ref = secrets.token_urlsafe(20)
            reviews[request[UID]] = (ref, data)
            result["ref"] = ref
        return web.json_response(result)

    async def review(request):
        uid = request[UID]
        body = await request.json()
        saved = reviews.get(uid)
        if (not committee.configured() or not saved or saved[0] != body.get("ref")
                or not 0 <= time.time() - saved[1]["time"] < 90):
            raise terminal.InputError("Запрос недоступен. Обновите разбор")
        if reviewer.locked() or time.monotonic() < next_review.get(uid, 0):
            return web.json_response({"error": "Повторите через минуту"}, status=429)
        async with reviewer:
            _, snapshot = reviews.pop(uid)
            next_review[uid] = time.monotonic() + 60
            try:
                result = await committee.review(snapshot)
            except ValueError as exc:
                ENG.record_agent("openai", "нет ответа")
                raise terminal.InputError(str(exc)) from exc
            ENG.record_agent("openai", "получен ответ")
            return web.json_response(result)

    async def lab(request):
        if request.method == "GET":
            raw = request.query.get("symbol") or request.headers.get("X-Lab-Symbol")
            pair = terminal.symbol_of(raw) if raw else None
            reports = []
            for ts, _, symbol, data in ENG.j.recent(("research",), 50 if pair else 1):
                if pair and pair != symbol:
                    continue
                r = json.loads(data)
                if pair and r["interval"] != S.interval:
                    continue
                reports.append(dict(symbol=symbol, ts=ts, report=r))
                if len(reports) == 5:
                    break
            if not reports:
                return web.json_response({})
            return web.json_response(dict(**reports[0], previous=reports[1:]))
        symbol = terminal.symbol_of((await request.json()).get("symbol"))
        if ENG.history_lock.locked():
            return web.json_response({"error": "Уже идёт расчёт на истории"}, status=409)
        async with ENG.history_lock:
            try:
                report = await asyncio.to_thread(research.experiment, ENG, symbol)
            except ValueError as e:
                raise terminal.InputError(str(e)) from e
        return web.json_response(dict(symbol=symbol, ts=time.time(), report=report))

    quotes = {}
    demo_lock = asyncio.Lock()

    async def demo(request):
        uid = request[UID]
        body = await request.json()
        if not isinstance(body, dict):
            raise terminal.InputError("Ожидаются параметры заявки")
        async with demo_lock:
            terminal.require_demo(ENG)
            if request.path.endswith("/preview"):
                quotes.pop(uid, None)
                quote = await asyncio.to_thread(terminal.preview, ENG, AGENT, body)
                token = secrets.token_urlsafe(24)
                quotes[uid] = (token, quote)
                payload = asdict(quote)
                del payload["expires"]
                return web.json_response(dict(**payload, token=token))
            saved = quotes.get(uid)
            if not saved or saved[0] != body.get("token"):
                raise terminal.InputError("Заявка недействительна. Обновите расчёт")
            del quotes[uid]
            result = await asyncio.to_thread(terminal.fill_demo, ENG, AGENT, saved[1])
            return web.json_response(result)

    async def favorites(request):
        key = f"favorites:{request[UID]}"
        if request.method == "POST":
            items = (await request.json()).get("symbols")
            if not isinstance(items, list) or len(items) > 100:
                raise terminal.InputError("Можно сохранить до 100 пар")
            ENG.j.set(key, list(dict.fromkeys(terminal.symbol_of(s) for s in items)))
        return web.json_response(dict(symbols=ENG.j.get(key, [])))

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
        acc["agent_enabled"] = S.anthropic_enabled
        acc["personal_demo"] = personal
        acc["agent_events"] = ENG.agent_events.copy()
        acc["symbols"] = S.symbols
        acc["interval"] = S.interval
        acc["limits"] = asdict(S.risk)
        acc["fee_bps"] = S.fee_bps
        acc["orders_today"] = ENG.j.count_today("order")
        acc["halted"] = ENG.risk.halted
        acc["paused"] = ENG.risk.paused_reason()
        acc["performance"] = ENG.risk.stats() if ENG.j.get("last_equity") is not None else None
        acc["equity_history"] = ENG.j.get("equity_hist", [])[-168:]
        acc["activity"] = []
        seen = set()
        for ts, _, _, data in ENG.j.recent(("operator",), 60):
            event = json.loads(data)
            if event["ref"] in seen:
                continue
            seen.add(event["ref"])
            acc["activity"].append(dict(ts=ts, mine=event["actor"] == request[UID],
                                        action=event["action"], status=event["status"], mode=event["mode"]))
        acc["closed"] = []
        for ts, _, sym, data in ENG.j.recent(("closed",), 50):
            row = json.loads(data)
            acc["closed"].append({"symbol": sym, "ts": float(row.get("updatedTime") or ts * 1000) / 1000,
                                  "pnl": float(row["closedPnl"]), "entry": row.get("avgEntryPrice"),
                                  "exit": row.get("avgExitPrice"), "qty": row.get("qty")})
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
        body = await request.json()
        if not isinstance(body, dict):
            raise terminal.InputError("Ожидаются параметры позиции")
        sym = terminal.symbol_of(body.get("symbol"))
        opened = body.get("opened")
        if "opened" in body and (type(opened) is not int or opened < 0):
            raise terminal.InputError("Обновите данные позиции")
        if isinstance(ENG.ex, PaperExchange) and S.mode == "paper":
            receipt = await asyncio.to_thread(ENG.ex.close_position_receipt, sym, opened=opened)
            if receipt is not None:
                try:
                    ENG.j.log("manual_close", sym, ok=True)
                except Exception:
                    log.exception("Paper close persisted; manual audit event was not saved")
                return web.json_response({"ok": True, "status": "filled", "receipt": receipt})
            return web.json_response({"ok": False, "error": "Позиция изменилась или уже закрыта. Обновите список."},
                                     status=409)
        if "opened" in body:
            raise terminal.InputError("Режим торговли изменился. Обновите список позиций.")
        ok = await asyncio.to_thread(ENG.ex.close_position, sym)
        ENG.j.log("manual_close", sym, ok=ok)
        # Venue order acceptance does not prove execution or realized P&L.
        return web.json_response({"ok": True, "status": "submitted"} if ok else
                                 {"ok": False, "error": "Позиция не найдена"}, status=200 if ok else 409)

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
        sym = terminal.symbol_of(request.query.get("symbol", next(iter(S.symbols), "BTCUSDT")))
        iv = request.query.get("interval", "15")
        if iv not in {"1", "5", "15", "60", "240", "D"}:
            return web.json_response({"error": "неверные параметры"}, status=400)
        chart_result = await cached("chart", (sym, iv), 5, terminal.chart_data, ENG.ex, sym, iv)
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
        try:
            pos = [p for p in await asyncio.to_thread(ENG.ex.positions) if p.symbol == sym]
        except Exception as e:
            if not denied(e):
                raise
            pos = []
        return web.json_response({
            "symbol": sym, "interval": iv,
            **chart_result,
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

    app.router.add_static("/static/", STATIC, show_index=False)
    app.router.add_get("/api/desk", desk)
    app.router.add_get("/api/funding", funding_history)
    if not personal:
        app.router.add_post("/api/desk/review", review)
    app.router.add_get("/api/markets", market)
    app.router.add_get("/api/book", book)
    app.router.add_get("/market-stream", book_socket)
    app.router.add_get("/api/lab", lab)
    app.router.add_post("/api/lab", lab)
    app.router.add_get("/api/favorites", favorites)
    app.router.add_post("/api/favorites", favorites)
    app.router.add_post("/api/demo/preview", demo)
    app.router.add_post("/api/demo/confirm", demo)
    app.router.add_get("/api/chart", chart)
    app.router.add_get("/api/symbols", symbols)
    if not personal:
        app.router.add_post("/api/keys", keys)
    app.router.add_get("/api/settings", settings_info)
    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/api/state", state)
    if not personal:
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
