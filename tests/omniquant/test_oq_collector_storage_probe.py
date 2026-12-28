"""Aggregate probe receipts: no real disk writes, scans, providers, or payloads."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from omniquant.ml import collector

MIB = 1024 * 1024
NOW = 1_800_000_000_000
EVENT = "collector_storage_probe"


def _fixture(tmp_path, monkeypatch, values, *, reclaiming=False, fail_log=False):
    root = tmp_path / "not-created"
    c = collector.MicroCollector(root)
    c._reclaiming = reclaiming
    clock = [0.0]
    probes, records, attempts, prunes = [], [], [], []
    remaining = iter(values)

    def free():
        value = next(remaining)
        probes.append(value)
        return value

    def info(event, **fields):
        attempts.append(event)
        if fail_log:
            raise RuntimeError("synthetic logging failure")
        records.append((event, fields))

    def prune(cutoff, *, pressure, deadline):
        prunes.append((pressure, deadline))
        return 1, 0

    monkeypatch.setattr(c, "_free_bytes", free)
    monkeypatch.setattr(c, "_close_cache_scans", lambda *args: None)
    monkeypatch.setattr(c, "_prune_cache", prune)
    monkeypatch.setattr(collector.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(collector, "log", SimpleNamespace(info=info, warning=lambda *a, **k: None))
    return c, clock, probes, records, attempts, prunes


@pytest.mark.parametrize("before,after,reclaiming,pressure_state,removed", [
    (None, None, False, "unknown", 0),
    (None, None, True, "unknown", 0),
    (768*MIB, None, False, "not_started", 0),
    (900*MIB, None, False, "not_started", 0),
    (1024*MIB, None, True, "target_observed", 0),
    (767*MIB, 700*MIB, False, "below_start", 1),
    (900*MIB, 1024*MIB, True, "active", 1),
])
def test_probe_reports_only_first_observed_aggregate_without_extra_stat(
    tmp_path, monkeypatch, before, after, reclaiming, pressure_state, removed
):
    values = [before, after] if removed else [before]
    c, _, probes, records, attempts, prunes = _fixture(
        tmp_path, monkeypatch, values, reclaiming=reclaiming
    )
    assert c.reclaim_pressure(now_ms=NOW) == removed
    assert probes == values
    assert attempts == [EVENT]
    assert records == [(EVENT, {
        "free_bytes": before,
        "pressure_state": pressure_state,
        "pressure_start_bytes": 768*MIB,
        "pressure_target_bytes": 1024*MIB,
        "write_reserve_bytes": 512*MIB,
    })]
    assert prunes == ([(True, None)] if removed else [])
    assert not c.root.exists()


def test_probe_heartbeat_uses_monotonic_five_minute_throttle(tmp_path, monkeypatch):
    values = [None, 900*MIB, 1024*MIB, 1100*MIB]
    c, clock, probes, records, attempts, prunes = _fixture(tmp_path, monkeypatch, values)
    for now in (0, 1, 299.99, 300):
        clock[0] = now
        assert c.reclaim_pressure(now_ms=NOW) == 0
    assert probes == values and prunes == []
    assert attempts == [EVENT, EVENT]
    assert [fields["free_bytes"] for _, fields in records] == [None, 1100*MIB]
    assert not c.root.exists()


def test_probe_log_failure_cannot_change_cleanup_admission_or_busy_loop(tmp_path, monkeypatch):
    values = [700*MIB, 710*MIB, 720*MIB, 730*MIB, 740*MIB, 1024*MIB]
    c, clock, probes, records, attempts, prunes = _fixture(
        tmp_path, monkeypatch, values, fail_log=True
    )
    for now in (0, 1, 300):
        clock[0] = now
        assert c.reclaim_pressure(now_ms=NOW, deadline=800) == 1
    assert attempts == [EVENT, EVENT] and records == []
    assert probes == values and prunes == [(True, 800)]*3
    assert not c._reclaiming
    assert not c.root.exists()


def test_periodic_actual_collector_entrypoint_observes_probe_between_existing_steps(
    tmp_path, monkeypatch
):
    c = collector.MicroCollector(tmp_path / "not-created")
    steps, records = [], []
    sleeps = 0

    async def once(_):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            raise asyncio.CancelledError

    def prune():
        steps.append("prune")

    def free():
        steps.append("probe")
        return None

    async def flush():
        steps.append("flush")

    monkeypatch.setattr(collector.asyncio, "sleep", once)
    monkeypatch.setattr(c, "prune", prune)
    monkeypatch.setattr(c, "_free_bytes", free)
    monkeypatch.setattr(c, "_close_cache_scans", lambda *args: None)
    monkeypatch.setattr(c, "flush", flush)
    monkeypatch.setattr(collector, "log", SimpleNamespace(
        info=lambda event, **fields: records.append((event, fields)),
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
    ))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(c.run())
    assert steps == ["prune", "probe", "flush"]
    assert [event for event, _ in records] == [EVENT]
    assert records[0][1]["free_bytes"] is None
    assert not c.root.exists()
