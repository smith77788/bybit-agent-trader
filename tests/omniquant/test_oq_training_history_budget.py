"""Self-learning admission using local Parquet only. No broker or market calls."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from omniquant.ml import collector, trainer
from omniquant.ml.registry import ADVERSE_MODEL, FILL_MODEL, FUNDING_MODEL

TS = 1797638400000


def _write(root: Path, kind: str, symbol: str, filename: str, times: list[int]) -> Path:
    p = root / kind / symbol / collector._day(TS) / (filename + ".parquet")
    p.parent.mkdir(parents=True, exist_ok=True)
    cols = collector.MICRO_COLS if kind == "micro" else collector.TRADE_COLS
    pq.write_table(pa.table({c: pa.array(times, type=pa.int64()) if c == "ts" else
                             pa.array([float(i + 1) for i in range(len(times))], type=pa.float64()) for c in cols}), p)
    return p


def _no_rows(*_a, **_kw):
    pytest.fail("oversized history must be refused before any row data is decoded")


@pytest.mark.parametrize("limit", ["_HISTORY_MAX_ROWS", "_HISTORY_MAX_BYTES", "_HISTORY_MAX_FILES",
                                   "_HISTORY_MAX_ENTRIES", "_HISTORY_MAX_FOOTER_BYTES", "_MAX_FILE_FOOTER_BYTES"])
def test_entire_train_window_is_admitted_before_any_decode(tmp_path, monkeypatch, limit):
    _write(tmp_path, "micro", "AAA", "1", [TS])
    _write(tmp_path, "trades", "AAA", "2", [TS])
    _write(tmp_path, "micro", "ZZZ", "3", [TS])
    monkeypatch.setattr(collector, limit, 2, raising=False)
    monkeypatch.setattr(pq, "read_table", _no_rows)
    monkeypatch.setattr(pq.ParquetFile, "read", _no_rows)
    with pytest.raises(RuntimeError, match="limit"):
        # The old *output* cap below cannot protect the decoder.
        collector.load_micro_frames(tmp_path, TS, max_rows_per_symbol=1)


def test_small_history_retains_original_sort_cutoff_and_trade_join(tmp_path):
    _write(tmp_path, "micro", "AAA", "1", [TS + 10, TS + 1])
    _write(tmp_path, "micro", "AAA", "2", [TS + 5, TS])
    _write(tmp_path, "trades", "AAA", "1", [TS + 5, TS + 1, TS + 11])
    f = collector.load_micro_frames(tmp_path, TS + 1, max_rows_per_symbol=2)["AAA"]
    np.testing.assert_array_equal(f.ts, [TS + 5, TS + 10])
    np.testing.assert_array_equal(f.trade_ts, [TS + 5, TS + 11])
    np.testing.assert_array_equal(f.trade_px, [1.0, 3.0])


def test_file_changed_after_admission_is_not_decoded(tmp_path, monkeypatch):
    target = _write(tmp_path, "micro", "AAA", "1", [TS])
    replacement = _write(tmp_path, "micro", "ZZZ", "2", [TS, TS + 1])
    original = collector._admit_history

    def change(*a):
        window = original(*a)
        replacement.replace(target)
        return window

    monkeypatch.setattr(collector, "_admit_history", change)
    monkeypatch.setattr(pq.ParquetFile, "read", _no_rows)
    with pytest.raises(RuntimeError, match="changed"):
        collector.load_micro_frames(tmp_path, TS)


@pytest.mark.parametrize("funding_status", ["skipped", "rejected"])
def test_trainer_preserves_other_work_and_skips_micro_models(tmp_path, monkeypatch, funding_status):
    _write(tmp_path, "micro", "AAA", "1", [TS, TS + 1])
    monkeypatch.setattr(collector, "_HISTORY_MAX_ROWS", 1)
    monkeypatch.setattr(pq.ParquetFile, "read", _no_rows)
    settings = SimpleNamespace(data_dir=tmp_path, funding_min_cycles_k=3, retrain_interval_h=24)
    store = SimpleNamespace(set_state=AsyncMock())
    registry = SimpleNamespace(history=SimpleNamespace(series={}))
    t = trainer.Trainer(settings, store, registry, clock_ms=lambda: TS)
    t._train = AsyncMock(return_value=trainer.TrainOutcome(FUNDING_MODEL, funding_status, "synthetic outcome"))
    out = asyncio.run(t.run_once())
    assert t._train.await_count == 1
    assert [r.model for r in out] == [FUNDING_MODEL, FILL_MODEL, ADVERSE_MODEL]
    assert [(r.status, r.reason) for r in out[1:]] == [
        ("skipped", "microstructure history limit: rows"),
        ("skipped", "microstructure history limit: rows"),
    ]
    expected = TS - 23 * 3_600_000 if funding_status == "skipped" else TS
    assert store.set_state.await_args.args == (trainer.LAST_TRAIN_KEY, expected)
