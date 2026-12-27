"""Disk pressure evicts only known closed public-market chunks, never account state."""
from datetime import UTC, datetime
import os
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from omniquant.ml import collector

NOW = int(datetime(2026, 12, 27, 12, tzinfo=UTC).timestamp() * 1000)
DAY = 86_400_000
MIB = 1024**2


def chunk(root, age_days, kind='trades', symbol='FIXTURE', suffix=''):
    ts = NOW - age_days * DAY
    folder = root / kind / symbol / collector._day(ts)
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / f'{ts}{suffix}.parquet'
    pq.write_table(pa.table({'ts': [ts], 'px': [1.0], 'qty': [2.0], 'buy': [0.0]}), p)
    return p


def test_pressure_reclaims_oldest_closed_days_until_actual_headroom(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = chunk(root, 3, suffix='_00000000000000000001_abc')
    newer = chunk(root, 2)
    latest = chunk(root, 1)
    current = chunk(root, 0)
    journal = tmp_path / 'journal.sqlite'
    journal.write_bytes(b'keep')
    history = root / 'history' / 'funding' / 'public.parquet'
    history.parent.mkdir(parents=True)
    history.write_bytes(b'keep')
    critical = root / 'trades' / 'FIXTURE' / collector._day(NOW-3*DAY) / 'paper.json'
    critical.write_bytes(b'keep')
    c = collector.MicroCollector(root)
    monkeypatch.setattr(c, '_free_bytes', lambda: (100 + 500*sum(not p.exists() for p in (old,newer,latest)))*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 2
    assert not old.exists() and not newer.exists()
    assert latest.exists() and current.exists()
    assert journal.read_bytes() == history.read_bytes() == critical.read_bytes() == b'keep'
    assert c.reclaim_pressure(now_ms=NOW) == 0


def test_unknown_capacity_and_unsafe_files_are_never_deleted(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = chunk(root, 3)
    target = tmp_path / 'user_data.parquet'
    pq.write_table(pa.table({'secret': ['synthetic']}), target)
    day = old.parent
    ts = NOW - 3*DAY
    symlink = day / f'{ts}_00000000000000000001_alias.parquet'
    symlink.symlink_to(target)
    hardlink = day / f'{ts}_00000000000000000001_hard.parquet'
    os.link(target, hardlink)
    fake = day / f'{ts}_00000000000000000001_fake.parquet'
    fake.write_bytes(b'not a parquet file')
    unknown = day / f'{ts}_00000000000000000001_unknown.parquet'
    pq.write_table(pa.table({'identity': ['synthetic']}), unknown)
    tmp = day / f'{ts}_00000000000000000001_x.tmp'
    tmp.write_bytes(b'temp')
    wrong = day / f'{NOW}.parquet'
    pq.write_table(pa.table({'ts': [NOW]}), wrong)
    alias = root / 'micro'
    alias.symlink_to(tmp_path, target_is_directory=True)
    c = collector.MicroCollector(root)
    monkeypatch.setattr(c, '_free_bytes', lambda: None)
    assert c.reclaim_pressure(now_ms=NOW) == 0 and old.exists()
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 1 and not old.exists()
    for p in [target, symlink, hardlink, fake, unknown, tmp, wrong, alias]:
        assert p.exists()


def test_bounded_reclamation_continues_next_cycle_without_erasing_today(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = [chunk(root, age) for age in (4,3,2,1)]
    today = chunk(root, 0)
    c = collector.MicroCollector(root)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_FILES', 1, raising=False)
    # Actual free space rises from 100 to 400, 700, 1000, 1300 MiB.
    # Crossing the start threshold must not abandon the recovery target.
    monkeypatch.setattr(c, '_free_bytes', lambda: (100 + 300*sum(not p.exists() for p in old))*MIB)
    for expected in (1,2,3,4):
        assert c.reclaim_pressure(now_ms=NOW) == 1
        assert sum(not p.exists() for p in old) == expected
    assert c.reclaim_pressure(now_ms=NOW) == 0 and today.exists()


def test_age_retention_also_preserves_unknown_files(tmp_path):
    root = tmp_path / 'market'
    expired = chunk(root, 20)
    sidecar = expired.parent / 'journal.sqlite'
    sidecar.write_bytes(b'keep')
    c = collector.MicroCollector(root)
    assert c.prune(now_ms=NOW) == 0  # still nonempty directory, not a removed day
    assert not expired.exists() and sidecar.read_bytes() == b'keep'


def test_periodic_reclaim_recovers_before_flushing_new_data(tmp_path, monkeypatch):
    import asyncio
    root = tmp_path / 'market'
    old = chunk(root, 2)
    c = collector.MicroCollector(root)
    c.on_trade('FIXTURE', NOW, 100, 1, True)
    journal = tmp_path / 'paper.json'
    journal.write_bytes(b'keep')
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB if old.exists() else 1536*MIB)
    calls = []
    async def one_iteration(_):
        if calls:
            raise asyncio.CancelledError
        calls.append(True)
    monkeypatch.setattr(collector.asyncio, 'sleep', one_iteration)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(c.run())
    assert not old.exists() and c.pending() == 0 and c.rows_written == 1
    assert len(list(root.rglob('*.parquet'))) == 1
    assert journal.read_bytes() == b'keep'


def test_reclaim_incomplete_keeps_pending_and_current_day_until_real_recovery(tmp_path, monkeypatch):
    import asyncio
    root = tmp_path / 'market'
    old = chunk(root, 1)
    current = chunk(root, 0)
    c = collector.MicroCollector(root)
    c.on_trade('FIXTURE', NOW+1, 100, 1, True)
    externally_freed = False
    monkeypatch.setattr(c, '_free_bytes', lambda: 1600*MIB if externally_freed else 7*MIB if old.exists() else 800*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 1
    asyncio.run(c.flush())
    assert c.pending() == 1 and current.exists() and c.rows_written == 0
    externally_freed = True
    assert c.reclaim_pressure(now_ms=NOW) == 0
    asyncio.run(c.flush())
    assert c.pending() == 0 and current.exists() and c.rows_written == 1


def test_misdated_missing_statistics_and_directory_are_never_reclaimed(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = chunk(root, 2)
    day = old.parent
    ts = NOW - 2*DAY
    misdated = day / f'{ts}_00000000000000000001_misdated.parquet'
    no_stats = day / f'{ts}_00000000000000000001_nostats.parquet'
    directory = day / f'{ts}_00000000000000000001_directory.parquet'
    directory.mkdir()
    def rows(stamp):
        return pa.table({'ts': [stamp], 'px': [1.0], 'qty': [2.0], 'buy': [0.0]})
    pq.write_table(rows(NOW), misdated)
    pq.write_table(rows(ts), no_stats, write_statistics=False)
    c = collector.MicroCollector(root)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 1 and not old.exists()
    assert misdated.exists() and no_stats.exists() and directory.is_dir()


def test_intermediate_symlink_and_unverified_mount_fail_closed(tmp_path, monkeypatch):
    real = tmp_path / 'other' / 'market'
    old = chunk(real, 2)
    symlink = tmp_path / 'alias'
    symlink.symlink_to(real.parent, target_is_directory=True)
    c = collector.MicroCollector(symlink / 'market')
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 0 and old.exists()
    c = collector.MicroCollector(real)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    monkeypatch.setattr(collector.MicroCollector, '_mount_id', staticmethod(lambda fd: None))
    assert c.reclaim_pressure(now_ms=NOW) == 0 and old.exists()


def test_observed_moved_partition_not_deleted(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = chunk(root, 2)
    moved = tmp_path / 'outside-recovery'
    c = collector.MicroCollector(root)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    original = c._unlink_chunk
    def move_first(*args):
        old.parent.rename(moved)
        return original(*args)
    monkeypatch.setattr(c, '_unlink_chunk', move_first)
    assert c.reclaim_pressure(now_ms=NOW) == 0
    assert (moved / old.name).exists()


def test_same_device_different_mount_and_scan_limit_fail_closed(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    first = chunk(root, 2)
    second = chunk(root, 2, suffix='_00000000000000000001_extra')
    third = chunk(root, 2, suffix='_00000000000000000001_more')
    c = collector.MicroCollector(root)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    original = collector.MicroCollector._mount_id
    def different_mount(fd):
        mid = original(fd)
        return mid + 1 if mid is not None and os.readlink(f'/proc/self/fd/{fd}') == str(first.parent) else mid
    monkeypatch.setattr(collector.MicroCollector, '_mount_id', staticmethod(different_mount))
    assert c.reclaim_pressure(now_ms=NOW) == 0
    assert all(p.exists() for p in (first, second, third))
    monkeypatch.setattr(collector.MicroCollector, '_mount_id', staticmethod(original))
    # Two directory entries + three file entries: never delete from a
    # truncated set and pretend it was the oldest complete partition.
    monkeypatch.setattr(collector, '_PRESSURE_MAX_ENTRIES', 4)
    assert c.reclaim_pressure(now_ms=NOW) == 0
    assert all(p.exists() for p in (first, second, third))


def test_startup_deadline_refuses_additional_deletion(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = chunk(root, 3)
    c = collector.MicroCollector(root)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    monkeypatch.setattr(collector.time, 'monotonic', lambda: 10.0)
    assert c.prune(now_ms=NOW, deadline=10.0) == 0
    assert c.reclaim_pressure(now_ms=NOW, deadline=10.0) == 0
    assert old.exists()


def test_oversized_closed_partition_continues_only_after_complete_scan(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = [chunk(root, 3, suffix=f'_00000000000000000001_{i:02d}') for i in range(9)]
    today = chunk(root, 0)
    sidecar = old[0].parent / 'paper.json'
    sidecar.write_bytes(b'keep')
    c = collector.MicroCollector(root)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_ENTRIES', 7)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_FILES', 2)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 0
    assert all(p.exists() for p in old)
    previous = 0
    for _ in range(40):
        count = c.reclaim_pressure(now_ms=NOW)
        assert 0 <= count <= 2
        gone = sum(not p.exists() for p in old)
        assert gone - previous == count
        assert all(not p.exists() for p in old[:gone])
        assert today.exists() and sidecar.read_bytes() == b'keep'
        previous = gone
        if gone == len(old):
            break
    assert previous == len(old), 'closed partition must make bounded progress over repeated passes'


def test_periodic_partial_scan_restarts_if_closed_partition_changes(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = [chunk(root, 3, suffix=f'_00000000000000000001_{i:02d}') for i in range(8)]
    c = collector.MicroCollector(root)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_ENTRIES', 6)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 0
    assert all(p.exists() for p in old)
    new = chunk(root, 3, suffix='_00000000000000000000_earlier')
    assert c.reclaim_pressure(now_ms=NOW) == 0
    assert new.exists() and all(p.exists() for p in old)
    for _ in range(20):
        if c.reclaim_pressure(now_ms=NOW):
            break
    assert not new.exists(), 'new earliest chunk must be seen by restarted complete scan'


def test_periodic_scan_cursor_closed_on_recovery_and_deadline_scan_never_persists(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = [chunk(root, 3, suffix=f'_00000000000000000001_{i:02d}') for i in range(8)]
    c = collector.MicroCollector(root)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_ENTRIES', 6)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 0
    iterator = c._day_scans[True].iterator
    monkeypatch.setattr(c, '_free_bytes', lambda: 1500*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 0
    assert True not in c._day_scans
    with pytest.raises(StopIteration):
        next(iterator)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    assert c.reclaim_pressure(now_ms=NOW, deadline=collector.time.monotonic()+60) == 0
    assert not c._day_scans and all(p.exists() for p in old)


def test_periodic_cancel_closes_incomplete_scan_cursor(tmp_path, monkeypatch):
    import asyncio
    root = tmp_path / 'market'
    old = [chunk(root, 3, suffix=f'_00000000000000000001_{i:02d}') for i in range(8)]
    c = collector.MicroCollector(root)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_ENTRIES', 6)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    monkeypatch.setattr(collector.time, 'time_ns', lambda: NOW*1_000_000)
    captured = []
    calls = 0
    async def one_iteration(_):
        nonlocal calls
        calls += 1
        if calls > 1:
            captured.append(c._day_scans[True].iterator)
            raise asyncio.CancelledError
    monkeypatch.setattr(collector.asyncio, 'sleep', one_iteration)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(c.run())
    assert not c._day_scans and all(p.exists() for p in old)
    with pytest.raises(StopIteration):
        next(captured[0])


def test_completed_continuation_rechecks_day_version_at_unlink(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = [chunk(root, 3, suffix=f'_00000000000000000001_{i:02d}') for i in range(8)]
    c = collector.MicroCollector(root)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_ENTRIES', 6)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    assert c.reclaim_pressure(now_ms=NOW) == 0
    original = c._unlink_chunk
    new = []
    def insert_before_unlink(*args):
        if not new:
            new.append(chunk(root, 3, suffix='_00000000000000000000_earlier'))
        return original(*args)
    monkeypatch.setattr(c, '_unlink_chunk', insert_before_unlink)
    for _ in range(10):
        assert c.reclaim_pressure(now_ms=NOW) == 0
        if new:
            break
    assert new and new[0].exists() and all(p.exists() for p in old)
    monkeypatch.setattr(c, '_unlink_chunk', original)
    for _ in range(10):
        if c.reclaim_pressure(now_ms=NOW):
            break
    assert not new[0].exists() and all(p.exists() for p in old)


def test_oversized_invalid_oldest_candidates_stop_without_bypassing(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    valid = chunk(root, 3, suffix='_00000000000000000002_valid')
    wrong = []
    ts = NOW-3*DAY
    for i in range(8):
        p = valid.parent / f'{ts}_00000000000000000001_{i:02d}.parquet'
        p.write_bytes(b'not a valid parquet file')
        wrong.append(p)
    c = collector.MicroCollector(root)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_ENTRIES', 6)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    for _ in range(20):
        assert c.reclaim_pressure(now_ms=NOW) == 0
    assert valid.exists() and all(p.exists() for p in wrong)
    c._close_cache_scans()


def test_periodic_retains_only_bounded_candidates_and_limits_scanned_entries(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    old = [chunk(root, 3, suffix=f'_00000000000000000001_{i:02d}') for i in range(12)]
    c = collector.MicroCollector(root)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_ENTRIES', 6)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    original = os.scandir
    count = 0
    class Counting:
        def __init__(self, fd):
            self.it = original(fd)
        def __iter__(self): return self
        def __next__(self):
            nonlocal count
            item = next(self.it)
            count += 1
            return item
        def close(self): self.it.close()
        def __enter__(self): return self
        def __exit__(self, *exc): self.close()
    monkeypatch.setattr(collector.os, 'scandir', Counting)
    for _ in range(30):
        count = 0
        removed = c.reclaim_pressure(now_ms=NOW)
        assert count <= 6
        assert all(len(scan.names) <= 6 for scan in c._day_scans.values())
        if removed:
            break
    assert not old[0].exists()
    c._close_cache_scans()


def test_cancel_while_scan_thread_is_active_retires_cursor_and_never_deletes(tmp_path, monkeypatch):
    import asyncio
    import threading
    root = tmp_path / 'market'
    old = [chunk(root, 3, suffix=f'_00000000000000000001_{i:02d}') for i in range(8)]
    c = collector.MicroCollector(root)
    monkeypatch.setattr(collector, '_PRESSURE_MAX_ENTRIES', 6)
    monkeypatch.setattr(c, '_free_bytes', lambda: 7*MIB)
    monkeypatch.setattr(collector.time, 'time_ns', lambda: NOW*1_000_000)
    entered, release = threading.Event(), threading.Event()
    original = os.scandir
    class Paused:
        def __init__(self, fd):
            self.it = original(fd)
        def __iter__(self): return self
        def __next__(self):
            entered.set()
            assert release.wait(3)
            return next(self.it)
        def close(self): self.it.close()
    def scan(fd):
        if isinstance(fd, int) and os.readlink(f'/proc/self/fd/{fd}') == str(old[0].parent):
            return Paused(fd)
        return original(fd)
    monkeypatch.setattr(collector.os, 'scandir', scan)
    async def wait_stop():
        while not c._scan_cancelled.is_set():
            await asyncio.sleep(0)
    async def scenario():
        task = asyncio.create_task(c.run(0))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            iterator = c._day_scans[True].iterator
            task.cancel()
            await asyncio.wait_for(wait_stop(), timeout=3)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not c._day_scans
            with pytest.raises(StopIteration):
                next(iterator)
        finally:
            release.set()
    asyncio.run(scenario())
    assert all(p.exists() for p in old)
