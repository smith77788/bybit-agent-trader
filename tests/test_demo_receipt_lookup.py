"""Signed loopback lookup fixture; no trade or external connection."""
import sqlite3

import pytest

from test_terminal import header, terminal_app
from tradebot import webapp
from tradebot import demo_receipt_api
from tradebot import demo_receipts as receipts

URL = "/api/demo/receipt"
TOKEN = "a" * 32


async def build(aiohttp_client, tmp_path, store, mode="paper"):
    app, engine, _ = terminal_app(tmp_path)
    engine.s.mode = mode
    demo_receipt_api.register_lookup(app, store, webapp.UID, mode=lambda: engine.s.mode)
    return await aiohttp_client(app)


async def lookup(client, owner=42, payload=None):
    return await client.post(URL, json={"token": TOKEN} if payload is None else payload,
                             headers=header(owner) if owner is not None else {})


async def test_committed_states_after_reopening_lookup(aiohttp_client, tmp_path):
    path = tmp_path / "manual-demo.sqlite"
    store = receipts.DemoReceipts(path)
    store.claim(42, TOKEN)
    client = await build(aiohttp_client, tmp_path, receipts.DemoReceipts(path))
    unresolved = await lookup(client)
    assert unresolved.status == 200 and unresolved.headers["Cache-Control"] == "private, no-store"
    before = await unresolved.json()
    assert before["state"] == "unresolved" and before["settled_at"] is None and before["price"] is None
    assert store.settle_executed(42, TOKEN, "3123.50")
    after = await (await lookup(client)).json()
    assert after["state"] == "executed" and after["price"] == "3123.50"
    assert after["claimed_at"] == before["claimed_at"] <= after["settled_at"]
    assert await (await lookup(client)).json() == after
    assert store.claim(43, TOKEN) == "claimed"
    assert store.settle_rejected(43, TOKEN)
    assert (await (await lookup(client, 43)).json())["state"] == "rejected"


async def test_no_receipt_for_another_owner_or_client_owner_override(aiohttp_client, tmp_path):
    store = receipts.DemoReceipts(tmp_path / "manual-demo.sqlite")
    store.claim(42, TOKEN)
    client = await build(aiohttp_client, tmp_path, store)
    missing = await lookup(client, 43)
    own_unknown = await lookup(client, 42, {"token": "b" * 32})
    assert missing.status == own_unknown.status == 200
    assert await missing.json() == await own_unknown.json() == {"state": "not_recorded"}
    for owner in (None, 999):
        assert (await lookup(client, owner)).status == 403
    for payload in ({"token": TOKEN, "owner": 42}, {"token": "short"}, [TOKEN]):
        invalid = await lookup(client, 43, payload)
        assert invalid.status == 400 and invalid.headers["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize("mode", ["live", "testnet", "unknown"])
async def test_not_accessible_outside_paper(aiohttp_client, tmp_path, mode):
    class Forbidden:
        def read(self, *_args):
            pytest.fail("non-paper touched the receipt store")

    client = await build(aiohttp_client, tmp_path, Forbidden(), mode)
    assert (await lookup(client)).status == 409


async def test_storage_error_neither_creates_database_nor_claims_not_recorded(aiohttp_client, tmp_path):
    path = tmp_path / "manual-demo.sqlite"
    store = receipts.DemoReceipts(path)
    path.unlink()
    client = await build(aiohttp_client, tmp_path, store)
    response = await lookup(client)
    assert response.status == 503
    assert await response.json() == {"error": "Журнал демо-заявок временно недоступен"}
    assert response.headers["Cache-Control"] == "private, no-store"
    assert not path.exists()
    with pytest.raises(sqlite3.OperationalError):
        store.read(42, TOKEN)
    assert not path.exists()


async def test_lookup_does_not_see_uncommitted_settlement(aiohttp_client, tmp_path):
    from contextlib import closing

    store = receipts.DemoReceipts(tmp_path / "manual-demo.sqlite")
    store.claim(42, TOKEN)
    client = await build(aiohttp_client, tmp_path, store)
    with closing(sqlite3.connect(store.path)) as writer:
        writer.execute("UPDATE manual_demo_receipts SET state='rejected', settled_at=claimed_at")
        assert (await (await lookup(client)).json())["state"] == "unresolved"
        writer.commit()
    assert (await (await lookup(client)).json())["state"] == "rejected"


async def test_route_not_registered_in_normal_app(aiohttp_client, tmp_path):
    app, _, _ = terminal_app(tmp_path)
    client = await aiohttp_client(app)
    assert (await lookup(client)).status == 404
