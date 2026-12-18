"""Offline tests for manual Paper receipt storage, with disposable SQLite databases."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from tradebot.demo_receipts import DemoReceipts


TOKEN = "x" * 32
OTHER = "y" * 32


def test_read_and_settlement_are_owner_scoped(tmp_path):
    path = tmp_path / "receipts.sqlite"
    a = DemoReceipts(path)
    assert a.read(701, TOKEN) is None
    assert a.claim(701, TOKEN) == "claimed"
    assert a.read(702, TOKEN) is None
    assert not a.settle_rejected(702, TOKEN)
    assert a.settle_executed(701, TOKEN, "121.005")
    b = DemoReceipts(path)
    r = b.read(701, TOKEN)
    assert (r.state, r.price) == ("executed", "121.005")
    assert 0 < r.claimed_at <= r.settled_at
    assert not b.settle_rejected(701, TOKEN)
    assert b.claim(701, TOKEN) == "already_claimed"
    assert b.claim(701, OTHER) == "claimed"
    assert TOKEN.encode() not in path.read_bytes()


def test_restart_keeps_unresolved_and_fences_blind_new_claim(tmp_path):
    path = tmp_path / "receipts.sqlite"
    assert DemoReceipts(path).claim(701, TOKEN) == "claimed"
    b = DemoReceipts(path)
    r = b.read(701, TOKEN)
    assert (r.state, r.price, r.settled_at) == ("unresolved", None, None)
    assert b.claim(701, TOKEN) == "already_claimed"
    assert b.claim(701, OTHER) == "owner_unresolved"
    assert b.claim(702, OTHER) == "claimed"
    assert b.settle_rejected(701, TOKEN)
    assert b.read(701, TOKEN).state == "rejected"
    assert b.claim(701, OTHER) == "claimed"


@pytest.mark.parametrize("second,expected", [(TOKEN, "already_claimed"), (OTHER, "owner_unresolved")])
def test_concurrent_connections_admit_once(tmp_path, second, expected):
    path = tmp_path / "receipts.sqlite"
    a, b = DemoReceipts(path), DemoReceipts(path)
    start = Barrier(2)

    def claim(store, token):
        start.wait(2)
        return store.claim(701, token)

    with ThreadPoolExecutor(2) as pool:
        x, y = pool.submit(claim, a, TOKEN), pool.submit(claim, b, second)
        assert sorted((x.result(3), y.result(3))) == sorted(("claimed", expected))


@pytest.mark.parametrize("price", ["NaN", "-1", "0", "Infinity", "not-a-price"])
def test_bad_execution_result_keeps_blocker(tmp_path, price):
    a = DemoReceipts(tmp_path / "receipts.sqlite")
    a.claim(701, TOKEN)
    with pytest.raises(ValueError):
        a.settle_executed(701, TOKEN, price)
    assert a.claim(701, OTHER) == "owner_unresolved"


def test_invalid_owner_or_token_are_not_persisted(tmp_path):
    a = DemoReceipts(tmp_path / "receipts.sqlite")
    for owner, token in [(True, TOKEN), (0, TOKEN), ("701", TOKEN), (701, ""), (701, "💰" * 32)]:
        with pytest.raises(ValueError):
            a.claim(owner, token)
    assert a.read(701, TOKEN) is None


def test_concurrent_settlement_is_terminal(tmp_path):
    path = tmp_path / "receipts.sqlite"
    a, b = DemoReceipts(path), DemoReceipts(path)
    a.claim(701, TOKEN)
    start = Barrier(2)

    def execute():
        start.wait(2)
        return a.settle_executed(701, TOKEN, "121.005")

    def reject():
        start.wait(2)
        return b.settle_rejected(701, TOKEN)

    with ThreadPoolExecutor(2) as pool:
        x, y = pool.submit(execute), pool.submit(reject)
        assert sorted((x.result(3), y.result(3))) == [False, True]
        assert a.read(701, TOKEN).state == ("executed" if x.result() else "rejected")
