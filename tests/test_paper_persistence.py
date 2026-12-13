"""Paper-only state recovery; no network or exchange credentials."""
import json
import os
from pathlib import Path

import pytest

from tradebot.exchange import PaperExchange
from tradebot.indicators import Candle


class Market:
    price = 100.0
    bars = []

    def last_price(self, _symbol):
        return self.price

    def candles(self, *_args):
        return list(self.bars)


def state(ex):
    return ex.cash, ex.positions(), ex.closed_pnl(), ex.last_check


@pytest.mark.parametrize("action", ["open", "stop", "tpsl", "close_all", "reduce_only", "exit"])
def test_failed_paper_save_keeps_file_and_runtime_at_last_commit(tmp_path, monkeypatch, action):
    path = tmp_path / "paper.json"
    market = Market()
    monkeypatch.setattr("tradebot.exchange.time.time", lambda: 120)
    ex = PaperExchange(market, path, 1000, 10)
    ex.market_order("BTCUSDT", "Buy", 1, 95, 110, "initial")
    market.bars = [Candle(180000, 90, 92, 88, 91, 10)]
    monkeypatch.setattr("tradebot.exchange.time.time", lambda: 240)
    previous_bytes, previous = path.read_bytes(), state(ex)

    original_write = Path.write_text

    def interrupted_direct_write(file, data, *args, **kwargs):
        if file == path:
            original_write(file, data[:8], *args, **kwargs)
            raise OSError("synthetic interrupted write")
        return original_write(file, data, *args, **kwargs)

    def interrupted_replace(source, destination):
        assert Path(source).parent == Path(destination).parent == path.parent
        json.loads(Path(source).read_bytes())
        assert path.read_bytes() == previous_bytes
        raise OSError("synthetic interrupted replace")

    mutations = {
        "open": lambda: ex.market_order("ETHUSDT", "Buy", 1, 94, 108, "new"),
        "stop": lambda: ex.move_stop("BTCUSDT", 96),
        "tpsl": lambda: ex.set_tpsl("BTCUSDT", 96, 115),
        "close_all": ex.close_all,
        "reduce_only": lambda: ex.place("BTCUSDT", "Sell", 1, reduce_only=True),
        "exit": ex.check_exits,
    }
    with monkeypatch.context() as m:
        m.setattr(Path, "write_text", interrupted_direct_write)
        m.setattr(os, "replace", interrupted_replace)
        with pytest.raises(OSError, match="synthetic interrupted"):
            mutations[action]()

    assert path.read_bytes() == previous_bytes
    assert state(ex) == previous
    assert state(PaperExchange(market, path, 1000, 10)) == previous
    assert list(tmp_path.iterdir()) == [path]

    # A failed save did not consume the subsequent valid transaction.
    mutations[action]()
    assert path.read_bytes() != previous_bytes
    assert state(PaperExchange(market, path, 1000, 10)) == state(ex)


async def test_signed_demo_confirm_cannot_leave_phantom_position_or_order(aiohttp_client, tmp_path, monkeypatch):
    from test_terminal import ORDER, header, terminal_app

    app, engine, _ = terminal_app(tmp_path)
    client = await aiohttp_client(app)
    path = engine.ex.file
    before = path.read_bytes()
    quote = await (await client.post("/api/demo/preview", json=ORDER, headers=header())).json()

    original_write = Path.write_text

    def deny_direct_write(file, data, *args, **kwargs):
        if file == path:
            raise OSError("synthetic disk failure")
        return original_write(file, data, *args, **kwargs)

    def deny_replace(source, destination):
        assert Path(destination) == path
        raise OSError("synthetic disk failure")

    async def confirm(token):
        return await client.post("/api/demo/confirm", json={"token": token}, headers=header())

    with monkeypatch.context() as m:
        m.setattr(Path, "write_text", deny_direct_write)
        m.setattr(os, "replace", deny_replace)
        assert (await confirm(quote["token"])).status == 500
    assert (await confirm(quote["token"])).status == 400
    assert engine.j.count_today("order") == 0
    assert not engine.ex.positions()
    assert path.read_bytes() == before

    new = await (await client.post("/api/demo/preview", json=ORDER, headers=header())).json()
    assert (await confirm(new["token"])).status == 200
    assert engine.j.count_today("order") == 1
    assert len(engine.ex.positions()) == 1


def _interrupt_before_replace(path):
    # Child process only: it exits after the new file is complete, without cleanup.
    ex = PaperExchange(Market(), path, 1000, 10)
    original_write = Path.write_text

    def interrupted_write(file, data, *args, **kwargs):
        if file == path:
            original_write(file, data[:8], *args, **kwargs)
            os._exit(73)
        return original_write(file, data, *args, **kwargs)

    def interrupted_replace(source, destination):
        assert Path(destination) == path
        assert json.loads(Path(source).read_bytes())["pos"]
        os._exit(73)

    Path.write_text = interrupted_write
    os.replace = interrupted_replace
    ex.market_order("BTCUSDT", "Buy", 1, 95, 110, "interrupted")


def test_process_exit_before_replace_preserves_last_snapshot(tmp_path):
    import multiprocessing

    path = tmp_path / "paper.json"
    ex = PaperExchange(Market(), path, 1000, 10)
    before = path.read_bytes()
    child = multiprocessing.get_context("spawn").Process(target=_interrupt_before_replace, args=(path,))
    child.start()
    try:
        child.join(8)
        assert child.exitcode == 73
    finally:
        if child.is_alive():
            child.kill()
            child.join(3)

    assert path.read_bytes() == before
    restored = PaperExchange(Market(), path, 1000, 10)
    assert state(restored) == state(ex)
    restored.market_order("BTCUSDT", "Buy", 1, 95, 110, "valid-next")
    assert len(PaperExchange(Market(), path, 1000, 10).positions()) == 1
