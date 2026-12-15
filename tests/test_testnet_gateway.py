"""Exercise real risk, SQLite and pinned SDK code with transport replaced locally."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock

from tradebot.agents import Signal
from tradebot.config import Settings
from tradebot.exchange import BybitExchange, ExchangeError, Instrument
from tradebot.journal import Journal
from tradebot.risk import RiskManager
from tradebot.testnet_gateway import Denied, TestnetGateway
from tradebot.testnet_intents import IntentConflict, IntentStore
from tradebot.venue_receipt import VenueReceipt


ACCOUNT = "testnet:456"
SECRET = "fake-local-secret-not-an-account"
KEY = "fake-local-key-not-an-account"


class Quotes(BybitExchange):
    testnet = True
    _isolated_testnet = True

    def __init__(self):
        self.isolated_testnet_account = Mock(return_value=ACCOUNT)
        self.positions = Mock(return_value=[])
        self.open_orders = Mock(return_value=[])
        self.equity = Mock(return_value=1000.)
        self.available_balance = Mock(return_value=1000.)
        self.instrument = Mock(return_value=Instrument("ETHUSDT", .01, .01, .01))
        self.last_price = Mock(return_value=100.)
        self.reconcile_order = Mock()
        self.submit_testnet_ioc = Mock(side_effect=lambda **k: dict(orderId="test-1", orderLinkId=k["order_link_id"]))


class GatewayTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.s = Settings(mode="testnet", allowed_user_ids={42}, data_dir=self.path)
        self.broker = Quotes()
        self.store = IntentStore(self.path / "testnet_intents.sqlite")
        self.journal = Journal(self.path / "risk.sqlite")
        self.risk = RiskManager(self.s, self.journal)
        self.gw = self.build()
        self.signal = Signal("ETHUSDT", "Buy", "fixture", 100., 98., 103., 106., 2.)

    def build(self, **kw):
        return TestnetGateway(**(dict(store=self.store, exchange=self.broker, risk=self.risk,
                                     owner=42, account=ACCOUNT, armed=True) | kw))

    def submit(self, **kw):
        return self.gw.submit(**(dict(owner=42, request_id="click-1", signal=self.signal,
                                     bar_closed_ms=int(time.time() * 1000) - 1000,
                                     committee_mult=1., approved=True) | kw))

    def test_commit_precedes_exactly_one_call_and_ack_is_not_fill(self):
        def send(**params):
            disk = IntentStore(self.path / "testnet_intents.sqlite")
            row = disk.get(owner=42, account=ACCOUNT, request_id="click-1")
            self.assertEqual(row.link_id, params["order_link_id"])
            self.assertEqual(row.phase, "unresolved")
            return dict(orderId="ok", orderLinkId=row.link_id)
        self.broker.submit_testnet_ioc.side_effect = send
        out = self.submit()
        self.assertEqual(out.outcome, "submitted")
        self.assertEqual(out.intent.phase, "unresolved")
        a = self.broker.submit_testnet_ioc.call_args.kwargs
        self.assertLessEqual(float(a["qty"]) * float(a["price"]), 50)
        self.assertEqual((float(a["stop"]), float(a["target"])), (98., 106.))
        self.assertEqual(self.submit().outcome, "duplicate")
        self.broker.submit_testnet_ioc.assert_called_once()

    def test_timeout_remains_blocked_across_restart_and_reconciliation_is_read_only(self):
        self.broker.submit_testnet_ioc.side_effect = TimeoutError()
        out = self.submit()
        self.assertEqual(out.outcome, "unknown")
        self.store = IntentStore(self.path / "testnet_intents.sqlite")
        self.gw = self.build()
        self.assertEqual(self.submit().intent.link_id, out.intent.link_id)
        with self.assertRaises(IntentConflict):
            self.submit(request_id="click-2")
        self.broker.reconcile_order.return_value = VenueReceipt(
            "filled", "matched_executions", "realtime", "test-1", out.intent.qty,
            execution_details_verified=True)
        fresh = self.gw.recovery.refresh(owner=42, request_id="click-1")
        self.assertEqual(fresh.phase, "resolved")
        with self.assertRaises(IntentConflict):
            self.submit(request_id="click-2")
        self.broker.submit_testnet_ioc.assert_called_once()

    def test_changed_confirmation_owner_or_mode_never_calls_write(self):
        with self.assertRaises(Denied):
            self.submit(approved=False)
        with self.assertRaises(Denied):
            self.submit(owner=43)
        self.s.mode = "live"
        with self.assertRaises(Denied):
            self.submit()
        self.broker.submit_testnet_ioc.assert_not_called()

    def test_wrong_subaccount_or_unarmed_gateway_never_calls_write(self):
        with self.assertRaises(Denied):
            self.build(armed=False)
        with self.assertRaises(Denied):
            self.build(account="testnet:888")
        self.broker.isolated_testnet_account.return_value = "testnet:888"
        with self.assertRaises(Denied):
            self.submit()
        self.broker.submit_testnet_ioc.assert_not_called()

    def test_shared_limits_kill_file_zero_daily_cap_and_stale_data(self):
        self.risk.kill_file.touch()
        with self.assertRaises(Denied):
            self.submit()
        self.risk.kill_file.unlink()
        self.s.risk.max_orders_per_day = 0
        with self.assertRaises(Denied):
            self.submit()
        self.s.risk.max_orders_per_day = 3
        with self.assertRaises(Denied):
            self.submit(bar_closed_ms=int(time.time() * 1000) - 99_000_000)
        self.broker.submit_testnet_ioc.assert_not_called()

    def test_position_open_order_or_insufficient_margin_refuses(self):
        self.broker.positions.return_value = [object()]
        with self.assertRaises(Denied):
            self.submit()
        self.broker.positions.return_value = []
        self.broker.open_orders.return_value = [{"orderId": "still-open"}]
        with self.assertRaises(Denied):
            self.submit()
        self.broker.open_orders.return_value = []
        self.broker.available_balance.return_value = 1.
        with self.assertRaises(Denied):
            self.submit()
        self.broker.submit_testnet_ioc.assert_not_called()


class SdkTest(TestCase):
    def _sdk(self):
        return BybitExchange(KEY, SECRET, True, isolated_testnet=True)

    @staticmethod
    def _params():
        return dict(symbol="ETHUSDT", side="Buy", qty=".1", price="100", stop="98", target="106",
                    order_link_id="test-intent")

    def test_exact_sdk_never_sends_twice_on_retryable_venue_response(self):
        broker = self._sdk()
        reply = Mock(status_code=200, headers={})
        reply.json.return_value = dict(retCode=10002, retMsg="synthetic retryable response", result={})
        broker.http.client.send = Mock(return_value=reply)
        with self.assertRaises(Exception):
            broker.submit_testnet_ioc(**self._params())
        broker.http.client.send.assert_called_once()
        req = broker.http.client.send.call_args.args[0]
        self.assertEqual(req.url, "https://api-testnet.bybit.com/v5/order/create")
        data = json.loads(req.body)
        self.assertEqual((data["orderType"], data["timeInForce"], data["orderLinkId"]),
                         ("Limit", "IOC", "test-intent"))
        self.assertEqual(data["stopLoss"], "98")
        self.assertEqual(broker.http.client.max_redirects, 0)

    def test_subaccount_authority_and_wallet_permissions_are_enforced(self):
        broker = self._sdk()
        info = dict(userID=456, isMaster=False, readOnly=0, permissions={"Wallet": [], "ContractTrade": ["Order"]})
        broker.key_permissions = Mock(return_value=info)
        self.assertEqual(broker.isolated_testnet_account(), ACCOUNT)
        for data in [dict(info, isMaster=True), dict(info, readOnly=1),
                     dict(info, permissions={"Wallet": ["Withdraw"], "ContractTrade": ["Order"]})]:
            broker.key_permissions.return_value = data
            with self.assertRaises(ExchangeError):
                broker.isolated_testnet_account()

    def test_sdk_denies_unarmed_or_redirected_transport_before_any_request(self):
        raw = BybitExchange(KEY, SECRET, True)
        raw.http.place_order = Mock()
        with self.assertRaises(ExchangeError):
            raw.submit_testnet_ioc(**self._params())
        raw.http.place_order.assert_not_called()
        b = self._sdk()
        b.http.endpoint = "https://api.bybit.com"
        b.http.place_order = Mock()
        with self.assertRaises(ExchangeError):
            b.submit_testnet_ioc(**self._params())
        b.http.place_order.assert_not_called()
