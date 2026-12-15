"""Microstructure collector: samples book features and public trades into hourly Parquet chunks.

Layout: ``{root}/micro/{symbol}/{YYYYMMDD}/{first_ts}.parquet`` and ``{root}/trades/{symbol}/{YYYYMMDD}/…``.
Chunks are written atomically (tmp + rename) off the event loop. Old days are pruned by ``retention_days``.
"""
from __future__ import annotations

import asyncio
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ..ops import logging as oqlog
from .features import RAW_MICRO, MicroFrame

log = oqlog.get("oq.ml.collector")

MICRO_COLS = ("ts", "bid", "ask", *RAW_MICRO)
TRADE_COLS = ("ts", "px", "qty", "buy")


def _day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, UTC).strftime("%Y%m%d")


class MicroCollector:
    def __init__(self, root: Path, sample_ms: int = 250, retention_days: int = 14) -> None:
        self.root, self.sample_ms, self.retention_days = root, sample_ms, retention_days
        self._micro: dict[str, list[tuple[float, ...]]] = {}
        self._trades: dict[str, list[tuple[float, ...]]] = {}
        self._last: dict[str, int] = {}
        self.rows_written = 0

    # ------------------------------------------------------------------ capture (event-loop, O(1))
    def on_snapshot(self, symbol: str, ts_ms: int, bid: float, ask: float, feats: dict[str, float]) -> None:
        if ts_ms - self._last.get(symbol, 0) < self.sample_ms or not (0 < bid < ask):
            return
        self._last[symbol] = ts_ms
        nan = float("nan")
        self._micro.setdefault(symbol, []).append(
            (float(ts_ms), bid, ask, *(float(feats.get(k, nan)) for k in RAW_MICRO)))

    def on_trade(self, symbol: str, ts_ms: int, price: float, qty: float, taker_buy: bool) -> None:
        self._trades.setdefault(symbol, []).append((float(ts_ms), price, qty, 1.0 if taker_buy else 0.0))

    def pending(self) -> int:
        return sum(map(len, self._micro.values())) + sum(map(len, self._trades.values()))

    # ------------------------------------------------------------------ persistence
    async def flush(self) -> None:
        micro, self._micro = self._micro, {}
        trades, self._trades = self._trades, {}
        if micro or trades:
            await asyncio.to_thread(self._write_all, micro, trades)

    def _write_all(self, micro: dict[str, list[tuple[float, ...]]], trades: dict[str, list[tuple[float, ...]]]) -> None:
        for kind, buf, cols in (("micro", micro, MICRO_COLS), ("trades", trades, TRADE_COLS)):
            for sym, rows in buf.items():
                if not rows:
                    continue
                arr = np.asarray(rows, dtype=float)
                # split at UTC day boundaries so a chunk never straddles two folders
                days = np.array([_day(int(t)) for t in arr[:, 0]])
                for d in np.unique(days):
                    part = arr[days == d]
                    table = pa.table({c: pa.array(part[:, i].astype(np.int64) if c == "ts" else part[:, i])
                                      for i, c in enumerate(cols)})
                    folder = self.root / kind / sym / str(d)
                    folder.mkdir(parents=True, exist_ok=True)
                    path = folder / f"{int(part[0, 0])}.parquet"
                    tmp = path.with_suffix(".tmp")
                    pq.write_table(table, tmp)
                    tmp.replace(path)
                    self.rows_written += len(part)

    def prune(self, now_ms: int | None = None) -> int:
        now_ms = now_ms if now_ms is not None else time.time_ns() // 1_000_000
        cutoff = _day(now_ms - self.retention_days * 86_400_000)
        removed = 0
        for kind in ("micro", "trades"):
            base = self.root / kind
            if not base.exists():
                continue
            for sym_dir in base.iterdir():
                for day_dir in sym_dir.iterdir() if sym_dir.is_dir() else []:
                    if day_dir.name < cutoff:
                        shutil.rmtree(day_dir, ignore_errors=True)
                        removed += 1
        return removed

    async def run(self, interval_s: float = 60.0) -> None:
        while True:
            await asyncio.sleep(interval_s)
            try:
                await self.flush()
                await asyncio.to_thread(self.prune)
            except OSError as e:          # disk problems must never take trading down
                log.error("collector_flush_failed", error=repr(e))


def _read_concat(folder: Path, since_ms: int, cols: tuple[str, ...]) -> dict[str, np.ndarray] | None:
    if not folder.exists():
        return None
    first_day = _day(since_ms) if since_ms > 0 else ""
    tables = []
    for day_dir in sorted(p for p in folder.iterdir() if p.is_dir() and p.name >= first_day):
        for f in sorted(day_dir.glob("*.parquet")):
            tables.append(pq.read_table(f))
    if not tables:
        return None
    t = pa.concat_tables(tables)
    data = {c: t.column(c).to_numpy() for c in cols}
    order = np.argsort(data["ts"], kind="stable")
    keep = data["ts"][order] >= since_ms
    return {c: v[order][keep] for c, v in data.items()}


def load_micro_frames(root: Path, since_ms: int = 0, max_rows_per_symbol: int = 400_000) -> dict[str, MicroFrame]:
    out: dict[str, MicroFrame] = {}
    base = root / "micro"
    if not base.exists():
        return out
    for sym_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        m = _read_concat(sym_dir, since_ms, MICRO_COLS)
        if m is None or m["ts"].size == 0:
            continue
        if m["ts"].size > max_rows_per_symbol:
            m = {c: v[-max_rows_per_symbol:] for c, v in m.items()}
        tr = _read_concat(root / "trades" / sym_dir.name, int(m["ts"][0]), TRADE_COLS)
        empty_i = np.empty(0, np.int64)
        empty_f = np.empty(0)
        out[sym_dir.name] = MicroFrame(
            ts=m["ts"].astype(np.int64), bid=m["bid"], ask=m["ask"], raw={k: m[k] for k in RAW_MICRO},
            trade_ts=tr["ts"].astype(np.int64) if tr else empty_i, trade_px=tr["px"] if tr else empty_f,
            trade_buy=(tr["buy"] > 0.5) if tr else np.empty(0, bool))
    return out
