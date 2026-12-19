"""Collection admission is limited independently of the history decoder."""
import asyncio
from threading import Event

import pyarrow.parquet as pq
import pytest

from omniquant.ml import collector

TS = 1797638400000


@pytest.mark.parametrize("kind", ["micro", "trade"])
def test_unrepresentable_timestamp_does_not_kill_next_flush(tmp_path, kind):
    c = collector.MicroCollector(tmp_path)
    add = (lambda ts: c.on_snapshot("FIXTURE", ts, 1, 2, {})) if kind == "micro" else (
        lambda ts: c.on_trade("FIXTURE", ts, 1, 2, True))
    add(10**15)
    add(TS)
    asyncio.run(c.flush())
    files = list(tmp_path.rglob("*.parquet"))
    assert len(files) == 1
    assert pq.read_table(files[0]).column("ts").to_pylist() == [TS]


def test_stalled_flush_keeps_active_buffer_bounded_and_reports_drops(tmp_path, monkeypatch):
    c = collector.MicroCollector(tmp_path)
    async def scenario():
        started, release = Event(), Event()
        real_write = c._write_all

        def blocked(*args):
            started.set()
            assert release.wait(3)
            real_write(*args)

        monkeypatch.setattr(c, "_write_all", blocked)
        monkeypatch.setattr(collector, "_MAX_PENDING_TRADES", 2, raising=False)
        monkeypatch.setattr(collector, "_MAX_PENDING_MICRO", 1, raising=False)
        c.on_trade("FIXTURE", TS, 1, 1, True)
        work = asyncio.create_task(c.flush())
        try:
            assert await asyncio.to_thread(started.wait, 3)
            for i in range(5):
                c.on_trade("FIXTURE", TS + i, 1, 1, True)
                c.on_snapshot("FIXTURE", TS + 500 + 300 * i, 1, 2, {})
            assert c.pending() == 3
            assert c.dropped_trades == 3
            assert c.dropped_micro == 4
        finally:
            release.set()
            await work
        await c.flush()
        assert c.pending() == 0
        assert c.rows_written == 4

    asyncio.run(scenario())
    # Counts are the stable operational signal; logging is independently useful.
    assert c.dropped_micro == 4
    assert c.dropped_trades == 3
