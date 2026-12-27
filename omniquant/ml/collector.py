"""Microstructure collector: samples book features and public trades into hourly Parquet chunks.

Layout: ``{root}/micro/{symbol}/{YYYYMMDD}/{first_ts}_*.parquet`` and ``{root}/trades/{symbol}/{YYYYMMDD}/…``.
Chunks are published atomically off the event loop. Old days are pruned by ``retention_days``.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ..ops import logging as oqlog
from .features import RAW_MICRO, MicroFrame

log = oqlog.get("oq.ml.collector")

MICRO_COLS = ("ts", "bid", "ask", *RAW_MICRO)
TRADE_COLS = ("ts", "px", "qty", "buy")
# Limit the buffer accumulating while another batch is on the writer thread.
# These limits affect recorded training data only, not market delivery.
_MAX_PENDING_MICRO = 100_000
_MAX_PENDING_TRADES = 200_000
# Reserve space shared with the journal and durable Paper state. This is a
# conservative admission threshold, not a filesystem quota or guarantee.
_MIN_FREE_BYTES = 512 * 1024 * 1024
_MAX_TIMESTAMP_MS = 253_402_300_799_000  # last representable UTC second, in milliseconds


def _day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, UTC).strftime("%Y%m%d")


class MicroCollector:
    def __init__(self, root: Path, sample_ms: int = 250, retention_days: int = 14) -> None:
        self.root, self.sample_ms, self.retention_days = root, sample_ms, retention_days
        self._micro: dict[str, list[tuple[float, ...]]] = {}
        self._trades: dict[str, list[tuple[float, ...]]] = {}
        self._last: dict[str, int] = {}
        self.rows_written = 0
        self.dropped_micro = self.dropped_trades = self.invalid_timestamps = 0
        self._pending_micro = self._pending_trades = 0
        self._limited_micro = self._limited_trades = False
        self._storage_deferred = False

    def _valid_timestamp(self, ts_ms: int) -> bool:
        if 0 < ts_ms <= _MAX_TIMESTAMP_MS:
            return True
        self.invalid_timestamps += 1
        if self.invalid_timestamps == 1:
            log.warning("collector_invalid_timestamp")
        return False

    # ------------------------------------------------------------------ capture (event-loop, O(1))
    def on_snapshot(self, symbol: str, ts_ms: int, bid: float, ask: float, feats: dict[str, float]) -> None:
        if not self._valid_timestamp(ts_ms) or ts_ms - self._last.get(symbol, 0) < self.sample_ms or not (0 < bid < ask):
            return
        if self._pending_micro >= _MAX_PENDING_MICRO:
            self.dropped_micro += 1
            if not self._limited_micro:
                self._limited_micro = True
                log.warning("collector_buffer_limited", stream="micro", limit=_MAX_PENDING_MICRO)
            return
        self._last[symbol] = ts_ms
        self._pending_micro += 1
        nan = float("nan")
        self._micro.setdefault(symbol, []).append(
            (float(ts_ms), bid, ask, *(float(feats.get(k, nan)) for k in RAW_MICRO)))

    def on_trade(self, symbol: str, ts_ms: int, price: float, qty: float, taker_buy: bool) -> None:
        if not self._valid_timestamp(ts_ms):
            return
        if self._pending_trades >= _MAX_PENDING_TRADES:
            self.dropped_trades += 1
            if not self._limited_trades:
                self._limited_trades = True
                log.warning("collector_buffer_limited", stream="trades", limit=_MAX_PENDING_TRADES)
            return
        self._trades.setdefault(symbol, []).append((float(ts_ms), price, qty, 1.0 if taker_buy else 0.0))
        self._pending_trades += 1

    def pending(self) -> int:
        return self._pending_micro + self._pending_trades

    # ------------------------------------------------------------------ persistence
    def _free_bytes(self) -> int | None:
        # A fresh collection directory may not exist yet; do not create
        # anything just to probe. The writer creates it only after admission.
        path = self.root
        while True:
            try:
                return shutil.disk_usage(path).free
            except FileNotFoundError:
                if path == path.parent:
                    return None
                path = path.parent
            except OSError:
                return None

    async def flush(self) -> None:
        if not self.pending():
            return
        free = await asyncio.to_thread(self._free_bytes)
        if free is None or free < _MIN_FREE_BYTES:
            # Retain the bounded pending buffer. New samples still obey the
            # existing admission limits and explicit drop counters.
            if not self._storage_deferred:
                log.warning("collector_storage_deferred", free_bytes=free, reserve_bytes=_MIN_FREE_BYTES)
                self._storage_deferred = True
            return
        if self._storage_deferred:
            log.info("collector_storage_headroom_observed", free_bytes=free)
            self._storage_deferred = False
        micro, self._micro = self._micro, {}
        trades, self._trades = self._trades, {}
        self._pending_micro = self._pending_trades = 0
        self._limited_micro = self._limited_trades = False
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
                    # Distinct flushes can begin at the same exchange millisecond.
                    # Keep timestamp-led ordering (including old bare chunk names).
                    prefix = f"{int(part[0, 0])}_{time.time_ns():020d}_"
                    with tempfile.NamedTemporaryFile(dir=folder, prefix=prefix, suffix=".tmp", delete=False) as f:
                        tmp = Path(f.name)
                    try:
                        pq.write_table(table, tmp)
                        # Publish only the complete file; never replace a prior chunk.
                        tmp.with_suffix(".parquet").hardlink_to(tmp)
                    finally:
                        tmp.unlink(missing_ok=True)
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
                # Existing retention must still run when disk-full prevents
                # a flush. Do not shorten the retention or delete other data.
                await asyncio.to_thread(self.prune)
                await self.flush()
            except OSError as e:          # disk problems must never take trading down
                log.error("collector_flush_failed", error=repr(e))


# Global per run, including trades and all symbols. These bound admitted input
# (not process RSS) before NumPy concatenation/sorting and model allocations.
_HISTORY_MAX_ROWS = 600_000
_HISTORY_MAX_BYTES = 96 * 1024 * 1024
_HISTORY_MAX_FILES = 4_096
_HISTORY_MAX_ENTRIES = 20_000
_HISTORY_MAX_FOOTER_BYTES = 16 * 1024 * 1024
_MAX_FILE_FOOTER_BYTES = 512 * 1024
_HistoryFile = tuple[Path, tuple[int, ...]]
_History = dict[str, tuple[list[_HistoryFile], list[_HistoryFile]]]


class HistoryNotAdmitted(RuntimeError):
    """An entire training input was refused; never swap in a partial sample."""


def _file_version(source: BinaryIO) -> tuple[int, ...]:
    st = os.fstat(source.fileno())
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _admit_history(root: Path, since_ms: int) -> _History:
    """Inspect a bounded manifest before decoding any row from this window."""
    used = dict.fromkeys(("rows", "bytes", "files", "entries", "footer bytes"), 0)

    def take(kind: str, n: int, limit: int) -> None:
        if n < 0:
            raise HistoryNotAdmitted("microstructure history has invalid resource metadata")
        used[kind] += n
        if used[kind] > limit:
            raise HistoryNotAdmitted(f"microstructure history limit: {kind}")

    def scan(folder: Path, *, directories: bool, prefix: str = "") -> list[Path]:
        found = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    take("entries", 1, _HISTORY_MAX_ENTRIES)
                    if directories:
                        if entry.name >= prefix and entry.is_dir(follow_symlinks=False):
                            found.append(Path(entry.path))
                    elif entry.name.endswith(".parquet") and entry.is_file(follow_symlinks=False):
                        found.append(Path(entry.path))
        except FileNotFoundError:
            pass
        return sorted(found)

    first = _day(since_ms) if since_ms > 0 else ""

    def collect(folder: Path, cols: tuple[str, ...]) -> list[_HistoryFile]:
        files = []
        for day in scan(folder, directories=True, prefix=first):
            for path in scan(day, directories=False):
                take("files", 1, _HISTORY_MAX_FILES)
                with path.open("rb") as source:
                    v = _file_version(source)
                    if v[2] < 12:
                        raise HistoryNotAdmitted("microstructure history has an invalid footer")
                    source.seek(-8, os.SEEK_END)
                    trailer = source.read(8)
                    size = int.from_bytes(trailer[:4], "little")
                    if trailer[4:] != b"PAR1" or not 0 < size <= v[2] - 12:
                        raise HistoryNotAdmitted("microstructure history has an invalid footer")
                    if size > _MAX_FILE_FOOTER_BYTES:
                        raise HistoryNotAdmitted("microstructure history limit: file footer bytes")
                    take("footer bytes", size, _HISTORY_MAX_FOOTER_BYTES)
                    source.seek(0)
                    parquet = pq.ParquetFile(source, thrift_string_size_limit=_MAX_FILE_FOOTER_BYTES,
                                             thrift_container_size_limit=_MAX_FILE_FOOTER_BYTES)
                    metadata = parquet.metadata
                    schema = parquet.schema_arrow
                    for name in cols:
                        i = schema.get_field_index(name)
                        if i < 0 or not (pa.types.is_integer(schema[i].type) or pa.types.is_floating(schema[i].type)):
                            raise HistoryNotAdmitted("microstructure history has an invalid numeric schema")
                    take("rows", metadata.num_rows, _HISTORY_MAX_ROWS)
                    for i in range(metadata.num_row_groups):
                        take("bytes", metadata.row_group(i).total_byte_size, _HISTORY_MAX_BYTES)
                    if _file_version(source) != v:
                        raise HistoryNotAdmitted("microstructure history changed during admission")
                    files.append((path, v))
        return files

    out = {}
    for sym in scan(root / "micro", directories=True):
        micro = collect(sym, MICRO_COLS)
        if micro:
            out[sym.name] = (micro, collect(root / "trades" / sym.name, TRADE_COLS))
    return out


def _read_concat(files: list[_HistoryFile], since_ms: int, cols: tuple[str, ...]) -> dict[str, np.ndarray] | None:
    tables = []
    for path, expected in files:
        try:
            source = path.open("rb")
        except FileNotFoundError as e:
            raise HistoryNotAdmitted("microstructure history changed after admission") from e
        with source:
            # Reuse this descriptor after checking it. A replaced path must not
            # let a different, unchecked file slip into the decoding pass.
            if _file_version(source) != expected:
                raise HistoryNotAdmitted("microstructure history changed after admission")
            tables.append(pq.ParquetFile(source, thrift_string_size_limit=_MAX_FILE_FOOTER_BYTES,
                                         thrift_container_size_limit=_MAX_FILE_FOOTER_BYTES).read(columns=list(cols)))
            if _file_version(source) != expected:
                raise HistoryNotAdmitted("microstructure history changed during decode")
    if not tables:
        return None
    t = pa.concat_tables(tables)
    data = {c: t.column(c).to_numpy() for c in cols}
    order = np.argsort(data["ts"], kind="stable")
    keep = data["ts"][order] >= since_ms
    return {c: v[order][keep] for c, v in data.items()}


def load_micro_frames(root: Path, since_ms: int = 0, max_rows_per_symbol: int = 400_000) -> dict[str, MicroFrame]:
    out: dict[str, MicroFrame] = {}
    for symbol, (micro, trades) in _admit_history(root, since_ms).items():
        m = _read_concat(micro, since_ms, MICRO_COLS)
        if m is None or m["ts"].size == 0:
            continue
        if m["ts"].size > max_rows_per_symbol:
            m = {c: v[-max_rows_per_symbol:] for c, v in m.items()}
        tr = _read_concat(trades, int(m["ts"][0]), TRADE_COLS)
        empty_i = np.empty(0, np.int64)
        empty_f = np.empty(0)
        out[symbol] = MicroFrame(
            ts=m["ts"].astype(np.int64), bid=m["bid"], ask=m["ask"], raw={k: m[k] for k in RAW_MICRO},
            trade_ts=tr["ts"].astype(np.int64) if tr else empty_i, trade_px=tr["px"] if tr else empty_f,
            trade_buy=(tr["buy"] > 0.5) if tr else np.empty(0, bool))
    return out
