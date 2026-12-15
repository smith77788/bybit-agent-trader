"""Persistent state: SQLite in WAL mode via aiosqlite.

Write discipline that makes crash recovery possible:
  * an order row (status ``PendingSubmit``) is committed *before* the order is sent;
  * a cycle transition and its legs are committed in one transaction, guarded by ``state`` and ``version``
    (optimistic concurrency) so two tasks can never both advance the same cycle;
  * fills are keyed by the exchange execution id and inserted idempotently.
``synchronous=FULL`` makes every commit durable against process kill and power loss.
"""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import aiosqlite
import orjson

from ..core.types import Category, Fill, OrderRequest, OrderState, OrderStatus, Purpose, Side
from .state_machine import Cycle, CycleState, Leg, check

SCHEMA = """
create table if not exists arbitrage_cycles(
  cycle_id text primary key, strategy text not null, trace_id text not null, state text not null,
  legs text not null, entry_ev_bps real not null default 0, model_version text not null default '',
  opened_ms integer not null, updated_ms integer not null, closed_ms integer not null default 0,
  realized_pnl text not null default '0', version integer not null default 0, meta text not null default '{}');
create index if not exists cycles_open on arbitrage_cycles(state) where state != 'CLOSED';
create table if not exists cycle_transitions(
  id integer primary key, cycle_id text not null references arbitrage_cycles(cycle_id),
  from_state text not null, to_state text not null, reason text not null, ts_ms integer not null);
create table if not exists orders_ledger(
  client_order_id text primary key, cycle_id text not null, leg integer not null, attempt integer not null,
  purpose text not null, category text not null, symbol text not null, side text not null, type text not null,
  price text, qty text not null, filled_qty text not null default '0', avg_price text not null default '0',
  fee text not null default '0', fee_ccy text not null default '', status text not null,
  exchange_order_id text not null default '', reject_reason text not null default '',
  created_ms integer not null, updated_ms integer not null);
create index if not exists orders_cycle on orders_ledger(cycle_id);
create index if not exists orders_live on orders_ledger(status);
create table if not exists fills(
  exec_id text primary key, client_order_id text not null, cycle_id text not null, category text not null,
  symbol text not null, side text not null, price text not null, qty text not null, fee text not null,
  fee_ccy text not null, is_maker integer not null, ts_ms integer not null);
create index if not exists fills_order on fills(client_order_id);
create table if not exists funding_payments(
  id integer primary key, cycle_id text not null, symbol text not null, rate text not null,
  position_qty text not null, amount text not null, ts_ms integer not null, unique(cycle_id, symbol, ts_ms));
create table if not exists equity_snapshots(
  ts_ms integer primary key, equity text not null, available text not null, mmr text not null,
  imr text not null, net_delta_usdt text not null, day_peak text not null);
create table if not exists system_state(key text primary key, value text not null, updated_ms integer not null);
create table if not exists instruments(
  category text not null, symbol text not null, data text not null, updated_ms integer not null,
  primary key(category, symbol));
create table if not exists risk_events(
  id integer primary key, ts_ms integer not null, kind text not null, severity text not null, payload text not null);
create table if not exists reconciliation_runs(
  id integer primary key, ts_ms integer not null, local text not null, exchange text not null,
  diff_usdt text not null, action text not null);
create table if not exists models(
  name text not null, version text not null, trained_ms integer not null, metrics text not null,
  path text not null, active integer not null default 0, primary key(name, version));
create table if not exists strategy_outcomes(
  id integer primary key, strategy text not null, regime text not null, pnl_bps real not null,
  ts_ms integer not null);
"""

LIVE_STATUSES = (OrderStatus.PENDING_SUBMIT.value, OrderStatus.NEW.value, OrderStatus.PARTIALLY_FILLED.value,
                 OrderStatus.UNKNOWN.value)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class ConcurrentModification(RuntimeError):
    pass


def _dumps(v: Any) -> str:
    return orjson.dumps(v, default=str).decode()


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()     # one connection: transactions must not interleave

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("store is not open")
        return self._db

    async def open(self) -> Store:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path, isolation_level=None)
        await self._db.execute("pragma journal_mode=WAL")
        await self._db.execute("pragma synchronous=FULL")
        await self._db.execute("pragma foreign_keys=ON")
        await self._db.execute("pragma busy_timeout=5000")
        await self._db.executescript(SCHEMA)
        return self

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def _tx(self, statements: list[tuple[str, tuple[Any, ...]]], *, guard_first: bool = False) -> list[int]:
        """Run statements in one IMMEDIATE transaction; returns rowcounts.

        With ``guard_first`` the transaction is rolled back (and :class:`ConcurrentModification` raised) unless
        the first statement changed exactly one row.
        """
        counts: list[int] = []
        async with self._write_lock:
            await self.db.execute("begin immediate")
            try:
                for i, (sql, args) in enumerate(statements):
                    cur = await self.db.execute(sql, args)
                    counts.append(cur.rowcount)
                    if guard_first and i == 0 and cur.rowcount != 1:
                        raise ConcurrentModification("state/version changed concurrently")
                await self.db.execute("commit")
            except BaseException:
                await self.db.execute("rollback")
                raise
        return counts

    # ------------------------------------------------------------------ cycles
    async def create_cycle(self, c: Cycle) -> None:
        ts = now_ms()
        c.opened_ms = c.updated_ms = ts
        await self._tx([(
            "insert into arbitrage_cycles(cycle_id,strategy,trace_id,state,legs,entry_ev_bps,model_version,"
            "opened_ms,updated_ms,version,meta) values(?,?,?,?,?,?,?,?,?,0,?)",
            (c.cycle_id, c.strategy, c.trace_id, c.state.value, _dumps([lg.to_json() for lg in c.legs]),
             c.entry_ev_bps, c.model_version, ts, ts, _dumps(c.meta)))])

    async def transition(self, c: Cycle, dst: CycleState, reason: str) -> None:
        """Advance ``c`` to ``dst`` persisting its current legs; fails if another writer moved it first."""
        check(c.state, dst)
        ts = now_ms()
        closed = ts if dst is CycleState.CLOSED else c.closed_ms
        await self._tx([
            ("update arbitrage_cycles set state=?, legs=?, updated_ms=?, closed_ms=?, realized_pnl=?, meta=?,"
             " version=version+1 where cycle_id=? and state=? and version=?",
             (dst.value, _dumps([lg.to_json() for lg in c.legs]), ts, closed, str(c.realized_pnl), _dumps(c.meta),
              c.cycle_id, c.state.value, c.version)),
            ("insert into cycle_transitions(cycle_id,from_state,to_state,reason,ts_ms) values(?,?,?,?,?)",
             (c.cycle_id, c.state.value, dst.value, reason, ts)),
        ], guard_first=True)
        c.state, c.updated_ms, c.closed_ms, c.version = dst, ts, closed, c.version + 1

    async def save_legs(self, c: Cycle) -> None:
        await self._tx([(
            "update arbitrage_cycles set legs=?, meta=?, realized_pnl=?, updated_ms=?, version=version+1"
            " where cycle_id=? and version=?",
            (_dumps([lg.to_json() for lg in c.legs]), _dumps(c.meta), str(c.realized_pnl), now_ms(), c.cycle_id,
             c.version))], guard_first=True)
        c.version += 1

    @staticmethod
    def _cycle(row: aiosqlite.Row | tuple[Any, ...]) -> Cycle:
        (cid, strategy, trace, state, legs, ev, model, opened, updated, closed, pnl, version, meta) = row
        return Cycle(cid, strategy, CycleState(state), [Leg.from_json(x) for x in orjson.loads(legs)], trace, ev,
                     model, opened, updated, closed, Decimal(pnl), version, orjson.loads(meta))

    _CYCLE_COLS = ("cycle_id,strategy,trace_id,state,legs,entry_ev_bps,model_version,opened_ms,updated_ms,"
                   "closed_ms,realized_pnl,version,meta")

    async def get_cycle(self, cycle_id: str) -> Cycle | None:
        cur = await self.db.execute(f"select {self._CYCLE_COLS} from arbitrage_cycles where cycle_id=?", (cycle_id,))
        row = await cur.fetchone()
        return self._cycle(row) if row else None

    async def open_cycles(self) -> list[Cycle]:
        cur = await self.db.execute(
            f"select {self._CYCLE_COLS} from arbitrage_cycles where state != 'CLOSED' order by opened_ms")
        return [self._cycle(r) for r in await cur.fetchall()]

    async def recent_closed(self, limit: int = 50) -> list[Cycle]:
        cur = await self.db.execute(f"select {self._CYCLE_COLS} from arbitrage_cycles where state='CLOSED' "
                                    "order by closed_ms desc limit ?", (limit,))
        return [self._cycle(r) for r in await cur.fetchall()]

    async def transitions(self, cycle_id: str) -> list[tuple[str, str, str]]:
        cur = await self.db.execute("select from_state,to_state,reason from cycle_transitions where cycle_id=? "
                                    "order by id", (cycle_id,))
        return [tuple(r) for r in await cur.fetchall()]  # type: ignore[misc]

    # ------------------------------------------------------------------ orders
    async def record_order(self, req: OrderRequest, cycle_id: str, leg: int, attempt: int) -> None:
        ts = now_ms()
        await self._tx([(
            "insert into orders_ledger(client_order_id,cycle_id,leg,attempt,purpose,category,symbol,side,type,price,"
            "qty,status,created_ms,updated_ms) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (req.client_order_id, cycle_id, leg, attempt, req.purpose.value, req.category.value, req.symbol,
             req.side.value, req.order_type.value, None if req.price is None else str(req.price), str(req.qty),
             OrderStatus.PENDING_SUBMIT.value, ts, ts))])

    async def update_order(self, st: OrderState) -> None:
        await self._tx([(
            "update orders_ledger set status=?, filled_qty=?, avg_price=?, exchange_order_id=?, reject_reason=?,"
            " price=coalesce(?, price), updated_ms=? where client_order_id=?",
            (st.status.value, str(st.filled_qty), str(st.avg_price), st.exchange_order_id, st.reject_reason,
             None if st.price is None else str(st.price), now_ms(), st.client_order_id))])

    async def order_row(self, client_order_id: str) -> dict[str, Any] | None:
        cur = await self.db.execute("select * from orders_ledger where client_order_id=?", (client_order_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        return dict(zip([d[0] for d in cur.description], row))

    async def orders_for_cycle(self, cycle_id: str) -> list[dict[str, Any]]:
        cur = await self.db.execute("select * from orders_ledger where cycle_id=? order by created_ms, attempt",
                                    (cycle_id,))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in await cur.fetchall()]

    async def live_orders(self) -> list[dict[str, Any]]:
        cur = await self.db.execute(
            f"select * from orders_ledger where status in ({','.join('?' * len(LIVE_STATUSES))})", LIVE_STATUSES)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in await cur.fetchall()]

    async def entries_since(self, symbol: str, since_ms: int) -> int:
        cur = await self.db.execute("select count(*) from orders_ledger where symbol=? and purpose=? and created_ms>=?",
                                    (symbol, Purpose.ENTRY.value, since_ms))
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def order_state(row: dict[str, Any]) -> OrderState:
        return OrderState(row["client_order_id"], Category(row["category"]), row["symbol"], Side(row["side"]),
                          Decimal(row["qty"]), OrderStatus(row["status"]), Decimal(row["filled_qty"]),
                          Decimal(row["avg_price"]), row["exchange_order_id"],
                          None if row["price"] is None else Decimal(row["price"]), row["reject_reason"])

    # ------------------------------------------------------------------ fills
    async def record_fill(self, f: Fill, cycle_id: str) -> bool:
        """Insert a fill once; returns ``False`` if this execution id was already recorded."""
        counts = await self._tx([(
            "insert or ignore into fills(exec_id,client_order_id,cycle_id,category,symbol,side,price,qty,fee,fee_ccy,"
            "is_maker,ts_ms) values(?,?,?,?,?,?,?,?,?,?,?,?)",
            (f.exec_id, f.client_order_id, cycle_id, f.category.value, f.symbol, f.side.value, str(f.price),
             str(f.qty), str(f.fee), f.fee_ccy, int(f.is_maker), f.ts_ms))])
        return counts[0] == 1

    async def fills_for_order(self, client_order_id: str) -> list[Fill]:
        cur = await self.db.execute(
            "select exec_id,client_order_id,category,symbol,side,price,qty,fee,fee_ccy,is_maker,ts_ms from fills "
            "where client_order_id=? order by ts_ms", (client_order_id,))
        return [Fill(r[0], r[1], Category(r[2]), r[3], Side(r[4]), Decimal(r[5]), Decimal(r[6]), Decimal(r[7]),
                     r[8], bool(r[9]), r[10]) for r in await cur.fetchall()]

    # ------------------------------------------------------------------ system state & telemetry
    async def get_state(self, key: str, default: Any = None) -> Any:
        cur = await self.db.execute("select value from system_state where key=?", (key,))
        row = await cur.fetchone()
        return orjson.loads(row[0]) if row else default

    async def set_state(self, key: str, value: Any) -> None:
        await self._tx([("insert into system_state(key,value,updated_ms) values(?,?,?) on conflict(key) do update "
                         "set value=excluded.value, updated_ms=excluded.updated_ms", (key, _dumps(value), now_ms()))])

    async def risk_event(self, kind: str, severity: str, payload: dict[str, Any]) -> None:
        await self._tx([("insert into risk_events(ts_ms,kind,severity,payload) values(?,?,?,?)",
                         (now_ms(), kind, severity, _dumps(payload)))])

    async def recent_risk_events(self, limit: int = 20) -> list[dict[str, Any]]:
        cur = await self.db.execute("select ts_ms,kind,severity,payload from risk_events order by id desc limit ?",
                                    (limit,))
        return [{"ts_ms": r[0], "kind": r[1], "severity": r[2], "payload": orjson.loads(r[3])}
                for r in await cur.fetchall()]

    async def equity_snapshot(self, ts: int, equity: Decimal, available: Decimal, mmr: Decimal, imr: Decimal,
                              net_delta_usdt: Decimal, day_peak: Decimal) -> None:
        await self._tx([("insert or replace into equity_snapshots values(?,?,?,?,?,?,?)",
                         (ts, str(equity), str(available), str(mmr), str(imr), str(net_delta_usdt), str(day_peak)))])

    async def funding_payment(self, cycle_id: str, symbol: str, rate: Decimal, qty: Decimal, amount: Decimal,
                              ts: int) -> bool:
        counts = await self._tx([("insert or ignore into funding_payments(cycle_id,symbol,rate,position_qty,amount,"
                                  "ts_ms) values(?,?,?,?,?,?)", (cycle_id, symbol, str(rate), str(qty), str(amount), ts))])
        return counts[0] == 1

    async def funding_total(self, cycle_id: str) -> Decimal:
        cur = await self.db.execute("select amount from funding_payments where cycle_id=?", (cycle_id,))
        return sum((Decimal(r[0]) for r in await cur.fetchall()), Decimal(0))

    async def reconciliation(self, local: dict[str, Any], exchange: dict[str, Any], diff: Decimal, action: str) -> None:
        await self._tx([("insert into reconciliation_runs(ts_ms,local,exchange,diff_usdt,action) values(?,?,?,?,?)",
                         (now_ms(), _dumps(local), _dumps(exchange), str(diff), action))])

    async def strategy_outcome(self, strategy: str, regime: str, pnl_bps: float) -> None:
        await self._tx([("insert into strategy_outcomes(strategy,regime,pnl_bps,ts_ms) values(?,?,?,?)",
                         (strategy, regime, pnl_bps, now_ms()))])

    async def strategy_outcomes(self, since_ms: int = 0) -> list[tuple[str, str, float, int]]:
        cur = await self.db.execute("select strategy,regime,pnl_bps,ts_ms from strategy_outcomes where ts_ms>=? "
                                    "order by id", (since_ms,))
        return [(r[0], r[1], float(r[2]), int(r[3])) for r in await cur.fetchall()]

    async def register_model(self, name: str, version: str, metrics: dict[str, Any], path: str, active: bool) -> None:
        stmts: list[tuple[str, tuple[Any, ...]]] = []
        if active:
            stmts.append(("update models set active=0 where name=?", (name,)))
        stmts.append(("insert or replace into models(name,version,trained_ms,metrics,path,active) values(?,?,?,?,?,?)",
                      (name, version, now_ms(), _dumps(metrics), path, int(active))))
        await self._tx(stmts)

    async def deactivate_model(self, name: str, reason: str) -> None:
        await self._tx([("update models set active=0 where name=? and active=1", (name,)),
                        ("insert into risk_events(ts_ms,kind,severity,payload) values(?,?,?,?)",
                         (now_ms(), "model_rollback", "warning", _dumps({"model": name, "reason": reason})))])

    async def model_history(self, name: str, limit: int = 10) -> list[dict[str, Any]]:
        cur = await self.db.execute("select version,metrics,path,trained_ms,active from models where name=? "
                                    "order by trained_ms desc limit ?", (name, limit))
        return [{"version": r[0], "metrics": orjson.loads(r[1]), "path": r[2], "trained_ms": r[3],
                 "active": bool(r[4])} for r in await cur.fetchall()]

    async def active_model(self, name: str) -> dict[str, Any] | None:
        cur = await self.db.execute("select version,metrics,path,trained_ms from models where name=? and active=1",
                                    (name,))
        r = await cur.fetchone()
        return None if r is None else {"version": r[0], "metrics": orjson.loads(r[1]), "path": r[2], "trained_ms": r[3]}

    async def save_instrument(self, category: str, symbol: str, data: dict[str, Any]) -> None:
        await self._tx([("insert or replace into instruments values(?,?,?,?)",
                         (category, symbol, _dumps(data), now_ms()))])
