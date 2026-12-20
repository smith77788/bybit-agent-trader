"""Synthetic offline coverage for immutable collector chunks."""
import asyncio

import pytest

from omniquant.ml.collector import MicroCollector, load_micro_frames


@pytest.mark.parametrize("restart,legacy_first", [(False, False), (True, False), (True, True)])
def test_same_timestamp_flushes_keep_all_trade_rows(tmp_path, restart, legacy_first):
    symbol, ts = "XUSDT", 1_700_000_000_000
    collector = MicroCollector(tmp_path)
    collector.on_snapshot(symbol, ts, 99, 102, {})
    collector.on_trade(symbol, ts, 100, 2, False)
    asyncio.run(collector.flush())

    if legacy_first:
        first, = (tmp_path / "trades" / symbol).glob("*/*.parquet")
        first.rename(first.with_name(f"{ts}.parquet"))
    if restart:
        collector = MicroCollector(tmp_path)
    collector.on_trade(symbol, ts, 101, 3, True)
    asyncio.run(collector.flush())

    # Repeated content is still a distinct admission; this change is not deduplication.
    collector.on_trade(symbol, ts, 101, 3, True)
    asyncio.run(collector.flush())

    chunks = sorted((tmp_path / "trades" / symbol).glob("*/*.parquet"))
    assert len(chunks) == 3
    assert all(p.name.startswith(str(ts)) for p in chunks)
    frame = load_micro_frames(tmp_path)[symbol]
    assert frame.trade_ts.tolist() == [ts] * 3
    assert frame.trade_px.tolist() == [100, 101, 101]
    assert frame.trade_buy.tolist() == [False, True, True]
    assert not list(tmp_path.rglob("*.tmp"))


def test_failed_chunk_is_never_visible_and_removes_its_temp(tmp_path, monkeypatch):
    from omniquant.ml import collector as module

    collector = MicroCollector(tmp_path)
    collector.on_trade("XUSDT", 1_700_000_000_000, 100, 2, False)
    asyncio.run(collector.flush())
    (previous,) = tmp_path.rglob("*.parquet")
    original = previous.read_bytes()

    def broken_write(table, path):
        path.write_bytes(b"incomplete")
        raise OSError("synthetic partial Parquet write")

    monkeypatch.setattr(module.pq, "write_table", broken_write)
    collector.on_trade("XUSDT", 1_700_000_000_000, 101, 3, True)
    with pytest.raises(OSError, match="synthetic partial"):
        asyncio.run(collector.flush())

    assert list(tmp_path.rglob("*.parquet")) == [previous]
    assert previous.read_bytes() == original
    assert not list(tmp_path.rglob("*.tmp"))
