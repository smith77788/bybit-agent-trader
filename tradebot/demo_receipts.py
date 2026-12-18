"""Durable admission and lookup for manual Paper confirmations.

This SQLite database and Paper's state file are separate. A committed claim
with no terminal result is unresolved, not failed or safe to retry. The caller
may mark rejected only with pre-mutation proof, and executed only after the
simulator and its journal have acknowledged the operation.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class DemoReceipt:
    state: Literal["unresolved", "executed", "rejected"]
    claimed_at: float
    settled_at: float | None
    price: str | None


class DemoReceipts:
    def __init__(self, path: Path):
        self.path = path
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS manual_demo_receipts (
                    owner INTEGER NOT NULL CHECK (owner > 0),
                    token_digest BLOB NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('unresolved','executed','rejected')),
                    claimed_at REAL NOT NULL,
                    settled_at REAL,
                    price TEXT,
                    PRIMARY KEY (owner, token_digest),
                    CHECK ((state = 'unresolved' AND settled_at IS NULL AND price IS NULL)
                        OR (state = 'executed' AND settled_at IS NOT NULL AND price IS NOT NULL)
                        OR (state = 'rejected' AND settled_at IS NOT NULL AND price IS NULL))
                );
                CREATE UNIQUE INDEX IF NOT EXISTS manual_demo_one_unresolved
                ON manual_demo_receipts(owner) WHERE state = 'unresolved';
            """)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=2)

    @staticmethod
    def _key(owner: int, token: str) -> tuple[int, bytes]:
        if type(owner) is not int or not 0 < owner <= 2**63 - 1:
            raise ValueError("expected validated Telegram owner id")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", token):
            raise ValueError("invalid manual demo token")
        return owner, hashlib.sha256(token.encode("ascii")).digest()

    def claim(self, owner: int, token: str) -> Literal["claimed", "already_claimed", "owner_unresolved"]:
        """Claim before running any order evaluation that could mutate Paper."""
        key = self._key(owner, token)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM manual_demo_receipts WHERE owner=? AND token_digest=?", key
            ).fetchone():
                return "already_claimed"
            if db.execute(
                "SELECT 1 FROM manual_demo_receipts WHERE owner=? AND state='unresolved'", (owner,)
            ).fetchone():
                return "owner_unresolved"
            db.execute(
                "INSERT INTO manual_demo_receipts(owner, token_digest, state, claimed_at)"
                " VALUES (?, ?, 'unresolved', ?)", (*key, time.time())
            )
            return "claimed"

    def read(self, owner: int, token: str) -> DemoReceipt | None:
        """Use only after authentication; never substitute an owner from client input."""
        key = self._key(owner, token)
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            row = db.execute(
                "SELECT state, claimed_at, settled_at, price"
                " FROM manual_demo_receipts WHERE owner=? AND token_digest=?", key
            ).fetchone()
        return DemoReceipt(*row) if row else None

    def settle_rejected(self, owner: int, token: str) -> bool:
        """Settle only after affirmative proof no execution occurred."""
        return self._settle(owner, token, "rejected", None)

    def settle_executed(self, owner: int, token: str, price: str) -> bool:
        """Settle only after the simulator and journal returned successfully."""
        try:
            if not isinstance(price, str) or len(price) > 48:
                raise ValueError("invalid execution price")
            value = Decimal(price)
            if not value.is_finite() or value <= 0:
                raise ValueError("invalid execution price")
        except InvalidOperation:
            raise ValueError("invalid execution price") from None
        return self._settle(owner, token, "executed", price)

    def _settle(self, owner: int, token: str, state: str, price: str | None) -> bool:
        key = self._key(owner, token)
        with closing(self._connect()) as db, db:
            cur = db.execute(
                "UPDATE manual_demo_receipts SET state=?, settled_at=?, price=?"
                " WHERE owner=? AND token_digest=? AND state='unresolved'",
                (state, time.time(), price, *key),
            )
            return cur.rowcount == 1
