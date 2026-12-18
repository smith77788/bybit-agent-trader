"""Alert fan-out with de-duplication: Telegram Bot API, a generic JSON webhook and in-process callbacks (used by
the Telegram bot from ``tradebot`` when the engine runs inside it).

Alert delivery can never block or break trading: sends run as background tasks with short timeouts, and
failures are only logged.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
import orjson

from .alerts_ru import humanize_alert
from .logging import get

log = get(__name__)

Sink = Callable[[str, str, dict[str, Any]], Awaitable[None]]

LEVEL_ICON = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨"}


def format_alert(level: str, title: str, payload: dict[str, Any], limit: int = 3500) -> str:
    lines = [f"{LEVEL_ICON.get(level, '•')} [Omni-Quant] {title}"]
    for k, v in payload.items():
        s = v if isinstance(v, str) else orjson.dumps(v, default=str).decode()
        lines.append(f"{k}: {s}")
    text = "\n".join(lines)
    return text if len(text) <= limit else text[: limit - 1] + "…"


class AlertDispatcher:
    def __init__(self, *, telegram_token: str = "", telegram_chat_id: str = "", webhook_url: str = "",
                 dedup_s: float = 300.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.telegram_token, self.telegram_chat_id, self.webhook_url = telegram_token, telegram_chat_id, webhook_url
        self.dedup_s, self._clock = dedup_s, clock
        self._seen: dict[tuple[str, str], float] = {}
        self._sinks: list[Sink] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._session: aiohttp.ClientSession | None = None
        self.sent = 0
        self.suppressed = 0

    def add_sink(self, sink: Sink) -> None:
        self._sinks.append(sink)

    def _duplicate(self, level: str, title: str) -> bool:
        if level == "critical":
            return False                     # never hide a critical alert
        now = self._clock()
        key = (level, title)
        last = self._seen.get(key)
        if last is not None and now - last < self.dedup_s:
            return True
        self._seen[key] = now
        if len(self._seen) > 1000:
            cutoff = now - self.dedup_s
            self._seen = {k: t for k, t in self._seen.items() if t >= cutoff}
        return False

    async def __call__(self, level: str, title: str, payload: dict[str, Any]) -> None:
        emit = {"warning": log.warning, "critical": log.critical}.get(level, log.info)
        emit("alert", severity=level, title=title, payload=payload)
        if self._duplicate(level, title):
            self.suppressed += 1
            return
        self.sent += 1
        for sink in self._sinks:
            self._spawn(self._guard(sink(level, title, payload), "sink"))
        if self.telegram_token and self.telegram_chat_id:
            self._spawn(self._guard(self._telegram(humanize_alert(level, title, payload)), "telegram"))
        if self.webhook_url:
            self._spawn(self._guard(self._webhook(level, title, payload), "webhook"))

    def _spawn(self, coro: Awaitable[None]) -> None:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _guard(coro: Awaitable[None], name: str) -> None:
        try:
            await asyncio.wait_for(coro, 10)
        except Exception as e:
            log.warning("alert_delivery_failed", channel=name, error=repr(e))

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
        return self._session

    async def _telegram(self, text: str) -> None:
        s = await self._sess()
        url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
        async with s.post(url, json={"chat_id": self.telegram_chat_id, "text": text,
                                     "disable_web_page_preview": True}) as r:
            if r.status != 200:
                raise RuntimeError(f"telegram HTTP {r.status}")

    async def _webhook(self, level: str, title: str, payload: dict[str, Any]) -> None:
        s = await self._sess()
        body = orjson.dumps({"source": "omniquant", "level": level, "title": title, "payload": payload},
                            default=str)
        async with s.post(self.webhook_url, data=body, headers={"Content-Type": "application/json"}) as r:
            if r.status >= 300:
                raise RuntimeError(f"webhook HTTP {r.status}")

    async def drain(self, timeout: float = 5.0) -> None:
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=timeout)

    async def close(self) -> None:
        await self.drain()
        if self._session is not None and not self._session.closed:
            await self._session.close()
