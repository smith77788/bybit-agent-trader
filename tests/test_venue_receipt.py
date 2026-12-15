"""Reconciliation fixtures; tests cannot call Bybit or place an order."""
from unittest import TestCase
from unittest.mock import Mock

from tradebot.venue_receipt import VenueReceipt, reconcile_order


LINK, OID, SYMBOL, SIDE = "bt-local-1", "venue-order-1", "BTCUSDT", "Sell"


def page(*rows, cursor=""):
    return dict(category="linear", list=list(rows), nextPageCursor=cursor)


def order(status="Filled", filled="2", **fields):
    result = dict(symbol=SYMBOL, side=SIDE, orderLinkId=LINK, orderId=OID,
                  qty="2", cumExecQty=filled, orderStatus=status)
    return result | fields


def fill(eid="exec-1", qty="1", price="200", currency="USDT", fee="0.01", **fields):
    result = dict(symbol=SYMBOL, side=SIDE, orderLinkId=LINK, orderId=OID, execType="Trade",
                  execId=eid, execQty=qty, execPrice=price, execFee=fee, feeCurrency=currency)
    return result | fields


class ReceiptTest(TestCase):
    def setUp(self):
        self.realtime = Mock(return_value=page())
        self.history = Mock(return_value=page())
        self.execution = Mock(return_value=page())

    def reconcile(self, **kwargs):
        return reconcile_order(**(dict(symbol=SYMBOL, order_link_id=LINK, side=SIDE,
                                       realtime=self.realtime, history=self.history,
                                       execution=self.execution) | kwargs))

    def test_empty_realtime_and_history_never_prove_order_absence(self):
        self.assertEqual(self.reconcile(), VenueReceipt())
        self.execution.assert_not_called()

    def test_precise_realtime_selection_then_exact_bound_execution_lookup(self):
        self.realtime.return_value = page(order())
        self.execution.side_effect = [
            page(fill(), cursor="page-2"),
            page(fill(), fill(eid="exec-2", price="210", fee="0.02")),
        ]
        result = self.reconcile()
        self.assertEqual((result.state, result.source, result.filled_qty), ("filled", "realtime", "2"))
        self.assertEqual((result.avg_fill_price, result.execution_details_verified), ("205", True))
        self.assertTrue(result.fees_verified)
        self.assertEqual(result.fees, (("USDT", "0.03"),))
        self.realtime.assert_called_once_with(category="linear", symbol=SYMBOL, orderLinkId=LINK, limit=2)
        self.assertEqual(self.execution.call_args.kwargs["orderId"], OID)
        self.assertEqual(self.execution.call_args.kwargs["cursor"], "page-2")
        self.history.assert_not_called()

    def test_terminal_cancellation_can_contain_partial_fills(self):
        self.history.return_value = page(order(status="Cancelled", filled="1"))
        self.execution.return_value = page(fill())
        result = self.reconcile()
        self.assertEqual((result.state, result.source, result.filled_qty), ("cancelled", "history", "1"))
        self.assertTrue(result.execution_details_verified)

    def test_partial_and_rejected_are_distinct(self):
        for status, qty, want in [("PartiallyFilled", "1", "partial"), ("Rejected", "0", "rejected")]:
            with self.subTest(status=status):
                self.realtime.return_value = page(order(status, qty))
                self.assertEqual(self.reconcile().state, want)

    def test_unrelated_cross_symbol_wrong_side_and_ambiguous_orders_not_adopted(self):
        for response in (page(order(symbol="ETHUSDT")), page(order(side="Buy")),
                         page(order(orderLinkId="foreign")), page(order(), order()),
                         page(order(), cursor="next"), page(order(filled="1"))):
            with self.subTest(response=response):
                self.realtime.return_value = response
                self.assertEqual(self.reconcile().state, "unknown")
        self.history.assert_not_called()
        self.execution.assert_not_called()

    def test_timeout_is_unknown_and_does_not_try_to_resubmit(self):
        self.realtime.side_effect = TimeoutError("simulated credential-free network error")
        self.assertEqual(self.reconcile().reason, "order_read_unavailable")
        self.history.assert_not_called()
        self.execution.assert_not_called()

    def test_execution_read_timeout_preserves_observed_status_only(self):
        self.realtime.return_value = page(order())
        self.execution.side_effect = TimeoutError
        result = self.reconcile()
        self.assertEqual(result.state, "filled")
        self.assertFalse(result.execution_details_verified or result.fees_verified)
        self.assertIsNone(result.avg_fill_price)

    def test_refuse_incomplete_conflicting_or_unrelated_execution_totals(self):
        self.realtime.return_value = page(order())
        for response in (page(fill()), page(fill(), fill(price="201")),
                         page(fill(qty="2", orderId="wrong-order")),
                         page(fill(qty="3")), page(fill(qty="2", price="NaN"))):
            with self.subTest(response=response):
                self.execution.return_value = response
                actual = self.reconcile()
                self.assertEqual(actual.state, "filled")
                self.assertFalse(actual.execution_details_verified)
                self.assertEqual(actual.fees, ())

    def test_pagination_is_bounded_and_never_a_partial_quote(self):
        self.realtime.return_value = page(order())
        self.execution.side_effect = [page(cursor="c1"), page(cursor="c2"), page(cursor="c3")]
        self.assertFalse(self.reconcile().execution_details_verified)
        self.assertEqual(self.execution.call_count, 3)

    def test_missing_fee_currency_does_not_get_guessed(self):
        self.realtime.return_value = page(order())
        self.execution.return_value = page(fill(qty="2", currency=""))
        row = self.reconcile()
        self.assertTrue(row.execution_details_verified)
        self.assertFalse(row.fees_verified)
        self.assertEqual(row.fees, ())

    def test_fee_rebates_and_multiple_currencies_are_never_netted_together(self):
        self.realtime.return_value = page(order())
        self.execution.return_value = page(fill(), fill(eid="exec-2", currency="USDC", fee="-0.02"))
        row = self.reconcile()
        self.assertTrue(row.fees_verified)
        self.assertEqual(row.fees, (("USDC", "-0.02"), ("USDT", "0.01")))

    def test_invalid_local_identity_makes_no_provider_call(self):
        with self.assertRaises(ValueError):
            self.reconcile(order_link_id="not a safe id")
        self.realtime.assert_not_called()
        self.history.assert_not_called()
        self.execution.assert_not_called()

    def test_adapter_only_invokes_exchange_read_methods(self):
        from tradebot.exchange import BybitExchange
        broker = object.__new__(BybitExchange)
        broker.http = Mock(spec=["get_open_orders", "get_order_history", "get_executions"])
        broker.http.get_open_orders.return_value = dict(retCode=0, result=page())
        broker.http.get_order_history.return_value = dict(retCode=0, result=page(order()))
        broker.http.get_executions.return_value = dict(retCode=0, result=page(fill(qty="2")))
        row = broker.reconcile_order(symbol=SYMBOL, order_link_id=LINK, side=SIDE)
        self.assertEqual(row.state, "filled")
        self.assertTrue(row.execution_details_verified)
        self.assertEqual([call[0] for call in broker.http.method_calls],
                         ["get_open_orders", "get_order_history", "get_executions"])
