"""Synthetic entrypoint test: public cache release precedes opening account stores."""
import runpy
import sys
import types
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from omniquant.ml import collector
from tradebot.startup_storage import recover_paper_storage


def old_chunk(root):
    ts = int(time.time()*1000) - 2*86_400_000
    p = root / 'trades' / 'FIXTURE' / collector._day(ts) / f'{ts}.parquet'
    p.parent.mkdir(parents=True)
    pq.write_table(pa.table({'ts': [ts], 'px': [1.0], 'qty': [2.0], 'buy': [0.0]}), p)
    return p


def test_real_module_entrypoint_reclaims_before_starting_paper(tmp_path, monkeypatch):
    market = tmp_path / 'omniquant' / 'market'
    chunk = old_chunk(market)
    state = tmp_path / 'journal.sqlite'
    state.write_bytes(b'keep state')
    monkeypatch.setenv('TRADING_MODE', 'paper')
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setattr(collector.MicroCollector, '_free_bytes', lambda self: 7*1024**2 if chunk.exists() else 1536*1024**2)
    fake = types.ModuleType('tradebot.bot')
    called = []
    def main():
        called.append(True)
        assert not chunk.exists() and state.read_bytes() == b'keep state'
    fake.main = main
    monkeypatch.setitem(sys.modules, 'tradebot.bot', fake)
    runpy.run_module('tradebot', run_name='__main__')
    assert called == [True]


@pytest.mark.parametrize('mode', ['live', 'testnet', '', 'invalid'])
def test_startup_reclaim_never_runs_for_unconfirmed_paper(tmp_path, monkeypatch, mode):
    chunk = old_chunk(tmp_path / 'omniquant' / 'market')
    monkeypatch.setenv('TRADING_MODE', mode)
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setattr(collector.MicroCollector, '_free_bytes', lambda self: 7*1024**2)
    recover_paper_storage()
    assert chunk.exists()


def test_does_not_create_volume_tree_when_missing(tmp_path, monkeypatch):
    monkeypatch.setenv('TRADING_MODE', 'paper')
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'missing'))
    recover_paper_storage()
    assert not (tmp_path / 'missing').exists()
