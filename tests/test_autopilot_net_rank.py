"""Exercise the real Autopilot → Engine → PaperExchange path with local files only."""
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from tradebot.agents import Signal
from tradebot.autopilot import Autopilot, net_reward_risk
from tradebot.config import Settings
from tradebot.engine import Engine
from tradebot.exchange import Instrument, PaperExchange
from tradebot.indicators import Candle
from tradebot.risk import OrderPlan


class Market:
    def __init__(self):
        self.price = 100.0

    def last_price(self, symbol):
        return self.price

    def instrument(self, symbol):
        return Instrument(symbol, .001, .001, .01)


class PaperRankTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name)
        self.market = Market()
        self.paper = PaperExchange(self.market, path / "paper.json", 1000, 5.5)
        self.s = Settings(data_dir=path, interval="60", fee_bps=5.5, personal_demo=True)
        self.e = Engine(self.s, self.paper)
        self.addCleanup(self.e.j.db.close)
        step = 3_600_000
        now = int(time.time() * 1000) // step * step
        self.bars = [Candle(now - (30-i)*step, 100, 105, 95, 100, 1000) for i in range(30)]
        self.e.closed_candles = lambda symbol: (self.bars, None)
        self.calls = []
        self.targets = {"FAST": 117, "BETTER": 126}
        self.e.analyze = self.analysis
        agent = NS(_scan=lambda *_: [
            dict(symbol="FAST", spread_bps=1, chg24h_pct=15, range24h_pct=20, turnover_musd=400),
            dict(symbol="BETTER", spread_bps=1, chg24h_pct=1, range24h_pct=2, turnover_musd=100),
        ])
        with patch.dict("os.environ", {"PAPER_AUTOPILOT_RANK_NET": "1"}):
            self.ap = Autopilot(self.e, agent)
        self.ap.set_config({"enabled": True})

    def analysis(self, symbol, with_committee=True):
        self.calls.append((symbol, with_committee))
        tp = self.targets[symbol]
        bar = self.bars[-1].ts
        sig = Signal(symbol, "Buy", "trend", 100, 90, 107, tp, 10, 1, [], "calm", bar)
        plan = OrderPlan(symbol, "Buy", .1, 100, 90, 107, tp, 10, 1, [])
        return NS(signal=sig, plan=plan, committee=None, rejects=[], snapshot=NS(bar_ts=bar))

    def test_selects_net_best_through_real_paper_execution(self):
        self.assertEqual(len(self.ap.tick()), 1)
        self.assertEqual(self.calls, [("FAST", False), ("BETTER", False), ("BETTER", True)])
        restored = PaperExchange(self.market, self.s.data_dir / "paper.json", 1000, 5.5)
        self.assertEqual([p.symbol for p in restored.positions()], ["BETTER"])
        self.assertEqual(self.e.j.count_today("autopilot_order"), 1)

    def test_all_weak_candidates_yield_no_entry(self):
        self.targets = {"FAST": 115, "BETTER": 115}
        self.assertEqual(self.ap.tick(), [])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.paper.positions(), [])
        self.assertEqual(self.ap.status()["last_tick"]["outcome"], "no_entry")

    def test_fill_rechecks_net_payoff_without_second_attempt(self):
        self.targets = {"FAST": 115.35, "BETTER": 116}
        self.market.price = 100.35
        self.assertEqual(self.ap.tick(), [])
        self.assertEqual(self.calls, [("FAST", False), ("BETTER", False), ("BETTER", True)])
        self.assertEqual(self.paper.positions(), [])
        self.assertEqual(self.e.j.count_today("order"), 0)

    def test_changed_strategy_is_not_submitted(self):
        def refresh(symbol, with_committee=True):
            a = self.analysis(symbol, with_committee)
            if with_committee:
                a.signal.strategy = "different"
            return a
        self.e.analyze = refresh
        self.assertEqual(self.ap.tick(), [])
        self.assertEqual(self.paper.positions(), [])

    def test_mode_gate_and_flag_default_keep_old_behavior(self):
        self.s.mode = "live"
        self.assertEqual(self.ap.tick(), [])
        self.assertEqual(self.calls, [])
        self.s.mode = "paper"
        with patch.dict("os.environ", {"PAPER_AUTOPILOT_RANK_NET": ""}):
            old = Autopilot(self.e, self.ap.a)
        self.assertEqual(len(old.tick()), 1)
        self.assertEqual([p.symbol for p in self.paper.positions()], ["FAST"])

    def test_net_payoff_sign_and_fee_floor(self):
        p = self.analysis("FAST").plan
        self.assertLess(net_reward_risk(p, 100, 5.5), net_reward_risk(p, 100, 0))
        p.side, p.stop, p.t2 = "Sell", 110, 80
        self.assertEqual(net_reward_risk(p, 100, 0), 2)
        self.assertIsNone(net_reward_risk(p, float("nan"), 0))


if __name__ == "__main__":
    unittest.main()
