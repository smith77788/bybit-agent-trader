"""Cycle receipts use the same on-disk snapshot as actual Paper positions."""
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tradebot.exchange import ExchangeError, PaperExchange
from tradebot.paper_cycles import CycleRefused, Session
import test_autopilot_net_rank


class Quotes:
    price = 100.0

    def last_price(self, symbol):
        return self.price


class CycleLedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.market = Quotes()
        self.file = Path(self.tmp.name) / "paper.json"
        self.spec = Session("paper-test", time.time() + 3600, 5, 4, 2)
        self.ex = self.reload()

    def reload(self):
        return PaperExchange(self.market, self.file, 100, 5.5)

    def enter(self, symbol="A", link="001", qty=.1):
        return self.ex.market_order(symbol, "Buy", qty, 90, 120, link, cycle=self.spec)

    def test_durable_open_close_and_next_actual_cycle(self):
        order = self.enter()
        self.ex = self.reload()
        row = self.ex.cycle_status(self.spec)["cycles"][0]
        self.assertEqual(row["order_id"], order["orderId"])
        self.assertEqual(row["state"], "open")
        with self.assertRaisesRegex(CycleRefused, "position_open"):
            self.enter("B", "002")
        self.market.price = 110
        self.ex.close_position("A")
        reopened = self.reload()
        close = reopened.closed_pnl()[0]
        row = reopened.cycle_status(self.spec)["cycles"][0]
        self.assertEqual((row["state"], row["order_id"], row["pnl"]),
                         ("closed", close["orderId"], close["closedPnl"]))
        self.ex = reopened
        self.market.price = 100
        self.enter("A", "002")
        self.assertEqual([r["cycle"] for r in self.ex.cycle_status(self.spec)["cycles"]], [1, 2])

    def test_write_failure_rolls_back_position_and_cycle(self):
        with patch.object(self.ex, "_save", side_effect=OSError("fixture disk")), self.assertRaises(OSError):
            self.enter()
        for ex in (self.ex, self.reload()):
            self.assertEqual(ex.positions(), [])
            self.assertEqual(ex.cycle_status(self.spec)["cycles"], [])

    def test_failed_close_keeps_open_state_after_restart(self):
        self.enter()
        with patch.object(self.ex, "_save", side_effect=OSError("fixture disk")), self.assertRaises(OSError):
            self.ex.close_position("A")
        for ex in (self.ex, self.reload()):
            self.assertEqual(ex.cycle_status(self.spec)["status"], "position_open")
            self.assertEqual([p.symbol for p in ex.positions()], ["A"])

    def test_losing_gap_stops_session_even_after_restart(self):
        self.enter()
        self.market.price = 10
        self.ex.close_position("A")
        self.ex = self.reload()
        self.assertEqual(self.ex.cycle_status(self.spec)["status"], "loss_limit")
        with self.assertRaisesRegex(CycleRefused, "loss_limit"):
            self.enter("B", "002")

    def test_confirmed_goal_stops_even_if_cycles_remain(self):
        self.enter()
        self.market.price = 170
        self.ex.close_position("A")
        self.assertEqual(self.reload().cycle_status(self.spec)["status"], "goal_reached")

    def test_session_cannot_be_replaced_or_widen_its_stop(self):
        self.enter()
        with self.assertRaisesRegex(ExchangeError, "стоп"):
            self.ex.set_tpsl("A", 85, 120)
        self.ex.move_stop("A", 100)
        other = Session("other", time.time() + 3600, 100, 4, 2)
        self.assertEqual(self.ex.cycle_status(other)["status"], "session_mismatch")

    def test_cycle_trade_budget_is_checked_before_fee_and_fill(self):
        with self.assertRaisesRegex(CycleRefused, "stop_budget"):
            self.enter(qty=.5)
        self.assertEqual(self.ex.equity(), 100)
        self.assertEqual(self.ex.cycle_status(self.spec)["cycles"], [])

    def test_unrelated_position_does_not_settle_cycle(self):
        self.enter()
        self.ex.market_order("B", "Buy", .1, 90, 120, "manual")
        self.ex.close_position("B")
        self.assertEqual(self.ex.cycle_status(self.spec)["status"], "position_open")
        self.assertNotIn("orderId", self.ex.closed_pnl()[0])


class WorkerCycleTest(unittest.TestCase):
    def test_actual_worker_records_cycles_and_cannot_reopen_after_end(self):
        fixture = test_autopilot_net_rank.PaperRankTest()
        try:
            fixture.setUp()
            ap, ex = fixture.ap, fixture.paper
            ap._cycle_spec = Session("worker", time.time() + 3600, 5, 2, 2)
            ap._rank_net = True
            opened = ap.tick()
            self.assertEqual(len(opened), 1)
            self.assertEqual(ap.status()["cycle_session"]["status"], "position_open")
            self.assertEqual(ap.tick(), [])
            ex.close_position("BETTER")
            fixture.targets["BETTER"] = 115
            self.assertEqual(len(ap.tick()), 1)
            ex.close_position("FAST")
            restored = PaperExchange(fixture.market, ex.file, 1000, 5.5)
            self.assertEqual(restored.cycle_status(ap._cycle_spec)["status"], "cycle_limit")
            fixture.e.ex = restored
            self.assertEqual(ap.tick(), [])
            self.assertEqual(len(ap.status()["cycle_session"]["cycles"]), 2)
        finally:
            fixture.doCleanups()


if __name__ == "__main__":
    unittest.main()
