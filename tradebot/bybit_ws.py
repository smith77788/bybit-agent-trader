"""Bybit V5 WebSocket: живые данные вместо постоянного HTTP-опроса.

PublicStream  — публичный поток linear: тикеры (`tickers.SYM`) и свечи (`kline.INT.SYM`). Ключи не нужны.
PrivateStream — приватный поток: позиции, ордера, исполнения, кошелёк. Только при реальных ключах (testnet/live);
                в paper-режиме не запускается.

Оба потока работают в своём фоновом потоке со своим asyncio-циклом, поэтому синхронный код биржи
(`exchange.py`, вызовы из `asyncio.to_thread`) читает кэш под замком без ожидания сети.
Правила свежести: данные отдаются, только пока соединение живо (кадр от биржи не старше STALE_S) и по символу
пришёл снапшот в этом соединении. При разрыве кэш очищается, и вызывающий код возвращается к HTTP.
Карта тем и форматов — Bybit V5 docs (websocket/public/ticker, kline; websocket/private/position, order,
execution, wallet), сверено с Go SDK hirokisan/bybit (v5_ws_public_*.go, v5_ws_private_*.go).
"""
from __future__ import annotations

import asyncio
import collections
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from typing import Callable

from aiohttp import ClientSession, ClientTimeout, WSMsgType

log = logging.getLogger(__name__)

PUBLIC_URL = {False: "wss://stream.bybit.com/v5/public/linear",
              True: "wss://stream-testnet.bybit.com/v5/public/linear"}
PRIVATE_URL = {False: "wss://stream.bybit.com/v5/private",
               True: "wss://stream-testnet.bybit.com/v5/private"}
PING_S = 20          # Bybit рекомендует ping каждые 20 с
STALE_S = 45         # дольше без единого кадра (включая pong) — соединение считаем мёртвым
SYMBOL = re.compile(r"[A-Z0-9]{1,24}USDT")
INTERVALS = {"1", "3", "5", "15", "30", "60", "120", "240", "360", "720", "D", "W", "M"}
FINAL_ORDER = {"Filled", "Cancelled", "Rejected", "Deactivated", "PartiallyFilledCanceled"}


def _now() -> float:
    return time.monotonic()


class _Runner:
    """Фоновый поток с asyncio-циклом и переподключением с экспоненциальной паузой."""

    name = "bybit-ws"

    def __init__(self, url: str):
        self.url = url
        self.lock = threading.RLock()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.ws = None
        self.connected = False
        self.last_frame = 0.0
        self.connects = 0
        self.last_error = ""
        self._stop = False

    # ---------- жизненный цикл
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self._stop = False
        ready = threading.Event()

        def run():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            ready.set()
            try:
                self.loop.run_until_complete(self._forever())
            finally:
                self.loop.close()

        self.thread = threading.Thread(target=run, name=self.name, daemon=True)
        self.thread.start()
        ready.wait(5)

    def stop(self, timeout: float = 5) -> None:
        self._stop = True
        loop, ws = self.loop, self.ws
        if loop and loop.is_running():
            if ws is not None:
                asyncio.run_coroutine_threadsafe(ws.close(), loop)
            loop.call_soon_threadsafe(lambda: None)
        if self.thread:
            self.thread.join(timeout)

    def healthy(self) -> bool:
        return self.connected and _now() - self.last_frame < STALE_S

    def _call(self, coro_fn) -> None:
        """Запланировать корутину в цикле потока (из любого потока)."""
        loop = self.loop
        if loop and loop.is_running() and self.ws is not None:
            asyncio.run_coroutine_threadsafe(coro_fn(), loop)

    async def _forever(self):
        delay = 1.0
        while not self._stop:
            got_data = False
            try:
                async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=10)) as session:
                    async with session.ws_connect(self.url, heartbeat=None, autoping=True,
                                                  max_msg_size=4 * 1024 * 1024) as ws:
                        self.ws = ws
                        self.connects += 1
                        self.last_frame = _now()
                        await self._opened(ws)
                        got_data = await self._read(ws)
            except Exception as e:  # сеть, протокол, отказ подписки — всё ведёт к переподключению
                self.last_error = f"{type(e).__name__}: {e}"[:200]
            finally:
                self.ws = None
                self.connected = False
                self._closed()
            if self._stop:
                break
            if got_data:
                delay = 1.0
            await asyncio.sleep(delay)
            delay = min(30.0, delay * 2)

    async def _read(self, ws) -> bool:
        got = False
        ping_due = _now() + PING_S
        while not self._stop:
            now = _now()
            if now >= ping_due:
                await ws.send_json({"op": "ping"})
                ping_due = now + PING_S
            if now - self.last_frame > STALE_S:
                raise TimeoutError("нет данных от Bybit")
            try:
                msg = await ws.receive(timeout=max(0.05, min(1.0, ping_due - now)))
            except (TimeoutError, asyncio.TimeoutError):
                await self._tick()
                continue
            if msg.type != WSMsgType.TEXT:
                return got
            self.last_frame = _now()
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if isinstance(data, dict):
                got = True
                await self._message(data)
            await self._tick()
        return got

    # ---------- переопределяется наследниками
    async def _opened(self, ws):
        self.connected = True

    async def _message(self, data: dict):
        pass

    async def _tick(self):
        pass

    def _closed(self):
        pass


class PublicStream(_Runner):
    """Тикеры и свечи USDT-перпетуалов. Подписки создаются по требованию (`watch`) и снимаются при простое."""

    name = "bybit-ws-public"

    def __init__(self, testnet: bool = False, url: str | None = None, max_topics: int = 120, idle_s: float = 900):
        super().__init__(url or PUBLIC_URL[bool(testnet)])
        self.max_topics = max_topics
        self.idle_s = idle_s
        self.wanted: dict[str, float] = {}      # тема → время последнего обращения
        self.subscribed: set[str] = set()       # темы, подтверждённые в текущем соединении
        self.pending: set[str] = set()
        self.rejected: set[str] = set()         # Bybit отказал (нет такого символа) — больше не просим
        self.tickers: dict[str, dict] = {}
        self.klines: dict[tuple[str, str], dict] = {}
        self.updated: dict[str, float] = {}     # тема → время последнего обновления
        self.version = 0                        # растёт при каждом обновлении кэша
        self._next_prune = 0.0

    # ---------- API для синхронного кода
    def watch(self, symbol: str, kline: str | None = None) -> None:
        topics = []
        if SYMBOL.fullmatch(symbol or ""):
            topics.append(f"tickers.{symbol}")
            if kline in INTERVALS:
                topics.append(f"kline.{kline}.{symbol}")
        added = False
        with self.lock:
            now = _now()
            for t in topics:
                if t in self.rejected:
                    continue
                if t not in self.wanted:
                    added = True
                    if len(self.wanted) >= self.max_topics:
                        oldest = min(self.wanted, key=self.wanted.get)
                        self.wanted.pop(oldest)
                self.wanted[t] = now
        if added:
            self._call(self._sync)

    def ticker(self, symbol: str) -> dict | None:
        topic = f"tickers.{symbol}"
        with self.lock:
            if topic in self.wanted:
                self.wanted[topic] = _now()
            if not self.healthy():
                return None
            t = self.tickers.get(symbol)
            return dict(t) if t else None

    def price(self, symbol: str) -> float | None:
        t = self.ticker(symbol)
        try:
            px = float(t["lastPrice"]) if t else 0.0
        except (KeyError, TypeError, ValueError):
            return None
        return px if px > 0 else None

    def kline(self, symbol: str, interval: str) -> dict | None:
        topic = f"kline.{interval}.{symbol}"
        with self.lock:
            if topic in self.wanted:
                self.wanted[topic] = _now()
            if not self.healthy():
                return None
            k = self.klines.get((interval, symbol))
            return dict(k) if k else None

    def status(self) -> dict:
        with self.lock:
            return {"connected": self.healthy(), "url": self.url, "topics": len(self.subscribed),
                    "wanted": len(self.wanted), "tickers": len(self.tickers), "klines": len(self.klines),
                    "connects": self.connects, "last_error": self.last_error,
                    "last_frame_age_s": round(_now() - self.last_frame, 1) if self.last_frame else None}

    # ---------- приём данных (поток WebSocket)
    def apply(self, msg: dict) -> str | None:
        """Применить сообщение к кэшу. Возвращает тему, если кэш изменился."""
        topic = msg.get("topic")
        if not isinstance(topic, str):
            return None
        data = msg.get("data")
        with self.lock:
            if topic.startswith("tickers."):
                symbol = topic[8:]
                if not isinstance(data, dict) or data.get("symbol", symbol) != symbol:
                    return None
                if msg.get("type") == "snapshot" or symbol not in self.tickers:
                    if msg.get("type") != "snapshot":
                        return None          # дельта без снапшота: ждём снапшот, не собираем неполные данные
                    self.tickers[symbol] = {}
                cur = self.tickers[symbol]
                for k, v in data.items():
                    if v != "" and v is not None:
                        cur[k] = v
                cur["ts"] = msg.get("ts")
            elif topic.startswith("kline."):
                parts = topic.split(".")
                if len(parts) != 3 or not isinstance(data, list) or not data:
                    return None
                bar = data[-1]
                if not isinstance(bar, dict):
                    return None
                self.klines[parts[1], parts[2]] = dict(bar)
            else:
                return None
            self.updated[topic] = _now()
            self.version += 1
        return topic

    async def _opened(self, ws):
        with self.lock:
            self.subscribed.clear()
            self.pending.clear()
        self.connected = True
        await self._sync()

    async def _sync(self):
        ws = self.ws
        if ws is None or ws.closed:
            return
        with self.lock:
            add = [t for t in self.wanted if t not in self.subscribed and t not in self.pending]
            drop = [t for t in self.subscribed if t not in self.wanted]
            self.pending.update(add)
            for t in drop:
                self.subscribed.discard(t)
                self._forget(t)
        # По одной теме в запросе: несуществующий символ не роняет подписку остальных.
        for t in add:
            await ws.send_json({"op": "subscribe", "req_id": t, "args": [t]})
        if drop:
            for i in range(0, len(drop), 10):
                await ws.send_json({"op": "unsubscribe", "args": drop[i:i + 10]})

    def _forget(self, topic: str):
        self.updated.pop(topic, None)
        if topic.startswith("tickers."):
            self.tickers.pop(topic[8:], None)
        elif topic.startswith("kline."):
            _, interval, symbol = topic.split(".")
            self.klines.pop((interval, symbol), None)

    async def _message(self, data: dict):
        if data.get("op") == "subscribe":
            topic = data.get("req_id")
            with self.lock:
                if isinstance(topic, str) and topic in self.pending:
                    self.pending.discard(topic)
                    if data.get("success") is False:
                        self.rejected.add(topic)
                        self.wanted.pop(topic, None)
                        log.info("Bybit WS отказал в подписке %s: %s", topic, data.get("ret_msg"))
                    else:
                        self.subscribed.add(topic)
            return
        if "topic" in data:
            self.apply(data)

    async def _tick(self):
        now = _now()
        if now < self._next_prune:
            return
        self._next_prune = now + 30
        with self.lock:
            for t, seen in list(self.wanted.items()):
                if now - seen > self.idle_s:
                    self.wanted.pop(t)
        await self._sync()

    def _closed(self):
        with self.lock:
            self.subscribed.clear()
            self.pending.clear()
            self.tickers.clear()
            self.klines.clear()
            self.updated.clear()
            self.version += 1


def _num(v, default=0.0) -> float:
    try:
        return float(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


class PrivateStream(_Runner):
    """Позиции, ордера, исполнения и кошелёк UNIFIED по приватному WebSocket.

    После авторизации и подписки состояние один раз засевается из REST (`seed`), затем поддерживается
    сообщениями биржи. Сообщения, пришедшие до конца засева, буферизуются и применяются после него.
    Пока поток не засеян или неисправен, `healthy()` = False и биржа читает REST как раньше.
    """

    name = "bybit-ws-private"
    TOPICS = ["position.linear", "order.linear", "execution.linear", "wallet"]

    def __init__(self, key: str, secret: str, testnet: bool = False, seed: Callable[[], dict] | None = None,
                 url: str | None = None, on_execution: Callable[[dict], None] | None = None):
        super().__init__(url or PRIVATE_URL[bool(testnet)])
        self.key, self.secret = key, secret
        self.seed = seed
        self.on_execution = on_execution
        self.authed = False
        self.seeded = False
        self.positions: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.wallet: dict | None = None
        self.executions: collections.deque = collections.deque(maxlen=200)
        self._buffer: list[dict] = []
        self._seed_task = None

    def signature(self, expires: int) -> str:
        return hmac.new(self.secret.encode(), f"GET/realtime{expires}".encode(), hashlib.sha256).hexdigest()

    def healthy(self) -> bool:
        return super().healthy() and self.authed and self.seeded

    def status(self) -> dict:
        with self.lock:
            return {"connected": super().healthy(), "authed": self.authed, "seeded": self.seeded,
                    "positions": len(self.positions), "open_orders": len(self.orders),
                    "executions": len(self.executions), "connects": self.connects, "last_error": self.last_error}

    # ---------- чтение для синхронного кода
    def snapshot_positions(self) -> list[dict] | None:
        with self.lock:
            return [dict(p) for p in self.positions.values()] if self.healthy() else None

    def snapshot_wallet(self) -> dict | None:
        with self.lock:
            return dict(self.wallet) if self.healthy() and self.wallet else None

    def snapshot_orders(self) -> list[dict] | None:
        with self.lock:
            return [dict(o) for o in self.orders.values()] if self.healthy() else None

    def recent_executions(self, limit: int = 50) -> list[dict]:
        with self.lock:
            return list(self.executions)[-limit:][::-1]

    # ---------- соединение
    async def _opened(self, ws):
        self.authed = self.seeded = False
        self._buffer = []
        expires = int(time.time() * 1000) + 10_000
        await ws.send_json({"op": "auth", "args": [self.key, expires, self.signature(expires)]})
        deadline = _now() + 10
        while True:
            msg = await ws.receive(timeout=max(0.1, deadline - _now()))
            if msg.type != WSMsgType.TEXT:
                raise ConnectionError("соединение закрыто при авторизации")
            self.last_frame = _now()
            data = json.loads(msg.data)
            if isinstance(data, dict) and data.get("op") == "auth":
                if not data.get("success"):
                    raise PermissionError(f"авторизация WS отклонена: {data.get('ret_msg')}")
                break
        self.authed = True
        self.connected = True
        await ws.send_json({"op": "subscribe", "args": self.TOPICS})
        loop = asyncio.get_running_loop()
        self._seed_task = loop.run_in_executor(None, self.seed) if self.seed else None
        if self._seed_task is None:
            self.seeded = True

    async def _tick(self):
        task = self._seed_task
        if task is not None and task.done():
            self._seed_task = None
            seed = task.result()  # ошибка REST → переподключение и повторный засев
            with self.lock:
                self.positions = {p["symbol"]: dict(p) for p in seed.get("positions", [])
                                  if _num(p.get("size")) > 0}
                self.orders = {o["orderId"]: dict(o) for o in seed.get("orders", []) if o.get("orderId")}
                self.wallet = seed.get("wallet")
                buffered, self._buffer = self._buffer, []
                for m in buffered:
                    self._apply(m)
                self.seeded = True

    async def _message(self, data: dict):
        if data.get("op") == "subscribe" and data.get("success") is False:
            raise ConnectionError(f"подписка отклонена: {data.get('ret_msg')}")
        if "topic" not in data:
            return
        with self.lock:
            if not self.seeded and self.seed:
                self._buffer.append(data)
                if len(self._buffer) > 5000:
                    raise ConnectionError("слишком долгий засев")
                return
            self._apply(data)

    def _apply(self, msg: dict):
        topic, rows = msg.get("topic", ""), msg.get("data")
        if not isinstance(rows, list):
            return
        for r in rows:
            if not isinstance(r, dict):
                continue
            if topic.startswith("position"):
                if r.get("category", "linear") != "linear" or not r.get("symbol"):
                    continue
                if _num(r.get("size")) > 0 and r.get("side") in ("Buy", "Sell"):
                    p = dict(r)
                    p.setdefault("avgPrice", r.get("entryPrice"))
                    self.positions[r["symbol"]] = p
                else:
                    self.positions.pop(r["symbol"], None)
            elif topic.startswith("order"):
                if r.get("category", "linear") != "linear" or not r.get("orderId"):
                    continue
                if r.get("orderStatus") in FINAL_ORDER:
                    self.orders.pop(r["orderId"], None)
                else:
                    self.orders[r["orderId"]] = dict(r)
            elif topic.startswith("execution"):
                if r.get("category", "linear") != "linear":
                    continue
                self.executions.append(dict(r))
                if self.on_execution:
                    try:
                        self.on_execution(dict(r))
                    except Exception:
                        log.exception("on_execution failed")
            elif topic == "wallet":
                if r.get("accountType", "UNIFIED") == "UNIFIED":
                    self.wallet = dict(r)

    def _closed(self):
        with self.lock:
            self.authed = self.seeded = False
            self._buffer = []
            if self._seed_task is not None:
                self._seed_task.cancel()
            self._seed_task = None
