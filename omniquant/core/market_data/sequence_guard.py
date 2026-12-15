"""Sequence Integrity Guard: owns every L2 book, locks a pair on a gap and resynchronises it.

Recovery protocol on a lost update:
  1. the symbol is LOCKED at once (``is_tradeable`` → False) and its book invalidated;
  2. WS deltas arriving meanwhile are buffered;
  3. a REST snapshot (``u``/``seq``) is fetched; buffered deltas with ``u`` above the snapshot are replayed and
     must be contiguous;
  4. if replay is contiguous the book is SYNCED and the pair unlocked, otherwise a WS resubscription is
     requested — Bybit answers a subscription with a fresh snapshot, which also unlocks the pair.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ...ops.logging import get
from ..errors import SequenceGapError
from .orderbook import L2Book

log = get(__name__)

BookKey = tuple[str, str]   # (category, symbol)


@dataclass(frozen=True, slots=True)
class RestSnapshot:
    bids: list[Any]
    asks: list[Any]
    u: int
    seq: int
    ts_ms: int


SnapshotFetcher = Callable[[str, str, int], Awaitable[RestSnapshot]]
Resubscriber = Callable[[str, str], Awaitable[None]]
LockListener = Callable[[BookKey, bool, str], None]


class SequenceGuard:
    def __init__(self, fetch_snapshot: SnapshotFetcher, resubscribe: Resubscriber, depth: int = 50,
                 *, max_buffer: int = 5000) -> None:
        self._fetch = fetch_snapshot
        self._resubscribe = resubscribe
        self.depth = depth
        self.max_buffer = max_buffer
        self.books: dict[BookKey, L2Book] = {}
        self._locked: dict[BookKey, str] = {}
        self._buffers: dict[BookKey, list[dict[str, Any]]] = {}
        self._tasks: dict[BookKey, asyncio.Task[None]] = {}
        self._listeners: list[LockListener] = []
        self.gaps = 0

    def on_lock_change(self, fn: LockListener) -> None:
        self._listeners.append(fn)

    def book(self, category: str, symbol: str) -> L2Book:
        key = (category, symbol)
        if key not in self.books:
            self.books[key] = L2Book(category, symbol, self.depth)
            self._set_lock(key, "awaiting snapshot")
        return self.books[key]

    def is_tradeable(self, category: str, symbol: str) -> bool:
        key = (category, symbol)
        return key in self.books and key not in self._locked and self.books[key].valid

    def lock_reason(self, category: str, symbol: str) -> str | None:
        return self._locked.get((category, symbol))

    def _set_lock(self, key: BookKey, reason: str | None) -> None:
        was = key in self._locked
        if reason is None:
            self._locked.pop(key, None)
        else:
            self._locked[key] = reason
        if was != (reason is not None):
            for fn in self._listeners:
                fn(key, reason is not None, reason or "synced")

    # ------------------------------------------------------------------ stream input
    def on_message(self, category: str, msg: dict[str, Any]) -> None:
        topic: str = msg.get("topic", "")
        symbol = topic.rsplit(".", 1)[-1]
        key = (category, symbol)
        book = self.book(category, symbol)
        if key in self._buffers:                       # resync in progress
            if msg.get("type") == "snapshot":
                self._finish_with_ws_snapshot(key, book, msg)
            else:
                buf = self._buffers[key]
                buf.append(msg)
                if len(buf) > self.max_buffer:
                    del buf[: len(buf) - self.max_buffer]
            return
        try:
            book.apply_message(msg)
        except SequenceGapError as exc:
            self._start_resync(key, str(exc))
            return
        except (KeyError, ValueError, TypeError) as exc:
            book.invalidate()
            self._start_resync(key, f"malformed message: {exc}")
            return
        if book.valid and key in self._locked:
            self._set_lock(key, None)

    def on_disconnect(self, category: str) -> None:
        """A WS drop invalidates every book of that stream until the new snapshot arrives."""
        for key, book in self.books.items():
            if key[0] == category:
                book.invalidate()
                self._buffers.pop(key, None)
                self._set_lock(key, "stream disconnected")

    # ------------------------------------------------------------------ recovery
    def _start_resync(self, key: BookKey, reason: str) -> None:
        self.gaps += 1
        log.warning("orderbook_gap", category=key[0], symbol=key[1], reason=reason)
        self._set_lock(key, f"sequence gap: {reason}")
        self._buffers[key] = []
        if key not in self._tasks or self._tasks[key].done():
            self._tasks[key] = asyncio.get_running_loop().create_task(self._resync(key))

    def _finish_with_ws_snapshot(self, key: BookKey, book: L2Book, msg: dict[str, Any]) -> None:
        self._buffers.pop(key, None)
        task = self._tasks.pop(key, None)
        if task is not None and not task.done():
            task.cancel()
        try:
            book.apply_message(msg)
        except (SequenceGapError, KeyError, ValueError, TypeError) as exc:
            self._start_resync(key, f"bad ws snapshot: {exc}")
            return
        self._set_lock(key, None)

    async def _resync(self, key: BookKey) -> None:
        category, symbol = key
        book = self.books[key]
        try:
            snap = await self._fetch(category, symbol, self.depth)
            book.load_snapshot(snap.bids, snap.asks, snap.u, snap.seq, snap.ts_ms)
            for msg in sorted(self._buffers.get(key, []), key=lambda m: int(m["data"]["u"])):
                book.apply_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:   # any failure falls back to a WS resubscription (fresh snapshot)
            log.warning("orderbook_rest_resync_failed", symbol=symbol, error=str(exc))
            book.invalidate()
            self._buffers[key] = []
            await self._resubscribe(category, symbol)
            return
        self._buffers.pop(key, None)
        self._set_lock(key, None)
        log.info("orderbook_resynced", category=category, symbol=symbol, u=book.u)

    async def close(self) -> None:
        for t in self._tasks.values():
            t.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
