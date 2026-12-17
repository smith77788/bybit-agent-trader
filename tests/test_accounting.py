"""Контрольные сделки с известным денежным результатом, без доступа к бирже."""
import json

import pytest

from test_bot import FakeEx, settings
from tradebot import agents, backtest
from tradebot.engine import Engine
from tradebot.exchange import PaperExchange
from tradebot.indicators import Candle


def bar(i, px=100, high=None, low=None, close=None):
    return Candle(i * 3600000, px, high or px, low or px, close or px, 10)


def single_trade(monkeypatch, bars, side="Buy", stop=99, t1=101, t2=102, **kw):
    history = [bar(i) for i in range(251)] + bars
    sig = agents.Signal("X", side, "test", 100, stop, t1, t2, 1)

    def strategy(symbol, candles, regime):
        return (sig if candles[-1].ts == history[250].ts else None), "", None

    monkeypatch.setattr(agents, "strategist", strategy)
    return backtest.run(history, "X", **kw)


@pytest.mark.parametrize("side,sign", [("Buy", 1), ("Sell", -1)])
def test_small_gross_profit_is_net_loss(monkeypatch, side, sign):
    target = 100 + sign * .10
    full, a, b = single_trade(monkeypatch, [
        bar(251, high=max(100, target), low=min(100, target), close=target), bar(252, target)
    ], side, 100 - sign * .05, 100 + sign * .08, target)
    # 2 units at 100 each, 8.5 bp per fill.
    net = 2 * (.1 - (100 + target) * .00085)
    assert full.trades == a.trades == 1 and b.trades == 0
    assert full.winrate == 0
    assert full.avg_r == pytest.approx(net / .1)
    assert full.ret_pct == pytest.approx(net / 10)
    assert full.days == pytest.approx(2 / 24)


def test_last_bar_stop_precedes_target_and_mark(monkeypatch):
    full, _, b = single_trade(monkeypatch, [bar(251), bar(252, high=105, low=98, close=104)],
                              fee_bps=0, slip_bps=0)
    assert full.trades == b.trades == 1
    assert full.ret_pct == pytest.approx(-.2)
    assert full.max_dd_pct == pytest.approx(.2)


def test_gap_through_stop(monkeypatch):
    full, *_ = single_trade(monkeypatch, [bar(251), bar(252, 95)], fee_bps=0, slip_bps=0)
    assert full.avg_r == pytest.approx(-5)


def test_final_liquidation_charges_both_sides(monkeypatch):
    full, *_ = single_trade(monkeypatch, [bar(251), bar(252)])
    assert full.trades == 1
    assert full.ret_pct == pytest.approx(-.034)
    assert full.avg_r == pytest.approx(-.17)


def test_paper_net_after_restart_and_fee_change(tmp_path):
    market = FakeEx([bar(0)])
    path = tmp_path / "paper.json"
    ex = PaperExchange(market, path, 1000, 10)
    ex.market_order("X", "Buy", 2, 99, 102, "one")
    assert ex.cash == pytest.approx(999.8)
    ex = PaperExchange(market, path, 1000, 5)
    market.c.append(bar(1, 100.12))
    ex.close_all()
    assert ex.cash == pytest.approx(1000 + .24 - .2 - .10012)
    assert ex.closed_pnl()[0]["closedPnl"] == pytest.approx(ex.cash - 1000)


def test_close_accounted_once_and_triggers_cooldown(settings):
    settings.risk.cooloff_losses = 1
    ex = FakeEx([])
    ex.closed_pnl = lambda n: []
    engine = Engine(settings, ex)
    engine.manage()
    event = {"symbol": "BTCUSDT", "orderId": "1", "updatedTime": 1, "closedPnl": "-0.05"}
    ex.closed_pnl = lambda n: [event]
    engine.manage()
    engine.manage()
    assert engine.risk.paused_reason()
    assert engine.closed_events == [event]
    rows = engine.j.recent(("closed",))
    assert len(rows) == 1 and rows[0][2] == "BTCUSDT"
    assert json.loads(rows[0][3])["closedPnl"] == "-0.05"


def test_paper_ignores_extremes_before_entry_and_honors_gap(tmp_path, monkeypatch):
    market = FakeEx([Candle(0, 100, 103, 97, 100, 10)])
    monkeypatch.setattr("tradebot.exchange.time.time", lambda: 30)
    ex = PaperExchange(market, tmp_path / "paper.json", 1000, 0)
    market.c.append(Candle(60000, 100, 103, 97, 100, 10))
    monkeypatch.setattr("tradebot.exchange.time.time", lambda: 90)
    ex.market_order("X", "Buy", 1, 99, 102, "one")
    assert ex.check_exits() == []
    market.c.append(Candle(120000, 95, 96, 94, 95, 10))
    monkeypatch.setattr("tradebot.exchange.time.time", lambda: 130)
    closed, = ex.check_exits()
    assert closed["exit"] == 95 and closed["closedPnl"] == -5


def test_first_poll_skips_history_but_counts_new_closes(settings):
    ex = FakeEx([])
    engine = Engine(settings, ex)
    ex.closed_pnl = lambda n: [
        {"symbol": "X", "orderId": "new", "updatedTime": str(engine._started_ms + 5), "closedPnl": "-2"},
        {"symbol": "X", "orderId": "old", "updatedTime": "123", "closedPnl": "-5"},
    ]
    engine.manage()
    assert engine.j.get("loss_streak") == 1
    assert [row["orderId"] for row in engine.closed_events] == ["new"]


def test_close_accounting_failure_rolls_back_and_retries_once(settings, monkeypatch):
    import pytest
    from tradebot.journal import Journal

    ex = FakeEx([])
    engine = Engine(settings, ex)
    engine.j.set('closed_init', True)
    event = {'symbol': 'BTCUSDT', 'orderId': 'retry', 'updatedTime': 1, 'closedPnl': '-1'}
    ex.closed_pnl = lambda n: [event]
    record = engine.risk.record_closed

    def interrupted(pnl):
        record(pnl)
        raise OSError('simulated failure after updating risk')

    monkeypatch.setattr(engine.risk, 'record_closed', interrupted)
    with pytest.raises(OSError):
        engine.manage()
    assert not engine.closed_events
    assert engine.j.recent(('closed',)) == []
    assert engine.j.get('loss_streak', 0) == 0
    assert not engine.j.get('seen_closed')
    # A reopened SQLite connection sees the same committed state.
    restored = Journal(settings.data_dir / 'journal.sqlite')
    assert restored.get('loss_streak', 0) == 0
    restored.db.close()
    monkeypatch.setattr(engine.risk, 'record_closed', record)
    engine.manage()
    engine.manage()
    assert engine.j.get('loss_streak') == 1
    assert engine.closed_events == [event]
    assert len(engine.j.recent(('closed',))) == 1


def test_nested_journal_transaction_restores_inner_failure(tmp_path):
    import pytest
    from tradebot.journal import Journal

    j = Journal(tmp_path / 'journal.sqlite')
    with j.transaction():
        j.set('balance', 10)
        with pytest.raises(OSError):
            with j.transaction():
                j.set('balance', 0)
                j.log('closed', 'BTCUSDT')
                raise OSError('interrupted')
        assert j.get('balance') == 10
        j.set('done', True)
    assert j.get('done') and not j.recent(('closed',))
    j.db.close()
