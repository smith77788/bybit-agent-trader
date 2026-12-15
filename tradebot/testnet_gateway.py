"""Supervised, single-order Testnet smoke gateway. Not registered as an app route."""
from dataclasses import dataclass
from decimal import Decimal
import math
import time

from .exchange import BybitExchange
from .risk import RiskManager
from .testnet_intents import Intent, IntentConflict, TestnetRecovery


class Denied(RuntimeError):
    pass


@dataclass(frozen=True)
class Submission:
    intent: Intent
    outcome: str  # duplicate | submitted | unknown; never means filled


def _plain(value):
    return format(Decimal(str(value)), "f")


class TestnetGateway:
    """Bind a trusted isolated venue account and one operator before any calls."""
    __test__ = False
    MAX_ENTRY_USDT = 50.0

    def __init__(self, *, store, exchange, risk, owner, account, armed=False):
        if (armed is not True or type(owner) is not int or owner <= 0
                or not isinstance(exchange, BybitExchange) or exchange.testnet is not True
                or getattr(exchange, "_isolated_testnet", False) is not True
                or not isinstance(risk, RiskManager) or risk.s.mode != "testnet"
                or risk.s.allowed_user_ids != {owner}):
            raise Denied("explicit isolated Testnet and one configured operator are required")
        if not isinstance(account, str) or account != exchange.isolated_testnet_account():
            raise Denied("the key does not belong to the configured Testnet subaccount")
        self.store, self.exchange, self.risk, self.owner, self.account = store, exchange, risk, owner, account
        self.recovery = TestnetRecovery(store, exchange, account=account)

    def _authorize(self, owner):
        if (type(owner) is not int or owner != self.owner or self.risk.s.mode != "testnet"
                or self.exchange.testnet is not True or self.risk.s.allowed_user_ids != {self.owner}):
            raise Denied("isolated Testnet authorization changed")

    def submit(self, *, owner, request_id, signal, bar_closed_ms, committee_mult, approved=False):
        self._authorize(owner)
        if approved is not True:
            raise Denied("operator confirmation is required")
        already = self.store.get(owner=owner, account=self.account, request_id=request_id)
        if already is not None:
            if (already.symbol, already.side) != (signal.symbol, signal.side):
                raise IntentConflict("request id reused with different order terms")
            return Submission(already, "duplicate")

        if type(bar_closed_ms) is not int:
            raise Denied("a closed candle timestamp is required")
        if self.risk.halted or self.risk.paused_reason():
            raise Denied("risk is paused")

        if self.exchange.isolated_testnet_account() != self.account:
            raise Denied("the Testnet subaccount changed")
        # Only an isolated, flat account is eligible. Do not try to cancel or close anything.
        if self.exchange.positions() or self.exchange.open_orders():
            raise Denied("the isolated account is not flat")
        equity = self.exchange.equity()
        avail = self.exchange.available_balance()
        if not math.isfinite(avail) or avail <= 0 or not math.isfinite(equity) or equity <= 0:
            raise Denied("account equity or available balance is unavailable")
        self.risk.update_equity(equity)
        inst = self.exchange.instrument(signal.symbol)
        if inst.symbol != signal.symbol or inst.status != "Trading":
            raise Denied("instrument is not tradeable")
        quote = self.exchange.last_price(signal.symbol)
        if not math.isfinite(quote) or quote <= 0:
            raise Denied("market reference price is unavailable")

        # Recheck size and stop at the exact IOC limit. Bound how far the tick may
        # be from the current reference, without converting to a market order.
        price = inst.round_price(quote)
        if not math.isfinite(price) or price <= 0 or abs(price - quote) > inst.tick:
            raise Denied("invalid price tick")
        age = (time.time() * 1000 - bar_closed_ms) / 60000
        plan, _ = self.risk.plan(signal, equity, inst, [], committee_mult, price, age)
        if not plan or not math.isfinite(plan.qty) or plan.qty <= 0:
            raise Denied("the shared risk manager rejected the order")
        # At most one small smoke order per journal and venue scope. Never change
        # exchange leverage or risk limits. The existing account must be dedicated.
        cap = min(self.MAX_ENTRY_USDT, avail) / max(price, plan.stop)
        qty = inst.round_qty(min(plan.qty, cap))
        if (not math.isfinite(qty) or qty <= 0 or qty > cap or qty > plan.qty
                or qty < inst.min_qty or qty * price < inst.min_notional):
            raise Denied("the isolated notional cap does not fit the venue lot")
        self._authorize(owner)
        if self.risk.halted or self.risk.paused_reason():
            raise Denied("risk was paused before reservation")
        intent, created = self.store.reserve(owner=owner, account=self.account, request_id=request_id,
                                             symbol=plan.symbol, side=plan.side, qty=_plain(qty),
                                             reduce_only=False, one_shot=True)
        if not created:
            return Submission(intent, "duplicate")

        # Crash/timeout after reservation is deliberately ambiguous and blocking.
        # The same request can only be read back, never sent by a second worker.
        self._authorize(owner)
        if (self.risk.halted or self.risk.paused_reason()
                or not 0 <= (time.time() * 1000 - bar_closed_ms) / 60000 <= self.risk.L.max_data_age_min):
            raise Denied("risk or market data changed after reservation; reconcile this intent")
        try:
            ack = self.exchange.submit_testnet_ioc(symbol=intent.symbol, side=intent.side,
                qty=intent.qty, price=_plain(price), stop=_plain(plan.stop), target=_plain(plan.t2),
                order_link_id=intent.link_id)
        except Exception:
            return Submission(intent, "unknown")
        if (not isinstance(ack, dict) or ack.get("orderLinkId") != intent.link_id
                or not isinstance(ack.get("orderId"), str) or not ack["orderId"]):
            return Submission(intent, "unknown")
        return Submission(intent, "submitted")
