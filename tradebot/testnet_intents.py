"""Durable testnet intent and recovery. This module cannot place orders."""
from contextlib import contextmanager, closing
from dataclasses import dataclass
from decimal import Decimal
import re
import secrets
import sqlite3

from .venue_receipt import VenueReceipt

_ACCOUNT = re.compile(r"testnet:[A-Za-z0-9_-]{1,80}", re.ASCII)
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
_ORDER_ID = re.compile(r"[A-Za-z0-9_-]{1,36}", re.ASCII)
_SYMBOL = re.compile(r"[A-Z0-9]{1,24}USDT", re.ASCII)
_DECIMAL = re.compile(r"[0-9]{1,20}(?:\.[0-9]{1,18})?", re.ASCII)
_TERMINAL = frozenset({"filled", "cancelled", "rejected"})


class IntentConflict(RuntimeError):
    pass


def _decimal(q):
    if not isinstance(q, str) or not _DECIMAL.fullmatch(q):
        raise ValueError("quantity must be a nonnegative decimal string")
    return Decimal(q)


@dataclass(frozen=True)
class Intent:
    owner: int
    account: str
    request_id: str
    symbol: str
    side: str
    qty: str
    reduce_only: int
    link_id: str
    phase: str
    latest_state: str
    venue_order_id: str | None
    filled_qty: str | None


class IntentStore:
    def __init__(self, path):
        self.path = path
        with self._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS order_intents (
                owner INTEGER NOT NULL, account TEXT NOT NULL, request_id TEXT NOT NULL,
                symbol TEXT NOT NULL, side TEXT NOT NULL, qty TEXT NOT NULL,
                reduce_only INTEGER NOT NULL CHECK(reduce_only IN (0,1)),
                link_id TEXT NOT NULL UNIQUE,
                phase TEXT NOT NULL CHECK(phase IN ('unresolved','resolved')),
                latest_state TEXT NOT NULL, venue_order_id TEXT, filled_qty TEXT,
                PRIMARY KEY(account, request_id)
            )""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_unresolved_per_account
                         ON order_intents(account) WHERE phase='unresolved'""")

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextmanager
    def _write(self):
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def _scope(owner, account, request_id):
        if (type(owner) is not int or not 0 < owner < 2**63 or not isinstance(account, str)
                or not _ACCOUNT.fullmatch(account) or not isinstance(request_id, str)
                or not _ID.fullmatch(request_id)):
            raise ValueError("invalid owner, testnet account or request id")

    @staticmethod
    def _find(db, owner, account, request_id):
        row = db.execute("SELECT * FROM order_intents WHERE owner=? AND account=? AND request_id=?",
                         (owner, account, request_id)).fetchone()
        return Intent(**dict(row)) if row else None

    def get(self, *, owner, account, request_id):
        self._scope(owner, account, request_id)
        with closing(self._connect()) as db:
            return self._find(db, owner, account, request_id)

    def reserve(self, *, owner, account, request_id, symbol, side, qty, reduce_only, one_shot=False):
        """Persist a request before any future dispatch. False means do not dispatch."""
        self._scope(owner, account, request_id)
        quantity = _decimal(qty)
        if (not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol) or side not in ("Buy", "Sell")
                or quantity <= 0 or type(reduce_only) is not bool):
            raise ValueError("invalid immutable order intent")
        # No normalization via the current Decimal context: preserve all input digits.
        qty = format(quantity, "f")
        with self._write() as db:
            found = self._find(db, owner, account, request_id)
            if found:
                if (found.symbol, found.side, _decimal(found.qty), found.reduce_only) != (
                        symbol, side, quantity, int(reduce_only)):
                    raise IntentConflict("request id reused with different order terms")
                return found, False
            if one_shot and db.execute("SELECT 1 FROM order_intents WHERE account=? LIMIT 1", (account,)).fetchone():
                raise IntentConflict("this isolated testnet account has already used its smoke submission")
            # The unique partial index serializes the venue account even across processes
            # or operators. No TTL turns ambiguous orders into permission to trade.
            key = "bt-" + secrets.token_hex(16)
            try:
                db.execute("""INSERT INTO order_intents VALUES (?,?,?,?,?,?,?,?, 'unresolved','unknown',NULL,NULL)""",
                           (owner, account, request_id, symbol, side, qty, int(reduce_only), key))
            except sqlite3.IntegrityError as exc:
                raise IntentConflict("account has an unresolved or conflicting request") from exc
            return self._find(db, owner, account, request_id), True

    def _record_observation(self, before, receipt):
        if receipt.state == "unknown":
            return self.get(owner=before.owner, account=before.account, request_id=before.request_id)
        observed_qty = _decimal(receipt.filled_qty)
        requested_qty = _decimal(before.qty)
        if (receipt.state not in {"open", "partial"} | _TERMINAL or not isinstance(receipt.order_id, str)
                or not _ORDER_ID.fullmatch(receipt.order_id) or observed_qty > requested_qty
                or (receipt.state == "filled" and observed_qty != requested_qty)
                or (receipt.state == "partial" and not 0 < observed_qty < requested_qty)
                or (receipt.state in {"open", "rejected"} and observed_qty != 0)):
            raise IntentConflict("invalid venue observation")
        with self._write() as db:
            current = self._find(db, before.owner, before.account, before.request_id)
            if not current or current.link_id != before.link_id:
                raise IntentConflict("intent changed during reconciliation")
            if current.venue_order_id and current.venue_order_id != receipt.order_id:
                raise IntentConflict("venue order id changed during reconciliation")
            if current.phase == "resolved":
                return current
            if current.filled_qty is not None and observed_qty < _decimal(current.filled_qty):
                return current  # delayed status cannot lower already observed filled quantity
            # A terminal order whose trades have not been matched remains blocking.
            resolved = receipt.state in _TERMINAL and (observed_qty == 0 or receipt.execution_details_verified)
            if current.latest_state in _TERMINAL and receipt.state != current.latest_state:
                return current  # never replace terminal evidence with a late open/partial update
            db.execute("""UPDATE order_intents SET phase=?, latest_state=?, venue_order_id=?, filled_qty=?
                          WHERE owner=? AND account=? AND request_id=?""",
                       ("resolved" if resolved else "unresolved", receipt.state, receipt.order_id,
                        format(observed_qty, "f"), before.owner, before.account, before.request_id))
            return self._find(db, before.owner, before.account, before.request_id)


class TestnetRecovery:
    """Bind a trusted testnet account adapter to one journal scope, never to request input."""
    __test__ = False

    def __init__(self, store, broker, *, account):
        if (getattr(broker, "testnet", False) is not True or not isinstance(account, str)
                or not _ACCOUNT.fullmatch(account)):
            raise ValueError("an explicit testnet account is required")
        self.store, self.broker, self.account = store, broker, account

    def refresh(self, *, owner, request_id):
        before = self.store.get(owner=owner, account=self.account, request_id=request_id)
        if before is None:
            raise IntentConflict("intent not found")
        if before.phase == "resolved":
            return before
        result = self.broker.reconcile_order(symbol=before.symbol, order_link_id=before.link_id,
                                            side=before.side, expected_qty=before.qty,
                                            reduce_only=bool(before.reduce_only))
        if not isinstance(result, VenueReceipt):
            raise IntentConflict("invalid broker receipt")
        return self.store._record_observation(before, result)
