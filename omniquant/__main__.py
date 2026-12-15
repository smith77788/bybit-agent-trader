"""Command line: ``python -m omniquant <command>``.

run [--observe]          start the engine (trade mode needs keys; mainnet also OQ_LIVE_CONFIRM)
status                   print persisted state (lock, open cycles, models, recent risk events) as JSON
unlock --operator NAME   clear SYSTEM_LOCKED after a review
kill [--reason TEXT]     ask the running engine to flatten everything (kill file, picked up within 1 s)
backfill                 fetch market history (funding, basis, OI, ranges) into Parquet
train                    run one retraining cycle now (walk-forward + promotion gates)
"""
from __future__ import annotations

import argparse
import dataclasses
import asyncio
import signal
import sys
from typing import Any

import orjson

from .app import Engine, Mode, run_engine
from .config import Settings
from .core.types import Category
from .execution.store import Store
from .ops import logging as oqlog
from .risk.killswitch import LOCK_KEY, unlock_system
from .risk.state import TradingState


def _install_uvloop() -> None:
    if sys.platform != "win32":
        try:
            import uvloop
        except ImportError:
            return
        uvloop.install()


async def _status(s: Settings) -> dict[str, Any]:
    store = await Store(s.db_path).open()
    try:
        return {
            "lock": await store.get_state(LOCK_KEY, {"locked": False}),
            "risk_hwm": await store.get_state("risk_hwm", {}),
            "risk_level": await store.get_state("risk_level", 0),
            "open_cycles": [{"id": c.cycle_id, "strategy": c.strategy, "state": c.state.value}
                            for c in await store.open_cycles()],
            "models": {n: (await store.active_model(n) or {}).get("version", "heuristic")
                       for n in ("funding_persistence", "fill_probability", "adverse_selection")},
            "risk_events": await store.recent_risk_events(10),
        }
    finally:
        await store.close()


async def _unlock(s: Settings, operator: str) -> None:
    store = await Store(s.db_path).open()
    try:
        await unlock_system(store, TradingState(locked=True), operator)
    finally:
        await store.close()


async def _backfill_or_train(s: Settings, train: bool) -> list[Any]:
    eng = Engine(s, Mode.OBSERVE)
    await eng._build()
    try:
        await eng.refresh_instruments()
        for t in await eng.gw.tickers(Category.LINEAR):
            eng.ctx.tickers[(Category.LINEAR, t.symbol)] = t
        await eng.history.refresh(eng.gw, eng._history_universe(), days=365, max_pages=40)
        if not train:
            return [f"{sym}: {len(ser.fund_rate)} settlements" for sym, ser in eng.history.series.items()]
        await eng.models.load_active()
        return [dataclasses.asdict(r) for r in await eng.trainer.run_once()]
    finally:
        await eng.stop()


async def _run(s: Settings, mode: Mode) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:      # Windows
            pass
    await run_engine(s, mode, stop)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="omniquant")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--observe", action="store_true", help="scan only, never send orders")
    sub.add_parser("status")
    u = sub.add_parser("unlock")
    u.add_argument("--operator", required=True)
    k = sub.add_parser("kill")
    k.add_argument("--reason", default="operator CLI")
    sub.add_parser("backfill")
    sub.add_parser("train")
    args = p.parse_args(argv)

    s = Settings()
    oqlog.configure(s.log_level)
    if args.cmd == "run":
        _install_uvloop()
        asyncio.run(_run(s, Mode.OBSERVE if args.observe else Mode.TRADE))
    elif args.cmd == "status":
        print(orjson.dumps(asyncio.run(_status(s)), option=orjson.OPT_INDENT_2, default=str).decode())
    elif args.cmd == "unlock":
        asyncio.run(_unlock(s, args.operator))
        print("SYSTEM_LOCKED cleared")
    elif args.cmd == "kill":
        s.kill_file.parent.mkdir(parents=True, exist_ok=True)
        s.kill_file.write_text(args.reason, encoding="utf-8")
        print(f"kill requested via {s.kill_file}")
    elif args.cmd in ("backfill", "train"):
        out = asyncio.run(_backfill_or_train(s, args.cmd == "train"))
        print(orjson.dumps(out, option=orjson.OPT_INDENT_2, default=str).decode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
