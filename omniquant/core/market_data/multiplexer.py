"""WebSocket multiplexer for Bybit V5 streams (aiohttp + orjson, runs on the engine's single event loop).

* subscriptions are chunked (Bybit spot accepts at most 10 args per request) and replayed on reconnect;
* application-level ping every ``ping_s``; a connection silent for ``stale_s`` is torn down;
* reconnect uses exponential backoff with full jitter: ``sleep = U(0, min(cap, base·2^n))``;
* every disconnect is reported so dependent state (order books) is invalidated immediately.
"""
from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
import orjson

from ...ops.logging import get

log = get(__name__)

MessageHandler = Callable[[dict[str, Any]], None]
OpenHook = Callable[["WsConnection"], Awaitable[None]]
EventHook = Callable[[], None]

PUBLIC_URLS = {
    (False, "spot"): "wss://stream.bybit.com/v5/public/spot",
    (False, "linear"): "wss://stream.bybit.com/v5/public/linear",
    (True, "spot"): "wss://stream-testnet.bybit.com/v5/public/spot",
    (True, "linear"): "wss://stream-testnet.bybit.com/v5/public/linear",
}
PRIVATE_URL = {False: "wss://stream.bybit.com/v5/private", True: "wss://stream-testnet.bybit.com/v5/private"}
TRADE_URL = {False: "wss://stream.bybit.com/v5/trade", True: "wss://stream-testnet.bybit.com/v5/trade"}


def backoff_delay(attempt: int, base: float = 0.25, cap: float = 30.0, rng: random.Random | None = None) -> float:
    r = rng or random
    return r.uniform(0.0, min(cap, base * (2 ** attempt)))


class WsConnection:
    def __init__(self, url: str, name: str, on_message: MessageHandler, *, on_open: OpenHook | None = None,
                 on_disconnect: EventHook | None = None, ping_s: float = 20.0, stale_s: float = 30.0,
                 sub_chunk: int = 10, session_factory: Callable[[], aiohttp.ClientSession] | None = None) -> None:
        self.url, self.name = url, name
        self._on_message = on_message
        self._on_open = on_open
        self._on_disconnect = on_disconnect
        self.ping_s, self.stale_s, self.sub_chunk = ping_s, stale_s, sub_chunk
        self._session_factory = session_factory or (lambda: aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=10)))
        self.topics: list[str] = []
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.connected = asyncio.Event()
        self.last_frame = 0.0
        self.connects = 0
        self.reconnects = 0
        self._stop = False

    # ------------------------------------------------------------------ API
    async def send(self, payload: dict[str, Any]) -> None:
        ws = self.ws
        if ws is None or ws.closed:
            raise ConnectionError(f"{self.name}: not connected")
        await ws.send_str(orjson.dumps(payload).decode())

    async def subscribe(self, topics: list[str]) -> None:
        new = [t for t in topics if t not in self.topics]
        self.topics.extend(new)
        if self.ws is not None and not self.ws.closed and new:
            await self._send_subs("subscribe", new)

    async def unsubscribe(self, topics: list[str]) -> None:
        gone = [t for t in topics if t in self.topics]
        self.topics = [t for t in self.topics if t not in gone]
        if self.ws is not None and not self.ws.closed and gone:
            await self._send_subs("unsubscribe", gone)

    async def resubscribe(self, topic: str) -> None:
        """Unsubscribe+subscribe one topic: Bybit answers with a fresh snapshot."""
        if self.ws is not None and not self.ws.closed:
            await self._send_subs("unsubscribe", [topic])
            await self._send_subs("subscribe", [topic])

    async def _send_subs(self, op: str, topics: list[str]) -> None:
        for i in range(0, len(topics), self.sub_chunk):
            await self.send({"op": op, "args": topics[i:i + self.sub_chunk]})

    def stop(self) -> None:
        self._stop = True
        if self.ws is not None and not self.ws.closed:
            asyncio.get_running_loop().create_task(self.ws.close())

    # ------------------------------------------------------------------ loop
    async def run(self) -> None:
        attempt = 0
        while not self._stop:
            got_data = False
            try:
                async with self._session_factory() as session, session.ws_connect(
                        self.url, heartbeat=None, autoping=True, max_msg_size=8 * 1024 * 1024) as ws:
                    self.ws = ws
                    self.connects += 1
                    self.last_frame = time.monotonic()
                    if self._on_open is not None:
                        await self._on_open(self)
                    if self.topics:
                        await self._send_subs("subscribe", list(self.topics))
                    self.connected.set()
                    got_data = await self._read(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("ws_error", stream=self.name, error=f"{type(exc).__name__}: {exc}")
            finally:
                self.ws = None
                if self.connected.is_set():
                    self.connected.clear()
                    if self._on_disconnect is not None:
                        self._on_disconnect()
            if self._stop:
                break
            attempt = 0 if got_data else attempt + 1
            self.reconnects += 1
            await asyncio.sleep(backoff_delay(attempt))

    async def _read(self, ws: aiohttp.ClientWebSocketResponse) -> bool:
        got = False
        ping_due = time.monotonic() + self.ping_s
        while not self._stop:
            now = time.monotonic()
            if now >= ping_due:
                await ws.send_str('{"op":"ping"}')
                ping_due = now + self.ping_s
            if now - self.last_frame > self.stale_s:
                raise TimeoutError(f"{self.name}: no frames for {self.stale_s}s")
            try:
                msg = await ws.receive(timeout=min(1.0, max(0.05, ping_due - now)))
            except (TimeoutError, asyncio.TimeoutError):
                continue
            if msg.type is not aiohttp.WSMsgType.TEXT:
                return got
            self.last_frame = time.monotonic()
            try:
                data = orjson.loads(msg.data)
            except orjson.JSONDecodeError:
                continue
            if isinstance(data, dict):
                got = True
                self._on_message(data)
        return got
