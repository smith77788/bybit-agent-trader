"""Подключение к Bybit (USDT-перпетуалы, category=linear) и бумажный (paper) брокер.

BybitExchange: реальный mainnet или testnet через официальный SDK pybit.
PaperExchange: настоящие рыночные данные Bybit, но сделки только виртуальные (для прогона перед реальными деньгами).
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from pybit.exceptions import FailedRequestError

from .indicators import Candle

CATEGORY = "linear"


@dataclass
class Instrument:
    symbol: str
    qty_step: float
    min_qty: float
    tick: float
    min_notional: float = 5.0

    def round_qty(self, q: float) -> float:
        steps = math.floor(q / self.qty_step + 1e-9)
        return round(steps * self.qty_step, 10)

    def round_price(self, p: float) -> float:
        return round(round(p / self.tick) * self.tick, 10)


@dataclass
class Position:
    symbol: str
    side: str          # Buy | Sell
    qty: float
    entry: float
    stop: float
    take_profit: float
    unrealized: float = 0.0
    t1: float = 0.0
    be_moved: bool = False
    opened: int = 0    # время открытия, мс
    entry_fee: float | None = None  # None у старых бумажных позиций


class ExchangeError(RuntimeError):
    pass


BYBIT_DENIED = ("Bybit отклонил запрос (HTTP 403). Возможны лимит IP или ограничение доступа. "
                "Проверьте регион и исходящий IP Railway.")


class CandlesUnavailable(ExchangeError):
    def __init__(self, seconds: int):
        self.seconds = seconds
        super().__init__(f"{BYBIT_DENIED} Запросы свечей на паузе ещё {seconds} с.")


EXCHANGE_BUSY = "Биржа Bybit сейчас не отвечает или ограничила частоту запросов. Данные обновятся через несколько секунд."


def exchange_unreachable(exc: BaseException) -> bool:
    """Временный сбой связи с Bybit: таймаут, обрыв, лимит частоты, «retries exceeded». Не ошибка кода."""
    import requests
    from pybit.exceptions import InvalidRequestError
    if isinstance(exc, (requests.exceptions.RequestException, TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, FailedRequestError):
        return True
    if isinstance(exc, InvalidRequestError):
        return getattr(exc, "status_code", None) in (10006, 10016, 10018) or "rate limit" in str(exc).lower()
    return False


def denied(exc: Exception) -> bool:
    return isinstance(exc, CandlesUnavailable) or (isinstance(exc, FailedRequestError) and exc.status_code == 403)


def _fmt(x: float) -> str:
    return f"{x:.10f}".rstrip("0").rstrip(".")


class BybitExchange:
    def __init__(self, key: str = "", secret: str = "", testnet: bool = False):
        from pybit.unified_trading import HTTP  # официальный SDK Bybit
        self.testnet = testnet
        self.http = HTTP(testnet=testnet, api_key=key or None, api_secret=secret or None,
                         recv_window=10000, max_retries=3, retry_delay=2)
        self._instruments: dict[str, Instrument] = {}
        self._kline_lock = threading.Lock()
        self._kline_retry_at = 0.0
        self._init_caches()

    # ---------- короткий кэш публичных данных ----------
    # Один экран Mini App, сопровождение позиций, автотрейд и сканер спрашивают одни и те же цены и свечи
    # почти одновременно. Без кэша каждый такой вопрос — отдельный поход на биржу (~250 мс) и лишний
    # расход лимита запросов Bybit. Кэш живёт секунды, поэтому решения по-прежнему идут по свежим данным.
    PRICE_TTL = 2.0
    TICKERS_TTL = 2.0
    CANDLES_TTL = {"1": 2.0}
    CANDLES_TTL_DEFAULT = 5.0

    def _init_caches(self):
        self._memo: dict = {}
        self._memo_guard = threading.Lock()
        self._memo_locks: dict = {}

    def _remember(self, key, ttl: float, fetch):
        """Вернуть свежее значение из кэша или получить его один раз для всех одновременных вызовов."""
        if not hasattr(self, "_memo"):
            self._init_caches()
        hit = self._memo.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        with self._memo_guard:
            lock = self._memo_locks.setdefault(key, threading.Lock())
        with lock:
            hit = self._memo.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
            value = fetch()
            if len(self._memo) > 256:
                now = time.monotonic()
                for k in [k for k, v in self._memo.items() if v[0] <= now]:
                    self._memo.pop(k, None)
            self._memo[key] = (time.monotonic() + ttl, value)
            return value

    def _klines(self, **params):
        # Пауза только для истории свечей. Не задерживаем закрытие позиций и отмену ордеров.
        with self._kline_lock:
            remaining = math.ceil(self._kline_retry_at - time.monotonic())
            if remaining > 0:
                raise CandlesUnavailable(remaining)
            try:
                return self._ok(self.http.get_kline(**params))["list"]
            except FailedRequestError as exc:
                if not denied(exc):
                    raise
                delay = 600
                retry = (exc.resp_headers or {}).get("Retry-After", "")
                if str(retry).isdigit():
                    delay = max(delay, int(retry))
                self._kline_retry_at = time.monotonic() + delay
                raise CandlesUnavailable(delay) from exc

    # ---------- рыночные данные (публичные) ----------
    def candles(self, symbol: str, interval: str, limit: int = 400, end_ms: int | None = None) -> list[Candle]:
        if end_ms is not None:     # история для бэктеста не кэшируется
            return self._candles(symbol, interval, limit, end_ms)
        ttl = self.CANDLES_TTL.get(interval, self.CANDLES_TTL_DEFAULT)
        rows = self._remember(("candles", symbol, interval, limit), ttl,
                              lambda: self._candles(symbol, interval, limit, None))
        return list(rows)

    def _candles(self, symbol: str, interval: str, limit: int, end_ms: int | None) -> list[Candle]:
        out: list[Candle] = []
        end = end_ms
        while len(out) < limit:
            kw = dict(category=CATEGORY, symbol=symbol, interval=interval, limit=min(1000, limit - len(out)))
            if end:
                kw["end"] = end
            rows = self._klines(**kw)
            if not rows:
                break
            batch = [Candle(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in rows]
            out = batch[::-1] + out if out else batch[::-1]
            end = int(rows[-1][0]) - 1
            if len(rows) < kw["limit"]:
                break
        out.sort(key=lambda c: c.ts)
        dedup = {c.ts: c for c in out}
        return [dedup[k] for k in sorted(dedup)][-limit:]

    def last_price(self, symbol: str) -> float:
        hit = getattr(self, "_memo", {}).get(("tickers",))
        if hit and hit[0] > time.monotonic():   # свежий общий список тикеров уже есть — без похода на биржу
            for t in hit[1]:
                if t.get("symbol") == symbol and t.get("lastPrice"):
                    return float(t["lastPrice"])

        def fetch():
            r = self._ok(self.http.get_tickers(category=CATEGORY, symbol=symbol))["list"][0]
            return float(r["lastPrice"])
        return self._remember(("price", symbol), self.PRICE_TTL, fetch)

    def funding_rate(self, symbol: str) -> float | None:
        try:
            r = self._ok(self.http.get_tickers(category=CATEGORY, symbol=symbol))["list"][0]
            return float(r.get("fundingRate") or 0)
        except Exception:
            return None

    def instrument(self, symbol: str) -> Instrument:
        if symbol not in self._instruments:
            r = self._ok(self.http.get_instruments_info(category=CATEGORY, symbol=symbol))["list"][0]
            lot, pf = r["lotSizeFilter"], r["priceFilter"]
            self._instruments[symbol] = Instrument(symbol, float(lot["qtyStep"]), float(lot["minOrderQty"]),
                                                   float(pf["tickSize"]), float(lot.get("minNotionalValue") or 5))
        return self._instruments[symbol]

    # ---------- аккаунт (приватные) ----------
    def key_permissions(self) -> dict:
        return self._ok(self.http.get_api_key_information())

    def equity(self) -> float:
        r = self._ok(self.http.get_wallet_balance(accountType="UNIFIED"))["list"][0]
        return float(r["totalEquity"])

    def positions(self) -> list[Position]:
        rows = self._ok(self.http.get_positions(category=CATEGORY, settleCoin="USDT"))["list"]
        out = []
        for p in rows:
            if float(p.get("size") or 0) == 0:
                continue
            out.append(Position(p["symbol"], p["side"], float(p["size"]), float(p["avgPrice"]),
                                float(p.get("stopLoss") or 0), float(p.get("takeProfit") or 0),
                                float(p.get("unrealisedPnl") or 0)))
        return out

    def ensure_leverage(self, symbol: str, lev: int) -> None:
        try:
            self.http.set_leverage(category=CATEGORY, symbol=symbol, buyLeverage=str(lev), sellLeverage=str(lev))
        except Exception as e:  # 110043 = плечо уже такое
            if "110043" not in str(e):
                raise

    def market_order(self, symbol: str, side: str, qty: float, stop: float, take_profit: float, link_id: str) -> dict:
        """Рыночный ордер со стоп-лоссом и тейк-профитом, которые хранятся на стороне биржи."""
        if stop <= 0:
            raise ExchangeError("ордер без стопа запрещён")
        r = self.http.place_order(category=CATEGORY, symbol=symbol, side=side, orderType="Market", qty=_fmt(qty),
                                  stopLoss=_fmt(stop), takeProfit=_fmt(take_profit), tpslMode="Full",
                                  slTriggerBy="MarkPrice", tpTriggerBy="LastPrice", orderLinkId=link_id,
                                  positionIdx=0)
        return self._ok(r)

    def move_stop(self, symbol: str, stop: float) -> None:
        self._ok(self.http.set_trading_stop(category=CATEGORY, symbol=symbol, stopLoss=_fmt(stop),
                                            tpslMode="Full", positionIdx=0))

    def cancel_all(self) -> None:
        # только обычные заявки: стоп-лоссы/тейки позиций остаются на бирже
        self.http.cancel_all_orders(category=CATEGORY, settleCoin="USDT", orderFilter="Order")

    def close_all(self) -> list[str]:
        done = []
        for p in self.positions():
            side = "Sell" if p.side == "Buy" else "Buy"
            self._ok(self.http.place_order(category=CATEGORY, symbol=p.symbol, side=side, orderType="Market",
                                           qty=_fmt(p.qty), reduceOnly=True, positionIdx=0))
            done.append(p.symbol)
        return done

    def closed_pnl(self, limit: int = 20) -> list[dict]:
        return self._ok(self.http.get_closed_pnl(category=CATEGORY, limit=limit))["list"]

    # ---------- расширенные действия для агента-трейдера
    def tickers(self) -> list[dict]:
        return self._remember(("tickers",), self.TICKERS_TTL,
                              lambda: self._ok(self.http.get_tickers(category=CATEGORY))["list"])

    def orderbook(self, symbol: str, depth: int = 25) -> dict:
        return self._ok(self.http.get_orderbook(category=CATEGORY, symbol=symbol, limit=depth))

    def available_balance(self) -> float:
        r = self._ok(self.http.get_wallet_balance(accountType="UNIFIED"))["list"][0]
        return float(r.get("totalAvailableBalance") or 0)

    def open_orders(self) -> list[dict]:
        return self._ok(self.http.get_open_orders(category=CATEGORY, settleCoin="USDT"))["list"]

    def place(self, symbol: str, side: str, qty: float, order_type: str = "Market", price: float | None = None,
              stop: float | None = None, take_profit: float | None = None, reduce_only: bool = False,
              link_id: str = "") -> dict:
        kw = dict(category=CATEGORY, symbol=symbol, side=side, orderType=order_type, qty=_fmt(qty), positionIdx=0)
        if order_type == "Limit":
            kw["price"] = _fmt(price)
            kw["timeInForce"] = "GTC"
        if reduce_only:
            kw["reduceOnly"] = True
        if stop:
            kw.update(stopLoss=_fmt(stop), slTriggerBy="MarkPrice", tpslMode="Full")
        if take_profit:
            kw.update(takeProfit=_fmt(take_profit), tpTriggerBy="LastPrice", tpslMode="Full")
        if link_id:
            kw["orderLinkId"] = link_id
        return self._ok(self.http.place_order(**kw))

    def cancel_order(self, symbol: str, order_id: str) -> dict:
        return self._ok(self.http.cancel_order(category=CATEGORY, symbol=symbol, orderId=order_id))

    def set_tpsl(self, symbol: str, stop: float | None, take_profit: float | None) -> None:
        kw = dict(category=CATEGORY, symbol=symbol, tpslMode="Full", positionIdx=0)
        if stop:
            kw["stopLoss"] = _fmt(stop)
        if take_profit:
            kw["takeProfit"] = _fmt(take_profit)
        self._ok(self.http.set_trading_stop(**kw))

    def close_position(self, symbol: str) -> bool:
        for p in self.positions():
            if p.symbol == symbol:
                self.place(symbol, "Sell" if p.side == "Buy" else "Buy", p.qty, reduce_only=True)
                return True
        return False

    def set_leverage_exact(self, symbol: str, lev: float) -> None:
        try:
            self._ok(self.http.set_leverage(category=CATEGORY, symbol=symbol, buyLeverage=_fmt(lev),
                                            sellLeverage=_fmt(lev)))
        except Exception as e:
            if "110043" not in str(e):
                raise

    def query(self, method: str, params: dict) -> dict:
        return self._ok(getattr(self.http, method)(**params))

    @staticmethod
    def _ok(resp: dict) -> dict:
        if not isinstance(resp, dict) or resp.get("retCode", 0) != 0:
            raise ExchangeError(f"Bybit: {resp.get('retCode')} {resp.get('retMsg')}" if isinstance(resp, dict) else str(resp))
        return resp.get("result", {})


class PaperExchange:
    """Виртуальный счёт поверх настоящих котировок. Стопы и тейки проверяются по high/low свечей."""

    def __init__(self, market: BybitExchange, state_file: Path, start_equity: float, fee_bps: float):
        self.m = market
        self.file = state_file
        self.fee = fee_bps / 1e4
        self.lock = threading.Lock()
        if state_file.is_file():
            s = json.loads(state_file.read_text())
            self.cash = s["cash"]
            self.pos = {k: Position(**v) for k, v in s["pos"].items()}
            self.closed = s.get("closed", [])
            self.last_check = s.get("last_check", int(time.time() * 1000))
        else:
            self.cash, self.pos, self.closed = start_equity, {}, []
            self.last_check = int(time.time() * 1000)
            self._save()

    def _save(self):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            # Publish a complete snapshot only after the new file is flushed.
            # The temporary file is on the same filesystem as the ledger.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.file.parent,
                                             prefix="." + self.file.name + ".", delete=False) as stream:
                temp = Path(stream.name)
                json.dump({"cash": self.cash, "pos": {k: asdict(v) for k, v in self.pos.items()},
                           "closed": self.closed[-200:], "last_check": self.last_check}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.file)
        except Exception:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    @contextmanager
    def _persist_change(self):
        """Use under self.lock. Roll back if the replacement cannot commit."""
        previous = self.cash, {k: replace(p) for k, p in self.pos.items()}, self.closed.copy(), self.last_check
        try:
            yield
            self._save()
        except Exception:
            self.cash, self.pos, self.closed, self.last_check = previous
            raise

    # данные делегируются настоящей бирже
    def candles(self, *a, **k):
        return self.m.candles(*a, **k)

    def last_price(self, s):
        return self.m.last_price(s)

    def funding_rate(self, s):
        return self.m.funding_rate(s)

    def instrument(self, s):
        return self.m.instrument(s)

    def key_permissions(self):
        return {"paper": True}

    def ensure_leverage(self, *a):
        pass

    def _upnl(self, p: Position, px: float) -> float:
        return (px - p.entry) * p.qty * (1 if p.side == "Buy" else -1)

    def _snapshot(self) -> tuple[float, list[Position]]:
        with self.lock:
            return self.cash, [Position(**asdict(p)) for p in self.pos.values()]

    # Цены запрашиваем вне self.lock: поход на биржу не должен держать замок, иначе экран счёта
    # ждёт минутное сопровождение позиций (и наоборот).
    def _prices(self, symbols) -> dict[str, float]:
        """Цены открытых позиций: при нескольких позициях — одним запросом всех тикеров (он же кэш экрана рынков)."""
        symbols = list(dict.fromkeys(symbols))
        out: dict[str, float] = {}
        if len(symbols) > 1 and isinstance(self.m, BybitExchange):
            try:
                for t in self.m.tickers():
                    if t.get("symbol") in symbols and t.get("lastPrice"):
                        out[t["symbol"]] = float(t["lastPrice"])
            except Exception:
                out = {}
        for sym in symbols:
            if sym not in out:
                out[sym] = self.m.last_price(sym)
        return out

    def equity(self) -> float:
        cash, pos = self._snapshot()
        px = self._prices(p.symbol for p in pos)
        return cash + sum(self._upnl(p, px[p.symbol]) for p in pos)

    def positions(self) -> list[Position]:
        _, out = self._snapshot()
        px = self._prices(q.symbol for q in out)
        for q in out:
            q.unrealized = self._upnl(q, px[q.symbol])
        return out

    def market_order(self, symbol, side, qty, stop, take_profit, link_id, *, validate=None):
        if stop <= 0:
            raise ExchangeError("ордер без стопа запрещён")
        with self.lock:
            if symbol in self.pos:
                raise ExchangeError("позиция по символу уже открыта")
            px = self.m.last_price(symbol)
            if validate is not None:
                validate(px)
            entry_fee = px * qty * self.fee
            with self._persist_change():
                self.cash -= entry_fee
                self.pos[symbol] = Position(symbol, side, qty, px, stop, take_profit,
                                            opened=int(time.time() * 1000), entry_fee=entry_fee)
            return {"orderId": "paper-" + link_id, "avgPrice": px}

    def move_stop(self, symbol, stop):
        with self.lock:
            if symbol in self.pos:
                with self._persist_change():
                    self.pos[symbol].stop = stop

    def cancel_all(self):
        pass

    def _close(self, p: Position, px: float, why: str):
        # Комиссия входа уже списана с cash. Для старых файлов доступна только текущая ставка.
        entry_fee = p.entry_fee if p.entry_fee is not None else p.entry * p.qty * self.fee
        settlement = self._upnl(p, px) - px * p.qty * self.fee
        self.cash += settlement
        pnl = settlement - entry_fee
        self.closed.append({"symbol": p.symbol, "side": p.side, "qty": p.qty, "entry": p.entry, "exit": px,
                            "closedPnl": pnl, "reason": why, "updatedTime": int(time.time() * 1000),
                            "createdTime": p.opened, "avgEntryPrice": p.entry, "avgExitPrice": px})
        del self.pos[p.symbol]

    def close_all(self):
        with self.lock, self._persist_change():
            done = []
            for p in list(self.pos.values()):
                self._close(p, self.m.last_price(p.symbol), "manual")
                done.append(p.symbol)
            return done

    def check_exits(self) -> list[dict]:
        """Проверить срабатывание стопов/тейков по минутным свечам с прошлой проверки."""
        events = []
        now = int(time.time() * 1000)
        with self.lock:
            since = self.last_check
            symbols = [p.symbol for p in self.pos.values()]
        # Свечи грузим без замка и только за минуты с прошлой проверки (обычно 2–3, а не 500).
        need = min(500, max(3, (now - since) // 60_000 + 3))
        fetched = {sym: self.m.candles(sym, "1", need) for sym in symbols}
        with self.lock, self._persist_change():
            if self.last_check != since:   # параллельная проверка уже прошла по этим минутам
                return events
            for p in list(self.pos.values()):
                if p.symbol not in fetched:   # позиция открыта только что, проверим в следующую минуту
                    continue
                bars = [c for c in fetched[p.symbol] if c.ts + 60_000 > self.last_check]
                for c in bars:
                    long = p.side == "Buy"
                    if c.ts + 60_000 <= p.opened:
                        continue
                    # Экстремумы первой неполной минуты могли быть до входа.
                    # В ней используем только последнюю наблюдаемую цену.
                    if c.ts < p.opened:
                        low = high = opening = c.close
                    else:
                        low, high, opening = c.low, c.high, c.open
                    hit_stop = low <= p.stop if long else high >= p.stop
                    hit_tp = p.take_profit and (high >= p.take_profit if long else low <= p.take_profit)
                    if hit_stop:  # консервативно: если в одной свече и стоп, и тейк, считаем стоп
                        fill = min(opening, p.stop) if long else max(opening, p.stop)
                        self._close(p, fill, "stop")
                        events.append(self.closed[-1])
                        break
                    if hit_tp:
                        self._close(p, p.take_profit, "take_profit")
                        events.append(self.closed[-1])
                        break
            self.last_check = now
        return events

    def closed_pnl(self, limit=20):
        with self.lock:
            return list(reversed(self.closed[-limit:]))

    def tickers(self):
        return self.m.tickers()

    def orderbook(self, s, depth=25):
        return self.m.orderbook(s, depth)

    def available_balance(self):
        with self.lock:
            used = sum(p.qty * p.entry / max(1.0, self.lev.get(p.symbol, 1.0)) for p in self.pos.values())
        return self.equity() - used

    def open_orders(self):
        return []

    @property
    def lev(self) -> dict:
        if not hasattr(self, "_lev"):
            self._lev = {}
        return self._lev

    def set_leverage_exact(self, s, lev):
        self.lev[s] = float(lev)

    def place(self, symbol, side, qty, order_type="Market", price=None, stop=None, take_profit=None,
              reduce_only=False, link_id=""):
        if order_type != "Market":
            raise ExchangeError("в paper-режиме поддерживаются только рыночные ордера")
        if reduce_only:
            with self.lock:
                p = self.pos.get(symbol)
                if p and p.side != side:
                    with self._persist_change():
                        self._close(p, self.m.last_price(symbol), "manual")
            return {"orderId": "paper-close"}
        return self.market_order(symbol, side, qty, stop or 0, take_profit or 0, link_id or "x")

    def cancel_order(self, symbol, order_id):
        raise ExchangeError("в paper-режиме нет лимитных заявок")

    def set_tpsl(self, symbol, stop, take_profit):
        with self.lock:
            if symbol in self.pos:
                with self._persist_change():
                    if stop:
                        self.pos[symbol].stop = stop
                    if take_profit:
                        self.pos[symbol].take_profit = take_profit

    def close_position(self, symbol):
        return bool(self.place(symbol, "Sell" if self.pos.get(symbol) and self.pos[symbol].side == "Buy" else "Buy",
                               0, reduce_only=True)) if symbol in self.pos else False

    def query(self, method, params):
        return self.m.query(method, params)
