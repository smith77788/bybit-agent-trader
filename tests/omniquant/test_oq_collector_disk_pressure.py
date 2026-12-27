"""Public market recording must leave room for critical state, not erase it."""
import asyncio
from collections import namedtuple
import errno

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from omniquant.ml import collector

Usage = namedtuple('Usage', 'total used free')
TS = 1_797_638_400_000


def test_low_space_keeps_pending_and_recovers_without_touching_journal(tmp_path, monkeypatch):
    root = tmp_path / 'market'
    root.mkdir()
    journal = tmp_path / 'journal.sqlite'
    journal.write_bytes(b'synthetic durable state')
    c = collector.MicroCollector(root)
    c.on_trade('FIXTURE', TS, 100, 1, True)
    free = 7 * 1024 * 1024
    monkeypatch.setattr(collector.shutil, 'disk_usage', lambda path: Usage(5_000_000_000, 5_000_000_000-free, free))
    asyncio.run(c.flush())
    assert c.pending() == 1 and c.rows_written == 0
    assert not list(root.rglob('*.parquet'))
    assert journal.read_bytes() == b'synthetic durable state'
    free = 2 * 1024**3
    asyncio.run(c.flush())
    assert c.pending() == 0 and c.rows_written == 1
    assert len(list(root.rglob('*.parquet'))) == 1
    assert journal.read_bytes() == b'synthetic durable state'


def test_disk_probe_failure_does_not_discard_or_write_pending(tmp_path, monkeypatch):
    c = collector.MicroCollector(tmp_path)
    c.on_trade('FIXTURE', TS, 100, 1, True)
    def unavailable(path):
        raise OSError(errno.EIO, 'synthetic disk stat failure')
    monkeypatch.setattr(collector.shutil, 'disk_usage', unavailable)
    asyncio.run(c.flush())
    assert c.pending() == 1 and c.rows_written == 0
    assert not list(tmp_path.rglob('*.parquet'))


def test_existing_retention_runs_even_when_flush_would_fail(tmp_path, monkeypatch):
    c = collector.MicroCollector(tmp_path)
    # Already-expired public collector data; adjacent unrelated state must stay.
    old = tmp_path / 'trades' / 'FIXTURE' / '20000101'
    old.mkdir(parents=True)
    pq.write_table(pa.table({'ts': [946684800000], 'px': [1.0], 'qty': [1.0], 'buy': [1.0]}),
                   old / '946684800000.parquet')
    journal = tmp_path / 'journal.sqlite'
    journal.write_bytes(b'journal')
    calls = []
    async def one_iteration(_):
        if calls:
            raise asyncio.CancelledError
        calls.append(True)
    async def failed():
        raise OSError(errno.ENOSPC, 'synthetic full disk')
    monkeypatch.setattr(collector.asyncio, 'sleep', one_iteration)
    monkeypatch.setattr(c, 'flush', failed)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(c.run())
    assert not old.exists()
    assert journal.read_bytes() == b'journal'


def test_pressure_keeps_existing_buffer_limits_and_does_not_make_directory(tmp_path, monkeypatch):
    root = tmp_path / 'fresh-market'
    c = collector.MicroCollector(root)
    free = 7 * 1024 * 1024
    def usage(path):
        if path == root:
            raise FileNotFoundError(path)
        assert path == tmp_path
        return Usage(5_000_000_000, 5_000_000_000-free, free)
    monkeypatch.setattr(collector.shutil, 'disk_usage', usage)
    monkeypatch.setattr(collector, '_MAX_PENDING_TRADES', 2)
    c.on_trade('FIXTURE', TS, 1, 1, True)
    asyncio.run(c.flush())
    for i in range(1, 5):
        c.on_trade('FIXTURE', TS+i, 1, 1, True)
    asyncio.run(c.flush())
    assert c.pending() == 2 and c.dropped_trades == 3
    assert not root.exists()
    free = 2 * 1024**3
    asyncio.run(c.flush())
    assert c.pending() == 0 and c.rows_written == 2 and c.dropped_trades == 3
    assert root.is_dir()
