"""Best-effort public-market cache recovery before opening durable Paper stores."""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)


def recover_paper_storage() -> None:
    """Only an explicitly configured Paper service with an existing data path.

    Bounded recovery uses the same validated closed-day cleanup as the collector;
    it never creates paths or reads/mutates account state. It is not a guarantee
    of available space and does not change trading/session admission.
    """
    if os.environ.get('TRADING_MODE', '').strip().lower() != 'paper':
        return
    raw = os.environ.get('DATA_DIR', '')
    if not raw or not Path(raw).is_absolute():
        return
    root = Path(raw) / 'omniquant' / 'market'
    if not root.is_dir():
        return
    try:
        from omniquant.ml.collector import MicroCollector, _PRESSURE_START_BYTES, _PRESSURE_TARGET_BYTES

        collector = MicroCollector(root)
        free = collector._free_bytes()
        if free is None or free >= _PRESSURE_START_BYTES:
            return
        # Before Journal/PaperExchange open their SQLite/JSON sources, give the
        # nonessential cache a bounded chance to release free blocks. At most
        # eight bounded passes and check the wall budget between passes.
        deadline = time.monotonic() + 30.0
        removed = 0
        collector.prune(deadline=deadline)
        for _ in range(8):
            if time.monotonic() >= deadline:
                break
            count = collector.reclaim_pressure(deadline=deadline)
            removed += count
            free = collector._free_bytes()
            if not count or free is None or free >= _PRESSURE_TARGET_BYTES:
                break
        log.warning('Startup market cache recovery: chunks=%s, free_bytes=%s', removed, collector._free_bytes())
    except Exception:
        # The normal startup path must not be advertised as healthy merely
        # because cache recovery was attempted. Never expose raw paths/errors.
        log.warning('Startup market cache recovery was not confirmed')
