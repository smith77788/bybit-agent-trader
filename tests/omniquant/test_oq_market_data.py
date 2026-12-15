from __future__ import annotations

import asyncio
import random

import orjson
import pytest
from aiohttp import web

from omniquant.core.errors import SequenceGapError
from omniquant.core.market_data.multiplexer import WsConnection, backoff_delay
from omniquant.core.market_data.orderbook import BookState, L2Book
from omniquant.core.market_data.rate_limiter import PriorityRateLimiter, TokenBucket
from omniquant.core.market_data.sequence_guard import RestSnapshot, SequenceGuard
from omniquant.core.market_data.time_sync import LatencyTracker, TimeSync

SYM = "BTCUSDT"


def snap(u=100, seq=1000, bids=(("100.0", "1"), ("99.5", "2")), asks=(("100.5", "1"), ("101.0", "3"))):
    return {"topic": f"orderbook.50.{SYM}", "type": "snapshot", "ts": 1,
            "data": {"s": SYM, "b": [list(b) for b in bids], "a": [list(a) for a in asks], "u": u, "seq": seq}}


def delta(u, seq, bids=(), asks=()):
    return {"topic": f"orderbook.50.{SYM}", "type": "delta", "ts": 2,
            "data": {"s": SYM, "b": [list(b) for b in bids], "a": [list(a) for a in asks], "u": u, "seq": seq}}


# ------------------------------------------------------------------ L2 book
def test_book_snapshot_delta_and_simulation():
    b = L2Book("linear", SYM, 50)
    b.apply_message(snap())
    assert b.best_bid() == 100.0 and b.best_ask() == 100.5
    b.apply_message(delta(101, 1001, bids=[("100.2", "0.5")], asks=[("100.5", "0")]))
    assert b.best_bid() == 100.2 and b.best_ask() == 101.0
    est = b.simulate_execution(False, 1.0)        # sell 1: 0.5@100.2 + 0.5@100.0
    assert est.vwap_price == pytest.approx(100.1)
    assert est.slippage_bps == pytest.approx((100.2 - 100.1) / 100.2 * 1e4)
    assert est.available_liquidity == pytest.approx(3.5)
    assert b.imbalance(5) == pytest.approx((3.5 - 3) / 6.5)
    assert b.apply_message(delta(101, 1001)) is False   # duplicate is ignored


def test_book_gap_invalidates_and_blocks_reads():
    b = L2Book("linear", SYM, 50)
    b.apply_message(snap())
    with pytest.raises(SequenceGapError):
        b.apply_message(delta(103, 1003))
    assert b.state is BookState.INVALID
    with pytest.raises(SequenceGapError):
        b.mid()


def test_book_crossed_is_rejected():
    b = L2Book("linear", SYM, 50)
    b.apply_message(snap())
    with pytest.raises(SequenceGapError):
        b.apply_message(delta(101, 1001, bids=[("100.6", "1")]))


def test_restart_snapshot_u1_resets():
    b = L2Book("linear", SYM, 50)
    b.apply_message(snap(u=500))
    msg = snap(u=1, bids=(("50", "1"),), asks=(("51", "1"),))
    msg["type"] = "delta"
    b.apply_message(msg)
    assert b.best_bid() == 50.0 and b.u == 1


# ------------------------------------------------------------------ sequence guard
async def test_gap_locks_pair_and_rest_snapshot_restores():
    fetched = []

    async def fetch(category, symbol, depth):
        fetched.append(symbol)
        await asyncio.sleep(0.01)
        return RestSnapshot([["100.0", "1"]], [["100.5", "1"]], 105, 1005, 3)

    async def resub(category, symbol):
        raise AssertionError("REST path should succeed")

    g = SequenceGuard(fetch, resub)
    events = []
    g.on_lock_change(lambda key, locked, why: events.append((locked, why)))
    g.on_message("linear", snap())
    assert g.is_tradeable("linear", SYM)
    g.on_message("linear", delta(102, 1002))          # gap: 101 missing
    assert not g.is_tradeable("linear", SYM)
    assert "sequence gap" in g.lock_reason("linear", SYM)
    g.on_message("linear", delta(106, 1006, bids=[("100.1", "2")]))   # buffered, contiguous after REST u=105
    await asyncio.sleep(0.05)
    assert fetched == [SYM]
    assert g.is_tradeable("linear", SYM)
    assert g.books[("linear", SYM)].best_bid() == 100.1
    assert events[-1] == (False, "synced") and g.gaps == 1


async def test_non_contiguous_replay_falls_back_to_ws_resubscribe():
    resubs = []

    async def fetch(category, symbol, depth):
        return RestSnapshot([["100.0", "1"]], [["100.5", "1"]], 105, 1005, 3)

    async def resub(category, symbol):
        resubs.append(symbol)

    g = SequenceGuard(fetch, resub)
    g.on_message("linear", snap())
    g.on_message("linear", delta(102, 1002))
    g.on_message("linear", delta(108, 1008))           # REST u=105 → 108 is still a gap
    await asyncio.sleep(0.02)
    assert resubs == [SYM] and not g.is_tradeable("linear", SYM)
    g.on_message("linear", snap(u=200, seq=2000))      # WS answers the resubscription with a snapshot
    assert g.is_tradeable("linear", SYM)


async def test_disconnect_invalidates_books():
    async def fetch(*a):
        raise AssertionError

    async def resub(*a):
        return None

    g = SequenceGuard(fetch, resub)
    g.on_message("linear", snap())
    g.on_disconnect("linear")
    assert not g.is_tradeable("linear", SYM)
    g.on_message("linear", snap())
    assert g.is_tradeable("linear", SYM)


# ------------------------------------------------------------------ rate limiter
async def test_priority_limiter_serves_hedge_before_entries():
    lim = PriorityRateLimiter(TokenBucket(rate_per_s=50, burst=1))
    await lim.acquire(6)                                # drains the bucket
    order = []

    async def req(prio, tag):
        await lim.acquire(prio)
        order.append(tag)

    tasks = [asyncio.create_task(req(6, f"entry{i}")) for i in range(3)]
    await asyncio.sleep(0)
    tasks.append(asyncio.create_task(req(1, "unwind")))
    tasks.append(asyncio.create_task(req(2, "hedge")))
    await asyncio.gather(*tasks)
    assert order[:2] == ["unwind", "hedge"]
    assert order[2:] == ["entry0", "entry1", "entry2"]


def test_token_bucket_refill_and_penalty():
    now = [0.0]
    b = TokenBucket(10, 5, clock=lambda: now[0])
    assert all(b.try_take() for _ in range(5)) and not b.try_take()
    now[0] = 0.25
    assert b.try_take() and b.try_take() and not b.try_take()
    b.penalise(1.0)
    assert b.wait_time() == pytest.approx(1.1)


# ------------------------------------------------------------------ time sync
async def test_time_sync_offset_and_drift_listener():
    clock = [1_000_000.0]

    async def server():
        clock[0] += 40          # 40 ms RTT, server 300 ms ahead at mid-point
        return int(clock[0] - 20 + 300)

    drifts = []
    ts = TimeSync(server, clock_ms=lambda: clock[0])
    ts.on_drift(drifts.append)
    await ts.sample()
    assert ts.offset_ms == pytest.approx(300) and drifts == [pytest.approx(300)]
    assert ts.latency.p95 == pytest.approx(40)


def test_adaptive_timeout_never_below_spec():
    lt = LatencyTracker()
    assert lt.adaptive_timeout_ms(200, 30) == 200
    for v in (20, 25, 30):
        lt.record(v)
    assert lt.adaptive_timeout_ms(200, 30) == 200
    for _ in range(50):
        lt.record(180)
    assert lt.adaptive_timeout_ms(200, 30) == 390


# ------------------------------------------------------------------ websocket reconnect
def test_backoff_has_jitter_and_cap():
    rng = random.Random(1)
    vals = [backoff_delay(10, rng=rng) for _ in range(50)]
    assert max(vals) <= 30.0 and len(set(vals)) > 40


async def test_ws_reconnects_and_replays_subscriptions(aiohttp_server):
    seen_subs: list[list[str]] = []
    conns = [0]

    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        conns[0] += 1
        async for msg in ws:
            data = orjson.loads(msg.data)
            if data.get("op") == "subscribe":
                seen_subs.append(data["args"])
                await ws.send_str(orjson.dumps(snap()).decode())
                if conns[0] == 1:
                    await ws.close()          # drop the first connection right after the snapshot
        return ws

    app = web.Application()
    app.router.add_get("/ws", handler)
    server = await aiohttp_server(app)
    received, drops = [], []
    conn = WsConnection(str(server.make_url("/ws")), "test", received.append,
                        on_disconnect=lambda: drops.append(1), stale_s=5)
    await conn.subscribe([f"orderbook.50.{SYM}"])
    task = asyncio.create_task(conn.run())
    for _ in range(200):
        if conns[0] >= 2 and len(received) >= 2:
            break
        await asyncio.sleep(0.02)
    conn.stop()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert conns[0] >= 2 and drops
    assert seen_subs[0] == seen_subs[1] == [f"orderbook.50.{SYM}"]
