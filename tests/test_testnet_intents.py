from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock

from tradebot.testnet_intents import IntentConflict, IntentStore, TestnetRecovery
from tradebot.venue_receipt import VenueReceipt, reconcile_order


BASE = dict(owner=42, account="testnet:fixture-account", request_id="request-a",
            symbol="BTCUSDT", side="Sell", qty="2", reduce_only=True)


class RecoveryTest(TestCase):
    def setUp(self):
        d = TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "intents.db"
        self.store = IntentStore(self.path)

    def reserve(self, **extra):
        return self.store.reserve(**(BASE | extra))

    def broker(self, *results):
        result = Mock(spec=["testnet", "reconcile_order"])
        result.testnet = True
        result.reconcile_order.side_effect = list(results)
        return result

    def recover(self, broker):
        # Reopen the file on each call to simulate a separate worker after restart.
        return TestnetRecovery(IntentStore(self.path), broker, account=BASE["account"]).refresh(
            owner=BASE["owner"], request_id=BASE["request_id"])

    def test_repeat_across_restart_returns_same_id_and_no_admission(self):
        before, created = self.reserve()
        self.assertTrue(created)
        self.store = IntentStore(self.path)
        same, created = self.reserve(qty="2.000")
        self.assertFalse(created)
        self.assertEqual(same.link_id, before.link_id)
        self.assertLessEqual(len(same.link_id), 36)
        for field in (dict(qty="1"), dict(reduce_only=False), dict(side="Buy"), dict(symbol="ETHUSDT")):
            with self.assertRaises(IntentConflict):
                self.reserve(**field)

    def test_parallel_intents_get_one_reservation_for_the_account(self):
        barrier = Barrier(2)
        def reserve(rid):
            store = IntentStore(self.path)
            barrier.wait(timeout=3)
            try:
                return store.reserve(**(BASE | dict(request_id=rid)))[1]
            except IntentConflict:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(reserve, ("one", "two")))
        self.assertEqual(sorted(values), [False, True])

    def test_parallel_same_id_is_created_only_once(self):
        barrier = Barrier(2)
        def reserve(_):
            store = IntentStore(self.path)
            barrier.wait(timeout=3)
            return store.reserve(**BASE)
        with ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(reserve, (1, 2)))
        self.assertEqual(values[0][0].link_id, values[1][0].link_id)
        self.assertEqual(sorted(item[1] for item in values), [False, True])

    def test_scoped_lookup_and_separate_account(self):
        self.reserve()
        b = self.broker()
        with self.assertRaises(IntentConflict):
            TestnetRecovery(self.store, b, account=BASE["account"]).refresh(owner=43, request_id="request-a")
        with self.assertRaises(IntentConflict):
            self.reserve(owner=43, request_id="request-b")
        self.assertTrue(self.reserve(owner=43, account="testnet:separate")[1])
        b.reconcile_order.assert_not_called()

    def test_timeout_and_empty_history_keep_account_blocked_after_restart(self):
        before, _ = self.reserve()
        self.assertEqual(self.recover(self.broker(VenueReceipt(reason="not_observed"))), before)
        with self.assertRaises(TimeoutError):
            self.recover(self.broker(TimeoutError()))
        self.store = IntentStore(self.path)
        with self.assertRaises(IntentConflict):
            self.reserve(request_id="another")
        self.assertFalse(self.reserve()[1])

    def test_terminal_status_with_unverified_fills_does_not_unlock(self):
        before, _ = self.reserve()
        pending = VenueReceipt("filled", "execution_details_unconfirmed", "realtime", "oid1", "2")
        b = self.broker(pending, replace(pending, execution_details_verified=True, avg_fill_price="10"))
        r = self.recover(b)
        self.assertEqual((r.phase, r.latest_state, r.venue_order_id), ("unresolved", "filled", "oid1"))
        with self.assertRaises(IntentConflict):
            self.reserve(request_id="another")
        self.assertEqual(self.recover(b).phase, "resolved")
        b.reconcile_order.assert_called_with(symbol="BTCUSDT", order_link_id=before.link_id, side="Sell",
                                             expected_qty="2", reduce_only=True)
        self.assertFalse(self.reserve()[1])
        self.assertTrue(self.reserve(request_id="another")[1])
        self.assertEqual(self.recover(b).phase, "resolved")
        self.assertEqual(b.reconcile_order.call_count, 2)

    def test_terminal_zero_allows_a_separate_request_but_not_a_replay(self):
        self.reserve()
        row = self.recover(self.broker(VenueReceipt("rejected", "venue_status", "history", "oid1", "0")))
        self.assertEqual((row.phase, row.filled_qty), ("resolved", "0"))
        self.assertTrue(self.reserve(request_id="another")[1])
        self.assertFalse(self.reserve()[1])

    def test_delayed_and_conflicting_updates_do_not_regress_evidence(self):
        self.reserve()
        first = VenueReceipt("partial", "venue_status", "realtime", "oid1", "1")
        self.recover(self.broker(first))
        late = VenueReceipt("open", "venue_status", "realtime", "oid1", "0")
        got = self.recover(self.broker(late))
        self.assertEqual((got.latest_state, got.filled_qty), ("partial", "1"))
        with self.assertRaises(IntentConflict):
            self.recover(self.broker(replace(first, order_id="wrong-order")))
        self.assertEqual(self.recover(self.broker(VenueReceipt())).venue_order_id, "oid1")

    def test_mainnet_or_misconfigured_account_is_not_admitted(self):
        b = self.broker()
        b.testnet = False
        with self.assertRaises(ValueError):
            TestnetRecovery(self.store, b, account=BASE["account"])
        with self.assertRaises(ValueError):
            self.reserve(account="live:primary")
        b.reconcile_order.assert_not_called()

    def test_read_only_adapter_checks_requested_size_and_reduce_only(self):
        intent, _ = self.reserve()
        def candidate(**kw):
            return {"category": "linear", "list": [dict(symbol=intent.symbol, side=intent.side,
                    orderLinkId=intent.link_id, orderId="oid1", qty="2", cumExecQty="0",
                    orderStatus="Cancelled", reduceOnly=True) | kw]}

        for reply in (candidate(qty="3"), candidate(reduceOnly=False), candidate(reduceOnly="true")):
            result = reconcile_order(symbol=intent.symbol, side=intent.side, order_link_id=intent.link_id,
                                     realtime=lambda **_: reply, history=Mock(), execution=Mock(),
                                     expected_qty=intent.qty, reduce_only=True)
            self.assertEqual(result.state, "unknown")
        result = reconcile_order(symbol=intent.symbol, side=intent.side, order_link_id=intent.link_id,
                                 realtime=lambda **_: candidate(), history=Mock(), execution=Mock(),
                                 expected_qty=intent.qty, reduce_only=True)
        self.assertEqual(result.state, "cancelled")
