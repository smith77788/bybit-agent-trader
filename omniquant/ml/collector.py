"""Microstructure collector: samples book features and public trades into hourly Parquet chunks.

Layout: ``{root}/micro/{symbol}/{YYYYMMDD}/{first_ts}_*.parquet`` and ``{root}/trades/{symbol}/{YYYYMMDD}/…``.
Chunks are published atomically off the event loop. Old days are pruned by ``retention_days``.
"""
from __future__ import annotations

import asyncio
import heapq
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO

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
# Start earlier than the write-admission floor, and recover with hysteresis.
_PRESSURE_START_BYTES = 768 * 1024 * 1024
_PRESSURE_TARGET_BYTES = 1024 * 1024 * 1024
_PRESSURE_MAX_FILES = 4096
_PRESSURE_MAX_ENTRIES = 50_000
_STORAGE_PROBE_LOG_INTERVAL_S = 300.0
_CHUNK_NAME = re.compile(r"([0-9]{1,15})(?:_[0-9]{20}_[A-Za-z0-9_]+)?\.parquet\Z")
_SYMBOL_NAME = re.compile(r"[A-Z0-9._-]{1,40}\Z")
_MAX_TIMESTAMP_MS = 253_402_300_799_000  # last representable UTC second, in milliseconds


def _day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, UTC).strftime("%Y%m%d")


@dataclass
class _DayScan:
    key: tuple
    version: tuple
    iterator: Any
    names: list[str] = field(default_factory=list)
    overflow: bool = False
    continued: bool = False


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
        self._reclaiming = False
        self._last_storage_probe_log: float | None = None
        # One read-only continuation per periodic age/pressure mode. No
        # iterator is retained for startup's explicit wall-time budget.
        self._day_scans: dict[bool, _DayScan] = {}
        self._scan_lock = threading.RLock()
        self._scan_cancelled = threading.Event()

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
        if free is None or free < (_PRESSURE_TARGET_BYTES if self._reclaiming else _MIN_FREE_BYTES):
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

    def prune(self, now_ms: int | None = None, *, deadline: float | None = None) -> int:
        now_ms = now_ms if now_ms is not None else time.time_ns() // 1_000_000
        cutoff = _day(now_ms - self.retention_days * 86_400_000)
        _, days = self._prune_cache(cutoff, pressure=False, deadline=deadline)
        return days

    @staticmethod
    def _mount_id(fd: int) -> int | None:
        # A device ID alone cannot distinguish a same-device bind mount.
        # Railway runs Linux; if mount identity is unavailable, do not delete.
        try:
            with open(f'/proc/self/fdinfo/{fd}', encoding='ascii') as stream:
                for line in stream:
                    if line.startswith('mnt_id:'):
                        return int(line.split(':', 1)[1])
        except (OSError, ValueError):
            pass
        return None

    @classmethod
    def _dir_identity(cls, fd: int) -> tuple[int, int, int] | None:
        try:
            st = os.fstat(fd)
            mount = cls._mount_id(fd)
            if stat.S_ISDIR(st.st_mode) and mount is not None:
                return st.st_dev, st.st_ino, mount
        except OSError:
            pass
        return None

    @classmethod
    @contextmanager
    def _cache_root(cls, path: Path):
        # Walk every component no-follow; a final-component check alone does
        # not protect a configured root with an intermediate symlink.
        fd = None
        try:
            try:
                absolute = path.absolute()
                if '..' not in absolute.parts:
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    fd = os.open(absolute.anchor, flags)
                    for component in absolute.parts[1:]:
                        child = os.open(component, flags, dir_fd=fd)
                        os.close(fd)
                        fd = child
                    if cls._dir_identity(fd) is None:
                        os.close(fd)
                        fd = None
            except (AttributeError, OSError):
                if fd is not None:
                    os.close(fd)
                    fd = None
            yield fd
        finally:
            if fd is not None:
                os.close(fd)

    @classmethod
    @contextmanager
    def _cache_dir(cls, name, parent, root_identity):
        """Open a child on the positively identified collection mount."""
        fd = None
        try:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                identity = cls._dir_identity(fd)
                if identity is None or (identity[0], identity[2]) != (root_identity[0], root_identity[2]):
                    os.close(fd)
                    fd = None
            except (AttributeError, OSError):
                if fd is not None:
                    os.close(fd)
                    fd = None
            yield fd
        finally:
            if fd is not None:
                os.close(fd)

    def _cache_attached(self, root_fd: int, chain: tuple) -> bool:
        root_identity = self._dir_identity(root_fd)
        if root_identity is None:
            return False
        with self._cache_root(self.root) as current:
            if current is None or self._dir_identity(current) != root_identity:
                return False
        parent = root_fd
        for name, child in chain:
            child_identity = self._dir_identity(child)
            with self._cache_dir(name, parent, root_identity) as current:
                if current is None or child_identity is None or self._dir_identity(current) != child_identity:
                    return False
            parent = child
        return True

    @classmethod
    def _unlink_chunk(cls, day_fd: int, filename: str, day: str, cols: tuple, device: int, attached) -> bool:
        match = _CHUNK_NAME.fullmatch(filename)
        if not match or not 0 < int(match[1]) <= _MAX_TIMESTAMP_MS or _day(int(match[1])) != day:
            return False
        fd = None
        try:
            named = os.stat(filename, dir_fd=day_fd, follow_symlinks=False)
            if (not stat.S_ISREG(named.st_mode) or named.st_dev != device or
                    named.st_nlink != 1 or named.st_size < 12):
                return False
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=day_fd)
            before = os.fstat(fd)
            mount = cls._mount_id(day_fd)
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or mount is None or
                    cls._mount_id(fd) != mount or (named.st_dev, named.st_ino, named.st_size,
                    named.st_mtime_ns, named.st_ctime_ns) != (before.st_dev, before.st_ino,
                    before.st_size, before.st_mtime_ns, before.st_ctime_ns)):
                return False
            with os.fdopen(fd, 'rb', closefd=False) as f:
                if f.read(4) != b'PAR1':
                    return False
                f.seek(-8, os.SEEK_END)
                footer = f.read(8)
                size = int.from_bytes(footer[:4], 'little')
                if footer[4:] != b'PAR1' or not 0 < size <= min(_MAX_FILE_FOOTER_BYTES, before.st_size-12):
                    return False
                f.seek(0)
                parquet = pq.ParquetFile(f, thrift_string_size_limit=_MAX_FILE_FOOTER_BYTES,
                                         thrift_container_size_limit=_MAX_FILE_FOOTER_BYTES)
                schema = parquet.schema_arrow
                if (tuple(schema.names) != cols or not pa.types.is_integer(schema.field('ts').type) or
                        any(not (pa.types.is_integer(field.type) or pa.types.is_floating(field.type))
                            for field in schema)):
                    return False
                # Filename/day agreement is insufficient: reject copied or
                # misnamed chunks whose bounded metadata cannot prove all
                # actual recorded timestamps belong to that closed day.
                metadata = parquet.metadata
                if metadata.num_rows < 1 or metadata.num_row_groups < 1:
                    return False
                for i in range(metadata.num_row_groups):
                    group = metadata.row_group(i)
                    ts = group.column(0).statistics
                    if (group.num_rows < 1 or ts is None or not ts.has_min_max or ts.null_count != 0 or
                            type(ts.min) is not int or type(ts.max) is not int or
                            not 0 < ts.min <= ts.max <= _MAX_TIMESTAMP_MS or
                            _day(ts.min) != day or _day(ts.max) != day):
                        return False
                current = os.stat(filename, dir_fd=day_fd, follow_symlinks=False)
                if current.st_nlink != 1 or _file_version(f) != (current.st_dev, current.st_ino, current.st_size,
                                        current.st_mtime_ns, current.st_ctime_ns):
                    return False
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != _file_version(f):
                    return False
                # This is a cooperative-owner directory, not an atomic check
                # against a hostile writer replacing the name after stat.
                if not attached():
                    return False
                os.unlink(filename, dir_fd=day_fd)
                return True
        except (OSError, ValueError, pa.ArrowException):
            return False
        finally:
            if fd is not None:
                os.close(fd)

    def _close_cache_scans(self, pressure: bool | None = None) -> None:
        # The worker may still be in a bounded to_thread scan when run()
        # is cancelled. Serialize close with that worker, never its iterator.
        with self._scan_lock:
            modes = tuple(self._day_scans) if pressure is None else (pressure,)
            for mode in modes:
                scan = self._day_scans.pop(mode, None)
                if scan is not None:
                    scan.iterator.close()

    @classmethod
    def _day_version(cls, fd: int) -> tuple | None:
        identity = cls._dir_identity(fd)
        if identity is None:
            return None
        try:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) == identity[:2]:
                return (*identity, st.st_mtime_ns, st.st_ctime_ns)
        except OSError:
            pass
        return None

    def _periodic_filenames(self, folder: int, key: tuple, pressure: bool,
                            remaining: int, attached) -> tuple[list[str] | None, int, bool, tuple | None]:
        # A completed scan is required before selecting even the first file.
        # Retain only the oldest bounded candidate names across passes; a
        # mutated or detached closed day invalidates the enumeration.
        version = self._day_version(folder)
        if version is None or not attached() or self._scan_cancelled.is_set():
            self._close_cache_scans(pressure)
            return None, 0, False, None
        scan = self._day_scans.get(pressure)
        if scan is not None and (scan.key != key or scan.version != version):
            self._close_cache_scans(pressure)
            scan = None
        if remaining <= 0:
            return None, 0, False, None
        consumed = 0
        batch = []
        complete = False
        try:
            if scan is None:
                scan = _DayScan(key, version, os.scandir(folder))
                self._day_scans[pressure] = scan
            while consumed < remaining and not self._scan_cancelled.is_set():
                try:
                    entry = next(scan.iterator)
                except StopIteration:
                    complete = True
                    break
                consumed += 1
                if _CHUNK_NAME.fullmatch(entry.name):
                    batch.append(entry.name)
            if self._scan_cancelled.is_set() or self._day_version(folder) != version or not attached():
                self._close_cache_scans(pressure)
                return None, consumed, False, None
            scan.overflow |= len(scan.names) + len(batch) > _PRESSURE_MAX_ENTRIES
            scan.names = list(islice(heapq.merge(scan.names, sorted(batch)), _PRESSURE_MAX_ENTRIES))
            if not complete:
                scan.continued = True
                return None, consumed, False, None
            chosen, overflow = scan.names, scan.overflow
            # For a scan completed across different passes, its verified
            # directory version remains the deletion fence. After a single
            # successful unlink the directory changes; rescan next pass
            # rather than accepting a new version we cannot attribute solely
            # to that unlink.
            fence = scan.version if scan.continued else None
            self._close_cache_scans(pressure)
            return chosen, consumed, overflow, fence
        except OSError:
            self._close_cache_scans(pressure)
            return None, consumed, False, None

    def _observe_storage_probe(self, free: int | None) -> None:
        # Report the existing pre-reclaim measurement, not a deletion or
        # successful cycle. No extra disk probe, paths, or cache details.
        now = time.monotonic()
        previous = self._last_storage_probe_log
        if previous is not None and now - previous < _STORAGE_PROBE_LOG_INTERVAL_S:
            return
        # Throttle attempts as well as successful logs.
        self._last_storage_probe_log = now
        if free is None:
            state = "unknown"
        elif free >= _PRESSURE_TARGET_BYTES:
            state = "target_observed"
        elif self._reclaiming:
            state = "active"
        elif free < _PRESSURE_START_BYTES:
            state = "below_start"
        else:
            state = "not_started"
        try:
            log.info("collector_storage_probe", free_bytes=free, pressure_state=state,
                     pressure_start_bytes=_PRESSURE_START_BYTES,
                     pressure_target_bytes=_PRESSURE_TARGET_BYTES,
                     write_reserve_bytes=_MIN_FREE_BYTES)
        except Exception:
            # Diagnostics must not affect the existing cleanup/admission path.
            pass

    def reclaim_pressure(self, now_ms: int | None = None, *, deadline: float | None = None) -> int:
        """Recycle oldest *closed* UTC-day collector chunks below disk headroom.

        Public market cache only, not account state or other model/history paths.
        Each pass is bounded; if more space is needed it continues next pass.
        """
        free = self._free_bytes()
        self._observe_storage_probe(free)
        if free is None:
            self._close_cache_scans(True)
            return 0
        if free >= _PRESSURE_TARGET_BYTES:
            self._close_cache_scans(True)
            self._reclaiming = False
            return 0
        if not self._reclaiming and free >= _PRESSURE_START_BYTES:
            self._close_cache_scans(True)
            return 0
        if not self._reclaiming:
            log.warning("collector_storage_reclaim_started", free_bytes=free)
            self._reclaiming = True
        today = _day(now_ms if now_ms is not None else time.time_ns() // 1_000_000)
        removed, _ = self._prune_cache(today, pressure=True, deadline=deadline)
        free = self._free_bytes()
        if free is None:
            self._close_cache_scans(True)
        elif free >= _PRESSURE_TARGET_BYTES:
            self._close_cache_scans(True)
            self._reclaiming = False
        return removed

    def _prune_cache(self, cutoff: str, *, pressure: bool, deadline: float | None) -> tuple[int, int]:
        with self._scan_lock:
            if deadline is not None:
                self._close_cache_scans(pressure)
            return self._prune_cache_locked(cutoff, pressure=pressure, deadline=deadline)

    def _prune_cache_locked(self, cutoff: str, *, pressure: bool, deadline: float | None) -> tuple[int, int]:
        entries = 0
        def expired():
            return self._scan_cancelled.is_set() or (deadline is not None and time.monotonic() >= deadline)
        def names(fd):
            nonlocal entries
            if fd is None:
                return
            with os.scandir(fd) as it:
                for entry in it:
                    entries += 1
                    if entries > _PRESSURE_MAX_ENTRIES or expired():
                        return
                    yield entry.name

        removed = days = 0
        with self._cache_root(self.root) as root_fd:
            if root_fd is None:
                self._close_cache_scans(pressure)
                return 0, 0
            root_identity = self._dir_identity(root_fd)
            if root_identity is None:
                self._close_cache_scans(pressure)
                return 0, 0
            device = root_identity[0]
            partitions = []
            for kind in ('micro', 'trades'):
                with self._cache_dir(kind, root_fd, root_identity) as stream:
                    for sym in names(stream):
                        if not _SYMBOL_NAME.fullmatch(sym) or sym in ('.', '..'):
                            continue
                        with self._cache_dir(sym, stream, root_identity) as symbol:
                            for day in names(symbol):
                                if re.fullmatch(r'[0-9]{8}', day) and day < cutoff:
                                    partitions.append((day, kind, sym))
            if expired():
                self._close_cache_scans(pressure)
                return 0, 0
            if entries > _PRESSURE_MAX_ENTRIES:
                self._close_cache_scans(pressure)
                log.warning("collector_reclaim_scan_limited", entries=entries)
                return 0, 0
            # Oldest day first, then immutable chunk timestamp within the day.
            for day, kind, sym in sorted(partitions):
                if expired():
                    return removed, days
                with self._cache_dir(kind, root_fd, root_identity) as stream:
                    if stream is None:
                        continue
                    with self._cache_dir(sym, stream, root_identity) as symbol:
                        if symbol is None:
                            continue
                        with self._cache_dir(day, symbol, root_identity) as folder:
                            if folder is None:
                                continue
                            chain = ((kind, stream), (sym, symbol), (day, folder))
                            def attached():
                                return self._cache_attached(root_fd, chain)
                            overflow = False
                            fence = None
                            if deadline is None:
                                chain_ids = tuple(self._dir_identity(fd) for _, fd in chain)
                                if any(identity is None for identity in chain_ids):
                                    self._close_cache_scans(pressure)
                                    return removed, days
                                filenames, scanned, overflow, fence = self._periodic_filenames(
                                    folder, (root_identity, chain_ids, day, kind, sym), pressure,
                                    _PRESSURE_MAX_ENTRIES - entries, attached)
                                entries += scanned
                                if filenames is None:
                                    return removed, days
                            else:
                                # Startup remains a single bounded complete scan;
                                # do not retain cursors beyond its wall budget.
                                filenames = sorted(names(folder))
                                if entries > _PRESSURE_MAX_ENTRIES or expired():
                                    return removed, days
                            def unchanged():
                                return attached() and (fence is None or self._day_version(folder) == fence)
                            before = removed
                            for filename in filenames:
                                if removed >= _PRESSURE_MAX_FILES or expired():
                                    return removed, days
                                if pressure:
                                    free = self._free_bytes()
                                    if free is None or free >= _PRESSURE_TARGET_BYTES:
                                        return removed, days
                                if not unchanged():
                                    return removed, days
                                if self._unlink_chunk(folder, filename, day, MICRO_COLS if kind == 'micro' else TRADE_COLS,
                                                      device, lambda: not expired() and unchanged()):
                                    removed += 1
                                    if fence is not None:
                                        return removed, days
                            if entries > _PRESSURE_MAX_ENTRIES:
                                return removed, days
                            if overflow:
                                # Do not advance to newer days or skip a range of
                                # names rejected by the existing file checks.
                                if removed == before:
                                    log.warning("collector_reclaim_candidates_blocked")
                                return removed, days
                            # Remove only an empty, still-identical directory, never
                            # an arbitrary tree or files of unknown ownership.
                            try:
                                if expired() or not unchanged():
                                    return removed, days
                                os.rmdir(day, dir_fd=symbol)
                                days += 1
                            except OSError:
                                pass
        self._close_cache_scans(pressure)
        return removed, days

    async def run(self, interval_s: float = 60.0) -> None:
        self._scan_cancelled.clear()
        try:
            while True:
                await asyncio.sleep(interval_s)
                try:
                    # Existing retention must still run when disk-full prevents
                    # a flush. Do not shorten the retention or delete other data.
                    await asyncio.to_thread(self.prune)
                    removed = await asyncio.to_thread(self.reclaim_pressure)
                    if removed:
                        log.info("collector_storage_reclaimed", chunks=removed)
                    await self.flush()
                except OSError as e:          # disk problems must never take trading down
                    self._close_cache_scans()
                    log.error("collector_flush_failed", error=repr(e))
        finally:
            self._scan_cancelled.set()
            await asyncio.shield(asyncio.to_thread(self._close_cache_scans))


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
