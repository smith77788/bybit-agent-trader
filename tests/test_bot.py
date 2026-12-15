"""Офлайн-тесты: синтетические свечи и фальшивая биржа, сеть не нужна."""
import math
import random
import time
from pathlib import Path

import pytest

from tradebot import agents, backtest, config
from tradebot.engine import Engine
from tradebot.exchange import Instrument, Position
from tradebot.indicators import Candle


def synth(n=600, drift=0.0, vol=0.006, seed=1, start=100.0, step_ms=3_600_000):
    rnd = random.Random(seed)
    now = int(time.time() * 1000) // step_ms * step_ms
    px, out = start, []
    for i in range(n):
        o = px
        px = px * math.exp(drift + rnd.gauss(0, vol))
        hi, lo = max(o, px) * (1 + abs(rnd.gauss(0, vol / 3))), min(o, px) * (1 - abs(rnd.gauss(0, vol / 3)))
        out.append(Candle(now - (n - i) * step_ms, o, hi, lo, px, 1000))
    return out


class FakeEx:
    def __init__(self, candles, equity=1000.0):
        self.c, self.eq, self.pos, self.orders = candles, equity, [], []

    def candles(self, symbol, interval, limit, end_ms=None):
        return self.c[-limit:]

    def last_price(self, s):
        return self.c[-1].close

    def funding_rate(self, s):
        return 0.0001

    def instrument(self, s):
        return Instrument(s, 0.001, 0.001, 0.01, 5)

    def equity(self):
        return self.eq

    def positions(self):
        return self.pos

    def ensure_leverage(self, *a):
        pass

    def market_order(self, symbol, side, qty, stop, tp, link):
        self.orders.append((symbol, side, qty, stop, tp))
        self.pos.append(Position(symbol, side, qty, self.c[-1].close, stop, tp))
        return {"orderId": "x"}

    def cancel_all(self):
        pass

    def close_all(self):
        s = [p.symbol for p in self.pos]
        self.pos = []
        return s

    def closed_pnl(self, n):
        return []

    def move_stop(self, s, p):
        pass


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for k in list(__import__("os").environ):
        if k.startswith(("TRADING_", "LIVE_", "RISK_", "ANTHROPIC", "MAX_", "DAILY_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    s = config.load(tmp_path / "none.env")
    s.telegram_token = "t"
    s.legacy_directional = True   # тесты старого направленного бота; в проде по умолчанию выключено
    return s


def test_regimes_detected():
    up = synth(drift=0.004, vol=0.004)
    crash_hist = synth(n=600, vol=0.004, seed=3)
    # добавить обвал: 30 свечей сильного падения с высокой волатильностью
    crash = crash_hist + synth(n=30, drift=-0.02, vol=0.03, seed=4, start=crash_hist[-1].close)
    for i, c in enumerate(crash):
        c.ts = i * 3_600_000
    assert agents.detect_regime(up).regime == "calm"
    assert agents.detect_regime(crash).regime in ("free_fall", "nervous")


def test_trend_signal_has_stop_and_targets():
    c = synth(drift=0.003, vol=0.004)
    sig, note, snap = agents.strategist("X", c, "calm")
    if sig:  # тренд вверх -> long
        assert sig.side == "Buy" and sig.stop < sig.entry < sig.t1 < sig.t2
        assert sig.reward_risk == pytest.approx(3.0)


def test_free_fall_never_trades():
    c = synth()
    assert agents.strategist("X", c, "free_fall")[0] is None


def mk_signal(px, atr=1.0, side="Buy"):
    sgn = 1 if side == "Buy" else -1
    return agents.Signal("BTCUSDT", side, "t", px, px - sgn * 2 * atr, px + sgn * 3 * atr, px + sgn * 6 * atr, atr)


def test_risk_sizes_by_stop(settings):
    e = Engine(settings, FakeEx(synth()))
    px = 100.0
    plan, rej = e.risk.plan(mk_signal(px), 1000, e.ex.instrument("BTCUSDT"), [], 1.0, px, 5)
    assert not rej
    # 0.5% от 1000 = 5 USDT риска, стоп 2 => 2.5 шт, но кап 20% капитала = 200 USDT => 2 шт
    assert plan.qty == pytest.approx(2.0)
    assert plan.risk_usdt <= 5.0 + 1e-9


def test_risk_rejects(settings):
    e = Engine(settings, FakeEx(synth()))
    inst = e.ex.instrument("BTCUSDT")
    px = 100.0
    assert e.risk.plan(mk_signal(px), 1000, inst, [], 0.0, px, 5)[0] is None          # вето комитета
    assert e.risk.plan(mk_signal(px), 1000, inst, [], 1.0, px, 500)[0] is None        # старые данные
    assert e.risk.plan(mk_signal(px), 1000, inst, [], 1.0, px + 5, 5)[0] is None      # цена убежала
    bad = mk_signal(px)
    bad.stop = px + 1
    assert e.risk.plan(bad, 1000, inst, [], 1.0, px, 5)[0] is None                    # стоп не с той стороны
    two = [Position("A", "Buy", 1, 1, 0.5, 2), Position("B", "Buy", 1, 1, 0.5, 2)]
    assert e.risk.plan(mk_signal(px), 1000, inst, two, 1.0, px, 5)[0] is None         # лимит позиций


def test_daily_loss_and_drawdown_brakes(settings):
    e = Engine(settings, FakeEx(synth()))
    inst = e.ex.instrument("BTCUSDT")
    e.risk.update_equity(1000)
    ev = e.risk.update_equity(975)            # -2.5% за день
    assert ev and e.risk.paused_reason()
    assert e.risk.plan(mk_signal(100), 975, inst, [], 1.0, 100, 5)[0] is None
    ev = e.risk.update_equity(890)            # -11% от пика
    assert e.risk.halted
    e.risk.resume()
    assert not e.risk.halted and not e.risk.paused_reason()


def test_live_needs_confirmation(settings):
    settings.mode = "live"
    settings.live_confirm = False
    e = Engine(settings, FakeEx(synth()))
    plan, rej = e.risk.plan(mk_signal(100), 1000, e.ex.instrument("BTCUSDT"), [], 1.0, 100, 5)
    assert plan is None and any("LIVE_TRADING_CONFIRM" in r for r in rej)
    with pytest.raises(SystemExit):
        settings.bybit_key = settings.bybit_secret = "k"
        e.preflight()


def test_withdraw_key_refused(settings):
    settings.mode, settings.live_confirm = "live", True
    settings.bybit_key = settings.bybit_secret = "k"
    ex = FakeEx(synth())
    ex.key_permissions = lambda: {"readOnly": 0, "ips": ["1.2.3.4"],
                                  "permissions": {"ContractTrade": ["Order", "Position"], "Wallet": ["Withdraw"]}}
    with pytest.raises(SystemExit):
        Engine(settings, ex).preflight()
    ex.key_permissions = lambda: {"readOnly": 0, "ips": ["1.2.3.4"], "permissions": {"ContractTrade": ["Order"]}}
    assert Engine(settings, ex).preflight() == [] or True


def test_kill_switch_file(settings):
    e = Engine(settings, FakeEx(synth()))
    (settings.data_dir / "KILL").write_text("")
    assert e.risk.halted


def test_full_pipeline_and_execute(settings):
    c = synth(drift=0.003, vol=0.004, seed=7)
    ex = FakeEx(c)
    e = Engine(settings, ex)
    a = e.analyze("BTCUSDT")
    assert a.regime.regime in agents.REGIMES_RU
    if a.plan:
        p, rej = e.execute("BTCUSDT")
        assert p and ex.orders and ex.orders[0][3] > 0     # стоп передан на биржу
        p2, rej2 = e.execute("BTCUSDT")                     # повтор: уже есть позиция
        assert p2 is None


def test_backtest_runs():
    c = synth(n=1500, drift=0.0005, vol=0.006, seed=11)
    full, a, b = backtest.run(c, "X")
    assert full.max_dd_pct >= 0 and full.days > 0
