"""AUDITOR: журнал всех решений и ордеров + состояние «тормозов» (SQLite)."""
from __future__ import annotations

from contextlib import contextmanager

import json
import sqlite3
import threading
import time
from pathlib import Path


class Journal:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.RLock()
        self._transactions = 0
        with self.lock:
            self.db.executescript("""
            create table if not exists kv(k text primary key, v text);
            create table if not exists events(id integer primary key, ts real, kind text, symbol text, data text);
            create index if not exists events_kind on events(kind, id);
            """)
            self._commit()

    def _commit(self):
        if not self._transactions:
            self.db.commit()

    @contextmanager
    def transaction(self):
        """Serialize a set of journal changes and roll them back together on failure."""
        with self.lock:
            name = f"journal_{self._transactions}"
            self.db.execute(f"SAVEPOINT {name}")
            self._transactions += 1
            try:
                yield
                self.db.execute(f"RELEASE SAVEPOINT {name}")
            except BaseException:
                self.db.execute(f"ROLLBACK TO SAVEPOINT {name}")
                self.db.execute(f"RELEASE SAVEPOINT {name}")
                raise
            finally:
                self._transactions -= 1

    def get(self, k: str, default=None):
        with self.lock:
            r = self.db.execute("select v from kv where k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, k: str, v) -> None:
        with self.lock:
            self.db.execute("insert or replace into kv values(?,?)", (k, json.dumps(v)))
            self._commit()

    def log(self, kind: str, symbol: str = "", **data) -> None:
        with self.lock:
            self.db.execute("insert into events(ts,kind,symbol,data) values(?,?,?,?)",
                            (time.time(), kind, symbol, json.dumps(data, ensure_ascii=False, default=str)))
            self._commit()

    def recent(self, kinds: tuple[str, ...], limit: int = 10) -> list[tuple]:
        q = f"select ts,kind,symbol,data from events where kind in ({','.join('?' * len(kinds))}) order by id desc limit ?"
        with self.lock:
            return self.db.execute(q, (*kinds, limit)).fetchall()

    def count_today(self, kind: str) -> int:
        day0 = time.time() - (time.time() % 86400)
        with self.lock:
            return self.db.execute("select count(*) from events where kind=? and ts>=?", (kind, day0)).fetchone()[0]
