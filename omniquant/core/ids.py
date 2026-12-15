"""Deterministic, idempotent order identifiers: ``{cycle_id}_{leg}_{attempt}``.

The identifier is written to the database *before* the order is sent. After a timeout or a crash the engine
queries the exchange by this id instead of resending, so a network retry can never create a duplicate order.
Bybit accepts up to 36 characters from ``[A-Za-z0-9_-]`` for ``orderLinkId``.
"""
from __future__ import annotations

import re
import threading
import time

from .types import Purpose

MAX_LEN = 36
_VALID = re.compile(r"[A-Za-z0-9_-]{1,36}")
_PURPOSE_CODE = {Purpose.ENTRY: "E", Purpose.HEDGE: "H", Purpose.EXIT: "X", Purpose.UNWIND: "U",
                 Purpose.REBALANCE: "R", Purpose.QUOTE: "Q", Purpose.KILL: "K"}
_CODE_PURPOSE = {v: k for k, v in _PURPOSE_CODE.items()}
_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def _b36(n: int) -> str:
    if n < 0:
        raise ValueError("negative")
    out = ""
    while True:
        n, r = divmod(n, 36)
        out = _ALPHABET[r] + out
        if n == 0:
            return out


class CycleIdFactory:
    """Monotonic cycle ids: strategy tag + base36 epoch ms + base36 per-ms counter (process-unique, sortable)."""

    def __init__(self, clock_ms=lambda: time.time_ns() // 1_000_000) -> None:
        self._clock = clock_ms
        self._lock = threading.Lock()
        self._last_ms = 0
        self._seq = 0

    def new(self, strategy_tag: str) -> str:
        if not re.fullmatch(r"[a-z]{1,3}", strategy_tag):
            raise ValueError("strategy tag must be 1-3 lowercase letters")
        with self._lock:
            now = self._clock()
            if now <= self._last_ms:
                now = self._last_ms
                self._seq += 1
            else:
                self._last_ms, self._seq = now, 0
            return f"{strategy_tag}{_b36(now)}{_b36(self._seq)}"


def order_id(cycle_id: str, leg: int, purpose: Purpose, attempt: int) -> str:
    if not 0 <= leg <= 9 or not 0 <= attempt < 36 ** 3:
        raise ValueError("leg must be 0-9 and attempt < 46656")
    oid = f"{cycle_id}_{leg}{_PURPOSE_CODE[purpose]}_{_b36(attempt)}"
    if not _VALID.fullmatch(oid):
        raise ValueError(f"order id {oid!r} violates exchange format")
    return oid


def parse_order_id(oid: str) -> tuple[str, int, Purpose, int] | None:
    """Inverse of :func:`order_id`; ``None`` for ids not created by this engine."""
    parts = oid.rsplit("_", 2)
    if len(parts) != 3 or len(parts[1]) != 2 or not parts[1][0].isdigit() or parts[1][1] not in _CODE_PURPOSE:
        return None
    try:
        attempt = int(parts[2], 36)
    except ValueError:
        return None
    return parts[0], int(parts[1][0]), _CODE_PURPOSE[parts[1][1]], attempt
