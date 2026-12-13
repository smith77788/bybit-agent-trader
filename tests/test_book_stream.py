import asyncio

from aiohttp import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer
import pytest

from test_terminal import header, terminal_app
from tradebot import book_stream as b


def frame(symbol="BTCUSDT", kind="snapshot", u=4, seq=60, bids=None, asks=None, ts=None):
    return {"topic": f"orderbook.50.{symbol}", "type": kind, "ts": b.now_ms() if ts is None else ts,
            "data": {"s":symbol,"u":u,"seq":seq,
                     "b":[["100","2"],["99","1"]] if bids is None else bids,
                     "a":[["101","3"],["102","1"]] if asks is None else asks}}


def test_reset_deltas_and_non_contiguous_cross_sequence():
    book = b.Book("BTCUSDT")
    with pytest.raises(ValueError):
        book.apply(frame(kind="delta"))
    book.apply(frame())
    book.apply(frame(kind="delta", u=10, seq=192, bids=[["100.0","0"],["99.50","4.0"]],
                     asks=[["101","6"]]))
    assert book.payload()["bids"]==[["99.50","4.0"],["99","1"]]
    assert book.payload()["asks"]==[["101","6"],["102","1"]]
    book.apply(frame(u=1,seq=1,bids=[["98","1"]],asks=[["103","1"]]))
    assert book.payload()["bids"]==[["98","1"]]


@pytest.mark.parametrize("bad",[
    lambda: frame(kind="delta",u=3),
    lambda: frame(kind="delta",u=5,seq=60),
    lambda: frame(bids=[["101", "3"]]),
    lambda: frame(bids=[["100", "NaN"]]),
    lambda: frame(bids=[["100", "1"],["100.00","2"]]),
    lambda: frame(bids=[["100", "1"]] * 101),
    lambda: frame(ts=b.now_ms()-60_000),
])
def test_invalid_packet_cannot_leave_old_levels(bad):
    book = b.Book("BTCUSDT")
    book.apply(frame())
    with pytest.raises(ValueError):
        book.apply(bad())
    assert book.payload() is None


def test_old_feed_is_unavailable_without_committing_invalid_delta(monkeypatch):
    book = b.Book("BTCUSDT")
    book.apply(frame())
    before = b.now_ms()
    monkeypatch.setattr(b, "now_ms", lambda: before + b.FRESH_MS)
    assert book.payload() is None


@pytest.mark.asyncio
async def test_route_auth_scope_shared_feed_and_cleanup(tmp_path):
    calls, cancelled = [], asyncio.Event()
    async def connect(book):
        calls.append(book.symbol)
        try:
            book.apply(frame(book.symbol))
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    app, engine, _ = terminal_app(tmp_path, book_connect=connect)
    async with TestClient(TestServer(app)) as c:
        origin = str(c.make_url("/")).rstrip("/")
        with pytest.raises(WSServerHandshakeError) as e:
            await c.ws_connect("/market-stream",headers={"Origin":"https://example.invalid"})
        assert e.value.status==403
        async def join(init, symbol="BTCUSDT"):
            ws=await c.ws_connect("/market-stream",headers={"Origin":origin})
            await ws.send_json({"init":init,"symbol":symbol})
            return ws
        rejected=await join("not-signature")
        assert (await rejected.receive(timeout=1)).data == 1008
        outsider=await join(header(44)["X-Init-Data"])
        assert (await outsider.receive(timeout=1)).data == 1008
        invalid=await join(header()["X-Init-Data"], "BTCUSD")
        assert (await invalid.receive(timeout=1)).type.name=="CLOSE"
        assert calls==[]
        a=await join(header()["X-Init-Data"])
        z=await join(header(43)["X-Init-Data"])
        for ws in (a,z):
            got=await ws.receive_json(timeout=2)
            if got["type"]=="unavailable": got=await ws.receive_json(timeout=2)
            assert got["symbol"]=="BTCUSDT" and got["bids"][0]==["100","2"]
        assert calls==["BTCUSDT"]
        await a.close()
        assert not cancelled.is_set()
        await z.close()
        await asyncio.wait_for(cancelled.wait(), 2)
        assert not engine.ex.positions()


@pytest.mark.asyncio
async def test_upstream_protocol_on_real_local_websocket(monkeypatch):
    from aiohttp import web
    received = []
    async def fixture(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        received.append(await ws.receive_json(timeout=2))
        await ws.send_json({"op":"subscribe","success":True})
        await ws.send_json(frame())
        await ws.send_json(frame(kind="delta",u=7,seq=700,bids=[["100","0"]],asks=[]))
        await ws.close()
        return ws
    app = web.Application()
    app.router.add_get("/simulated", fixture)
    async with TestServer(app) as test:
        monkeypatch.setattr(b, "URL", str(test.make_url("/simulated")).replace("http:", "ws:", 1))
        book = b.Book("BTCUSDT")
        await asyncio.wait_for(b.upstream(book),3)
        assert received == [{"op":"subscribe","args":["orderbook.50.BTCUSDT"]}]
        assert book.payload()["bids"] == [["99","1"]]
        assert book.seq == 700


@pytest.mark.asyncio
async def test_hub_invalidates_snapshot_when_provider_disconnects():
    finished=asyncio.Event()
    async def upstream_fixture(book):
        book.apply(frame())
        finished.set()
    hub=b.Hub(upstream_fixture)
    book=hub.acquire("BTCUSDT")
    await asyncio.wait_for(finished.wait(),1)
    assert book.payload() is None
    await hub.release("BTCUSDT")
    assert hub.feeds == {}
