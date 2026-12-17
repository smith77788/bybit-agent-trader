"""Read-only desk and optional paid review must never place an order."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_terminal import terminal_app, header
from tradebot.desk import committee, funding


@pytest.fixture
async def client(aiohttp_client, tmp_path):
    app, engine, _ = terminal_app(tmp_path)
    return await aiohttp_client(app), engine


async def test_desk_reads_public_data_only(client, monkeypatch):
    c, engine = client
    monkeypatch.setattr(committee, 'configured', lambda: False)
    assert (await c.get('/api/desk?symbol=BTCUSDT')).status == 403
    r = await c.get('/api/desk?symbol=BTCUSDT', headers=header())
    assert r.status == 200
    d = await r.json()
    assert d['symbol'] == 'BTCUSDT' and not d['review_enabled']
    assert 0 < d['bid_share'] < 1 and d['spread'] > 0
    assert not engine.ex.positions() and not engine.j.count_today('order')


async def test_review_once_and_user_scope(client, monkeypatch):
    c, engine = client
    monkeypatch.setattr(committee, 'configured', lambda: True)
    pending = asyncio.Event()
    entered = asyncio.Event()

    async def respond(data):
        entered.set()
        await pending.wait()
        return {'bull': 'Рост', 'bear': 'Падение', 'invalidation': 'Стоп', 'verdict': 'NO-GO', 'final': 'NO-GO'}

    review = AsyncMock(side_effect=respond)
    monkeypatch.setattr(committee, 'review', review)
    d = await (await c.get('/api/desk?symbol=BTCUSDT', headers=header())).json()
    body = {'ref': d['ref']}
    assert (await c.post('/api/desk/review', json=body, headers=header(43))).status == 400
    first = asyncio.create_task(c.post('/api/desk/review', json=body, headers=header()))
    await asyncio.wait_for(entered.wait(), 2)
    assert (await c.post('/api/desk/review', json=body, headers=header())).status == 400
    pending.set()
    assert (await first).status == 200
    assert (await c.post('/api/desk/review', json=body, headers=header())).status == 400
    assert review.await_count == 1 and not engine.ex.positions()


async def test_funding_failure_and_recovery(client, monkeypatch):
    c, _ = client
    def unavailable(symbol):
        raise funding.Unavailable
    monkeypatch.setattr(funding, 'history', unavailable)
    r = await c.get('/api/funding?symbol=BTCUSDT', headers=header())
    assert r.status == 503 and 'error' in await r.json()
    data = {'symbol': 'BTCUSDT', 'rates': [{'ts': 1, 'rate': -.0001}], 'time': 2}
    monkeypatch.setattr(funding, 'history', lambda s: data)
    assert await (await c.get('/api/funding?symbol=BTCUSDT', headers=header())).json() == data


@pytest.mark.parametrize('payload', [None, [], {'symbol':'BTCUSDT','rates':[None]},
    {'symbol':'ETHUSDT','rates':[{'ts':1,'rate':.01}]},
    {'symbol':'BTCUSDT','rates':[{'ts':1,'rate':True}]},
    {'symbol':'BTCUSDT','rates':[{'ts':2,'rate':.1},{'ts':1,'rate':.1}]}])
def test_funding_rejects_incomplete_snapshots(monkeypatch, payload):
    monkeypatch.setattr(funding.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=json.dumps(payload)))
    with pytest.raises(funding.Unavailable):
        funding.history('BTCUSDT')
