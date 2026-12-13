"""Read-only, bounded fan-out for Bybit V5 linear order book snapshots."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
import json
import re
import time

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType

URL = "wss://stream.bybit.com/v5/public/linear"
DEPTH = 50
FRESH_MS = 8_000
DECIMAL = re.compile(r"[0-9]{1,20}(?:\.[0-9]{1,20})?")


def now_ms():
    return time.time_ns() // 1_000_000


class Book:
    def __init__(self, symbol):
        self.symbol = symbol
        self.reset()

    def reset(self):
        self.bids, self.asks = {}, {}
        self.u = self.seq = self.ts = None

    @staticmethod
    def _side(values, previous):
        if not isinstance(values, list) or len(values) > 2 * DEPTH:
            raise ValueError("invalid levels")
        result = dict(previous)
        seen = set()
        for row in values:
            if not isinstance(row, list) or len(row) != 2 or not all(
                isinstance(n, str) and DECIMAL.fullmatch(n) for n in row
            ):
                raise ValueError("invalid level")
            price, qty = (Decimal(n) for n in row)
            if price <= 0 or price in seen:
                raise ValueError("invalid price")
            seen.add(price)
            if qty:
                result[price] = row
            else:
                result.pop(price, None)
        if len(result) > DEPTH:
            raise ValueError("depth exceeded")
        return result

    def apply(self, message):
        if not isinstance(message, dict):
            self.reset()
            raise ValueError("invalid message")
        if message.get("topic") != f"orderbook.{DEPTH}.{self.symbol}":
            return
        try:
            data = message["data"]
            kind = message["type"]
            if not isinstance(data, dict) or data.get("s") != self.symbol:
                raise ValueError("unexpected symbol")
            u, seq, ts = data["u"], data["seq"], int(message["ts"])
            if any(type(n) is not int or n < 1 for n in (u, seq)) or not -1000 <= now_ms() - ts < FRESH_MS:
                raise ValueError("invalid sequence or timestamp")
            if kind == "snapshot":
                prev_bids, prev_asks = {}, {}
            elif kind == "delta" and self.u is not None and u > self.u and seq > self.seq and ts >= self.ts:
                # Cross sequence is not specified to be contiguous.
                prev_bids, prev_asks = self.bids, self.asks
            else:
                raise ValueError("no valid snapshot or out-of-order delta")
            bids = self._side(data["b"], prev_bids)
            asks = self._side(data["a"], prev_asks)
            if bids and asks and max(bids) >= min(asks):
                raise ValueError("crossed book")
            self.bids, self.asks, self.u, self.seq, self.ts = bids, asks, u, seq, ts
        except (ValueError, KeyError, TypeError, OverflowError):
            self.reset()
            raise ValueError("invalid Bybit book") from None

    def payload(self):
        ts = now_ms()
        if self.ts is None or not -1000 <= ts - self.ts < FRESH_MS or not self.bids or not self.asks:
            return None
        return {
            "type": "book", "symbol": self.symbol, "ts": self.ts, "server_ts": ts,
            "bids": [self.bids[p] for p in sorted(self.bids, reverse=True)[:12]],
            "asks": [self.asks[p] for p in sorted(self.asks)[:12]],
        }


async def upstream(book):
    topic = f"orderbook.{DEPTH}.{book.symbol}"
    async with ClientSession(timeout=ClientTimeout(total=12)) as session:
        async with session.ws_connect(URL, heartbeat=20, max_msg_size=128 * 1024) as ws:
            await ws.send_json({"op": "subscribe", "args": [topic]})
            loop = asyncio.get_running_loop()
            snapshot_due = loop.time() + 8
            ping_due = loop.time() + 20
            while True:
                current = loop.time()
                if current >= ping_due:
                    await ws.send_json({"op": "ping"})
                    ping_due = current + 20
                if book.ts is None and current >= snapshot_due:
                    raise TimeoutError("no snapshot")
                timeout = max(0.05, min(ping_due - current,
                                        snapshot_due - current if book.ts is None else 20))
                try:
                    msg = await ws.receive(timeout=timeout)
                except TimeoutError:
                    continue
                if msg.type != WSMsgType.TEXT:
                    return
                data = json.loads(msg.data)
                if isinstance(data, dict) and data.get("op") == "subscribe" and data.get("success") is False:
                    raise ValueError("subscription rejected")
                book.apply(data)


@dataclass
class Feed:
    book: Book
    task: asyncio.Task
    refs: int = 1


class Hub:
    def __init__(self, connect=upstream):
        self.connect = connect
        self.feeds = {}
        self.sockets = set()
        self.connect_lock = asyncio.Lock()
        self.next_connect = 0.

    async def _pump(self, book):
        delay = 1
        loop = asyncio.get_running_loop()
        while True:
            try:
                # One shared cap: rapidly switching pairs cannot create an
                # unbounded burst of new provider connections.
                async with self.connect_lock:
                    await asyncio.sleep(max(0, self.next_connect - loop.time()))
                    self.next_connect = loop.time() + 1
                await self.connect(book)
            except (ClientError, TimeoutError, ValueError, OSError):
                pass
            finally:
                had_book = book.ts is not None
                book.reset()
            if had_book:
                delay = 1
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

    def acquire(self, symbol):
        feed = self.feeds.get(symbol)
        if feed:
            feed.refs += 1
            return feed.book
        if len(self.feeds) >= 8:
            return None
        book = Book(symbol)
        self.feeds[symbol] = Feed(book, asyncio.create_task(self._pump(book)))
        return book

    async def release(self, symbol):
        feed = self.feeds.get(symbol)
        if not feed:
            return
        feed.refs -= 1
        if not feed.refs:
            self.feeds.pop(symbol)
            feed.task.cancel()
            await asyncio.gather(feed.task, return_exceptions=True)

    async def shutdown(self, _app):
        await asyncio.gather(*(s.close(code=1001) for s in list(self.sockets)), return_exceptions=True)
        tasks = [f.task for f in self.feeds.values()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
