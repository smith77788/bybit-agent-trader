"""Perpetual market history (funding, basis, open interest, price range) backfilled from Bybit and kept on disk
as Parquet. Feeds Model 1 training, its live features and the heuristic funding history."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ..core.types import Category
from ..ops import logging as oqlog
from .features import HOUR_MS, FundingSeries
from .signals import FundingHistory

log = oqlog.get("oq.ml.history")

KINDS: dict[str, tuple[str, ...]] = {
    "funding": ("ts", "rate"),
    "premium": ("ts", "close"),
    "oi": ("ts", "value"),
    "kline": ("ts", "high", "low"),
}


class MarketHistorySource(Protocol):
    async def funding_history(self, symbol: str, start_ms: int | None = None, end_ms: int | None = None,
                              limit: int = 200) -> list[dict[str, Any]]: ...

    async def open_interest(self, symbol: str, interval: str = "5min", limit: int = 200,
                            end_ms: int | None = None) -> list[dict[str, Any]]: ...

    async def premium_klines(self, symbol: str, interval: str, limit: int = 1000,
                             end_ms: int | None = None) -> list[list[str]]: ...

    async def klines(self, category: Category, symbol: str, interval: str, limit: int = 1000,
                     end_ms: int | None = None) -> list[list[str]]: ...


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class HistoryStore:
    """Per-symbol :class:`FundingSeries` with incremental REST backfill and Parquet persistence."""

    def __init__(self, root: Path, funding_history: FundingHistory | None = None) -> None:
        self.root = root
        self.series: dict[str, FundingSeries] = {}
        self.funding_history = funding_history
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ persistence
    def _path(self, kind: str, symbol: str) -> Path:
        return self.root / "history" / kind / f"{symbol}.parquet"

    def _write(self, s: FundingSeries) -> None:
        cols = {
            "funding": {"ts": s.fund_ts, "rate": s.fund_rate},
            "premium": {"ts": s.prem_ts, "close": s.prem_close},
            "oi": {"ts": s.oi_ts, "value": s.oi_val},
            "kline": {"ts": s.k_ts, "high": s.k_high, "low": s.k_low},
        }
        for kind, data in cols.items():
            path = self._path(kind, s.symbol)
            path.parent.mkdir(parents=True, exist_ok=True)
            table = pa.table({k: pa.array(np.asarray(v)) for k, v in data.items()},
                             metadata={"interval_h": str(s.interval_h)})
            tmp = path.with_suffix(".tmp")
            pq.write_table(table, tmp)
            tmp.replace(path)

    def _read(self, symbol: str) -> FundingSeries | None:
        parts: dict[str, dict[str, np.ndarray]] = {}
        interval_h = 8.0
        for kind, names in KINDS.items():
            path = self._path(kind, symbol)
            if not path.exists():
                parts[kind] = {n: np.empty(0) for n in names}
                continue
            t = pq.read_table(path)
            md = t.schema.metadata or {}
            if b"interval_h" in md:
                interval_h = float(md[b"interval_h"])
            parts[kind] = {n: t.column(n).to_numpy() for n in names}
        if all(p["ts"].size == 0 for p in parts.values()):
            return None
        return FundingSeries(symbol, interval_h,
                             parts["funding"]["ts"], parts["funding"]["rate"],
                             parts["premium"]["ts"], parts["premium"]["close"],
                             parts["oi"]["ts"], parts["oi"]["value"],
                             parts["kline"]["ts"], parts["kline"]["high"], parts["kline"]["low"])

    def load(self) -> int:
        folder = self.root / "history" / "funding"
        if not folder.exists():
            return 0
        for path in folder.glob("*.parquet"):
            s = self._read(path.stem)
            if s is not None:
                self.series[s.symbol] = s
                self._feed_heuristic(s)
        return len(self.series)

    def _feed_heuristic(self, s: FundingSeries) -> None:
        if self.funding_history is None:
            return
        for ts, r in zip(s.fund_ts[-self.funding_history.maxlen:], s.fund_rate[-self.funding_history.maxlen:],
                         strict=True):
            self.funding_history.add(s.symbol, int(ts), float(r))

    # ------------------------------------------------------------------ backfill
    async def refresh(self, src: MarketHistorySource, symbols: dict[str, float], days: int = 120,
                      max_pages: int = 20) -> None:
        """Fetch what is missing for ``symbols`` (symbol → funding interval in hours) up to now."""
        async with self._lock:
            for sym, interval_h in symbols.items():
                try:
                    fresh = await self._fetch(src, sym, interval_h, days, max_pages)
                except Exception as e:  # one symbol must not stop the others; retried next refresh
                    log.warning("history_refresh_failed", symbol=sym, error=repr(e))
                    continue
                old = self.series.get(sym)
                s = old.merge(fresh) if old is not None else fresh
                s.interval_h = interval_h
                self.series[sym] = s
                await asyncio.to_thread(self._write, s)
                self._feed_heuristic(s)

    async def _fetch(self, src: MarketHistorySource, sym: str, interval_h: float, days: int,
                     max_pages: int) -> FundingSeries:
        now = _now_ms()
        old = self.series.get(sym)
        floor = now - days * 24 * HOUR_MS

        def since(arr: np.ndarray | None) -> int:
            return int(arr[-1]) if arr is not None and arr.size else floor

        f_ts, f_r = await self._page_dicts(
            lambda end: src.funding_history(sym, end_ms=end, limit=200),
            "fundingRateTimestamp", "fundingRate", since(old.fund_ts if old else None), max_pages)
        o_ts, o_v = await self._page_dicts(
            lambda end: src.open_interest(sym, "1h", 200, end_ms=end),
            "timestamp", "openInterest", since(old.oi_ts if old else None), max_pages)
        p_ts, p_rows = await self._page_klines(lambda end: src.premium_klines(sym, "60", 1000, end_ms=end),
                                               since(old.prem_ts if old else None) - HOUR_MS, max_pages)
        k_ts, k_rows = await self._page_klines(lambda end: src.klines(Category.LINEAR, sym, "60", 1000, end_ms=end),
                                               since(old.k_ts if old else None) - HOUR_MS, max_pages)
        # klines count at their close; drop the still-open bar
        p_close = p_ts + HOUR_MS
        k_close = k_ts + HOUR_MS
        pm = p_close <= now
        km = k_close <= now
        return FundingSeries(sym, interval_h, f_ts, f_r,
                             p_close[pm], p_rows[pm, 3] if p_rows.size else np.empty(0),
                             o_ts, o_v,
                             k_close[km], k_rows[km, 1] if k_rows.size else np.empty(0),
                             k_rows[km, 2] if k_rows.size else np.empty(0))

    @staticmethod
    async def _page_dicts(fetch: Any, ts_key: str, val_key: str, since: int,
                          max_pages: int) -> tuple[np.ndarray, np.ndarray]:
        ts: list[int] = []
        vals: list[float] = []
        end: int | None = None
        for _ in range(max_pages):
            rows = await fetch(end)
            if not rows:
                break
            page_ts = [int(r[ts_key]) for r in rows]
            for r, t in zip(rows, page_ts, strict=True):
                if t > since:
                    ts.append(t)
                    vals.append(float(r[val_key]))
            oldest = min(page_ts)
            if oldest <= since or (end is not None and oldest >= end):
                break
            end = oldest - 1
        return np.asarray(ts, dtype=np.int64), np.asarray(vals, dtype=float)

    @staticmethod
    async def _page_klines(fetch: Any, since: int, max_pages: int) -> tuple[np.ndarray, np.ndarray]:
        """Returns (start times, rows[:, (open, high, low, close)]) newer than ``since``."""
        ts: list[int] = []
        rows_out: list[list[float]] = []
        end: int | None = None
        for _ in range(max_pages):
            rows = await fetch(end)
            if not rows:
                break
            page_ts = [int(r[0]) for r in rows]
            for r, t in zip(rows, page_ts, strict=True):
                if t > since:
                    ts.append(t)
                    rows_out.append([float(r[1]), float(r[2]), float(r[3]), float(r[4])])
            oldest = min(page_ts)
            if oldest <= since or (end is not None and oldest >= end):
                break
            end = oldest - 1
        return np.asarray(ts, dtype=np.int64), np.asarray(rows_out, dtype=float).reshape(-1, 4)
