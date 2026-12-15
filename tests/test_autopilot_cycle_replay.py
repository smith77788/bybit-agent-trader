import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

from tools.autopilot_cycle_replay import BarSet, Candidate, Limits, build_tape, run, select
from tradebot.agents import Signal
from tradebot.indicators import Candle


STEP = 60_000


def signal(symbol, regime="calm", stop=95, target=115, side="Buy"):
    mid = 105 if side == "Buy" else 95
    return Signal(symbol, side, "fixture", 100, stop, mid, target, 2, 1, [], regime, 0)


def frame(i, candidates=(), *, opening=100, low=99, high=101, close=100):
    bars = {s: Candle(i * STEP, opening, high, low, close, 1e5) for s in ("A", "B")}
    return BarSet(i * STEP, bars, tuple(candidates))


class CycleReplayTest(unittest.TestCase):
    def test_selective_can_reject_all(self):
        entries = [Candidate("A", signal("A", "nervous"), 10)]
        self.assertIsNotNone(select(entries, {"A": 100}, 0, "activity")[0])
        self.assertEqual(select(entries, {"A": 100}, 0, "selective"), (None, [("A", "regime")]))

    def test_rank_is_net_reward_not_activity(self):
        entries = [Candidate("A", signal("A", target=112), 20), Candidate("B", signal("B"), 1)]
        self.assertEqual(select(entries, {"A": 100, "B": 100}, .001, "activity")[0][0].symbol, "A")
        self.assertEqual(select(entries, {"A": 100, "B": 100}, .001, "selective")[0][0].symbol, "B")

    def test_losses_do_not_increase_position_and_stop_further_cycles(self):
        tape = [frame(0, [Candidate("A", signal("A"), 4)], low=94),
                frame(1, [Candidate("A", signal("A"), 4)]),
                frame(2, opening=40, low=40, high=50, close=45), frame(3)]
        cfg = Limits(fee_bps=0, slip_bps=0, loss_limit=2, max_trades=1, max_cycles=3)
        r = run(tape, cfg, "activity")
        self.assertEqual(r["end"], "loss_limit")
        steps = [c["steps"][0] for c in r["cycles"]]
        self.assertLess(steps[1]["notional"], steps[0]["notional"])
        self.assertEqual([s["entry_ts"] for s in steps], [0, STEP])
        self.assertLess(r["ending_cash"], 3)

    def test_no_signal_counts_cycle_but_no_trade(self):
        r = run([frame(i) for i in range(5)], Limits(max_bars=2, max_cycles=2), "selective")
        self.assertEqual(r["end"], "cycle_limit")
        self.assertEqual([c["reason"] for c in r["cycles"]], ["no_signal", "no_signal"])
        self.assertEqual(r["pnl"], 0)

    def test_time_limit_closes_open_simulated_position(self):
        r = run([frame(0, [Candidate("A", signal("A"), 1)]), frame(1)],
                Limits(max_bars=1, max_cycles=1), "activity")
        self.assertEqual(r["cycles"][0]["steps"][0]["reason"], "cycle_end")
        self.assertLess(r["pnl"], 0)

    def test_gap_can_exceed_loss_floor_and_prevents_restart(self):
        tape = [frame(1, [Candidate("A", signal("A"), 1)]),
                frame(2, opening=40, low=40, high=60, close=42), frame(3)]
        r = run(tape, Limits(leverage=50, fee_bps=0, slip_bps=0, loss_limit=2), "activity")
        self.assertEqual(r["end"], "loss_limit")
        self.assertEqual(len(r["cycles"]), 1)
        self.assertLess(r["ending_cash"], 3)
        self.assertEqual(r["cycles"][0]["steps"][0]["reason"], "risk_gap")

    def test_adverse_exit_wins_same_bar_ambiguity(self):
        f = frame(10, [Candidate("A", signal("A"), 1)], low=94, high=116)
        r = run([f], Limits(), "selective")
        self.assertEqual(r["cycles"][0]["steps"][0]["reason"], "stop")

    def test_leverage_is_cap_not_profit_multiplier(self):
        f = frame(10, [Candidate("A", signal("A"), 1)], high=116)
        cfg = Limits(fee_bps=0, slip_bps=0, loss_limit=2, max_trades=1)
        a, b, c = (run([f], replace(cfg, leverage=x), "activity") for x in (1, 25, 50))
        self.assertGreater(b["pnl"], a["pnl"])
        self.assertAlmostEqual(b["pnl"], c["pnl"])

    def test_goal_ends_session(self):
        f = frame(10, [Candidate("A", signal("A"), 1)], high=116)
        r = run([f, frame(11)], Limits(goal=5.01, fee_bps=0, slip_bps=0), "activity")
        self.assertEqual(r["end"], "goal")
        self.assertEqual(len(r["cycles"]), 1)

    def test_short_stop_and_costs(self):
        f = frame(10, [Candidate("A", signal("A", stop=105, target=85, side="Sell"), 1)], high=106)
        t = run([f], Limits(), "selective")["cycles"][0]["steps"][0]
        self.assertEqual((t["reason"], t["exit"]), ("stop", 105))
        self.assertLess(t["pnl"], 0)

    def test_invalid_limits(self):
        for cfg in (Limits(leverage=True), Limits(leverage=101), Limits(goal=5), Limits(loss_limit=6)):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                run([frame(0)], cfg, "activity")

    def test_real_strategist_tape_has_no_lookahead(self):
        candles = [Candle(i * STEP, 100 + i/10, 101+i/10, 99+i/10, 100+i/10, 1000)
                   for i in range(253)]
        altered = candles[:]
        altered[251] = replace(altered[251], high=1000, close=145)
        old, new = list(build_tape({"A": candles})), list(build_tape({"A": altered}))
        self.assertEqual(old[0].candidates, new[0].candidates)
        self.assertEqual(old[0].bars["A"].open, new[0].bars["A"].open)
        self.assertNotEqual(old[0].bars["A"].high, new[0].bars["A"].high)

    def test_cli_compares_same_frozen_window_and_cost_stress(self):
        bars = [Candle(i * STEP, 100 + i/10, 101+i/10, 99+i/10, 100+i/10, 1000)
                for i in range(254)]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "bars.json"
            source.write_text(json.dumps({"A": [asdict(b) for b in bars]}))
            output = subprocess.check_output([
                sys.executable, "-m", "tools.autopilot_cycle_replay", str(source),
                "--from-ts", str(252 * STEP), "--leverage", "25", "50",
            ], text=True)
        report = json.loads(output)
        self.assertEqual(report["mode"], "offline_replay")
        self.assertEqual(report["evaluation_start"], 252 * STEP)
        self.assertEqual(len(report["history_sha256"]), 64)
        self.assertEqual(len(report["reports"]), 12)
        for scenario in report["reports"]:
            self.assertGreaterEqual(scenario["cycles"][0]["start_ts"], 252 * STEP)

    def test_rejects_unaligned_series(self):
        a = [Candle(i * STEP, 100, 101, 99, 100, 1) for i in range(253)]
        b = [replace(c, ts=c.ts + STEP) for c in a]
        with self.assertRaisesRegex(ValueError, "timelines"):
            list(build_tape({"A": a, "B": b}))


if __name__ == "__main__":
    unittest.main()
