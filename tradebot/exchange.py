"""Подключение к Bybit (USDT-перпетуалы, category=linear) и бумажный (paper) брокер.

BybitExchange: реальный mainnet или testnet через официальный SDK pybit.
    Если подключены потоки `bybit_ws` (attach_streams), цены, фандинг, позиции и кошелёк берутся из WebSocket,
    а при его недоступности — из REST, как раньше.
PaperExchange: настоящие рыночные данные Bybit, но сделки только виртуальные (для прогона перед реальными деньгами).
"""
from __future__ import annotations

import copy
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

from . import paper_cycles, venue_receipt
from .indicators import Candle

CATEGORY = "linear"


@dataclass
class Instrument:
    symbol: str
    qty_step: float
    min_qty: float
    tick: float
    min_notional: float = 5.0
    max_qty: float = math.inf        # лимит лимитного ордера (lotSizeFilter.maxOrderQty)
    max_mkt_qty: float = math.inf    # лимит рыночного ордера (lotSizeFilter.maxMktOrderQty)
    max_leverage: float = 0.0        # 0 = неизвестно
    min_price: float = 0.0
    max_price: float = math.inf
    status: str = "Trading"

    def round_qty(self, q: float, market: bool = True) -> float:
        # Не больше биржевого лимита на один ордер: иначе Bybit отклонит заявку целиком.
        q = min(q, self.max_mkt_qty if market else self.max_qty)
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


def _f(v, default: float = 0.0) -> float:
    try:
        return float(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def instrument_from(r: dict) -> Instrument:
    """Instrument из строки /v5/market/instruments-info (category=linear)."""
    lot, pf, lev = r["lotSizeFilter"], r["priceFilter"], r.get("leverageFilter") or {}
    return Instrument(r["symbol"], float(lot["qtyStep"]), float(lot["minOrderQty"]), float(pf["tickSize"]),
                      _f(lot.get("minNotionalValue"), 5.0), _f(lot.get("maxOrderQty"), math.inf),
                      _f(lot.get("maxMktOrderQty"), _f(lot.get("maxOrderQty"), math.inf)),
                      _f(lev.get("maxLeverage")), _f(pf.get("minPrice")), _f(pf.get("maxPrice"), math.inf),
                      r.get("status") or "Trading")


INSTRUMENT_TTL = 6 * 3600   # шаг цены/лота у Bybit иногда меняется: перечитываем раз в 6 ч


class BybitExchange:
    def __init__(self, key: str = "", secret: str = "", testnet: bool = False, *,
                 isolated_testnet: bool = False):
        from pybit.unified_trading import HTTP  # официальный SDK Bybit
        if isolated_testnet and (testnet is not True or not key or not secret):
            raise ValueError("isolated testnet requires dedicated testnet credentials")
        self.testnet = testnet
        self._isolated_testnet = isolated_testnet is True
        self.http = HTTP(testnet=testnet, api_key=key or None, api_secret=secret or None,
                         recv_window=10000, max_retries=1 if self._isolated_testnet else 3,
                         force_retry=False, retry_delay=2)
        if self._isolated_testnet:
            self.http.client.max_redirects = 0
        self._instruments: dict[str, tuple[float, Instrument]] = {}
        self._kline_lock = threading.Lock()
        self._kline_retry_at = 0.0
        self._init_caches()
        self.stream = None     # bybit_ws.PublicStream: живые тикеры/свечи
        self.private = None    # bybit_ws.PrivateStream: позиции/ордера/исполнения/кошелёк
        self._all_instruments: tuple[float, list[dict]] | None = None

    def attach_streams(self, public=None, private=None) -> None:
        self.stream, self.private = public, private

    def _live(self, symbol: str) -> dict | None:
        st = getattr(self, "stream", None)
        return st.ticker(symbol) if st is not None else None

    def _watch(self, symbol: str) -> None:
        if getattr(self, "stream", None) is not None:
            self.stream.watch(symbol)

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

    def ticker(self, symbol: str) -> dict:
        """Полный тикер V5 (lastPrice, markPrice, indexPrice, fundingRate, openInterest, bid1/ask1 и т.д.).
        Из WebSocket, если поток жив и символ подписан; иначе REST (с коротким кэшем) и подписка на будущее."""
        live = self._live(symbol)
        if live and live.get("lastPrice"):
            return dict(live, source="ws")

        def fetch():
            return self._ok(self.http.get_tickers(category=CATEGORY, symbol=symbol))["list"][0]
        r = self._remember(("ticker", symbol), self.PRICE_TTL, fetch)
        self._watch(symbol)
        return dict(r, source="rest")

    def last_price(self, symbol: str) -> float:
        live = self._live(symbol)
        if live and live.get("lastPrice"):
            return float(live["lastPrice"])
        hit = getattr(self, "_memo", {}).get(("tickers",))
        if hit and hit[0] > time.monotonic():   # свежий общий список тикеров уже есть — без похода на биржу
            for t in hit[1]:
                if t.get("symbol") == symbol and t.get("lastPrice"):
                    self._watch(symbol)
                    return float(t["lastPrice"])
        return float(self.ticker(symbol)["lastPrice"])

    def funding_rate(self, symbol: str) -> float | None:
        try:
            return float(self.ticker(symbol).get("fundingRate") or 0)
        except Exception:
            return None

    def instrument(self, symbol: str) -> Instrument:
        item = self._instruments.get(symbol)
        if item is None or time.monotonic() - item[0] > INSTRUMENT_TTL:
            r = self._ok(self.http.get_instruments_info(category=CATEGORY, symbol=symbol))["list"][0]
            item = self._instruments[symbol] = (time.monotonic(), instrument_from(r))
        return item[1]

    def instruments_all(self, ttl: float = 3600) -> list[dict]:
        """Все USDT-перпетуалы с фильтрами (постранично, по 1000). Кэш на час."""
        cached = self._all_instruments
        if cached and time.monotonic() - cached[0] < ttl:
            return cached[1]
        rows, cursor = [], ""
        for _ in range(10):
            kw = dict(category=CATEGORY, limit=1000)
            if cursor:
                kw["cursor"] = cursor
            res = self._ok(self.http.get_instruments_info(**kw))
            rows += res.get("list", [])
            cursor = res.get("nextPageCursor") or ""
            if not cursor:
                break
        now = time.monotonic()
        for r in rows:
            try:
                self._instruments[r["symbol"]] = (now, instrument_from(r))
            except (KeyError, TypeError, ValueError):
                pass
        self._all_instruments = (now, rows)
        return rows

    # ---------- аналитика рынка (публичные REST V5)
    def server_time_ms(self) -> int:
        r = self._ok(self.http.get_server_time())
        return int(r.get("timeNano", 0)) // 1_000_000 or int(r["timeSecond"]) * 1000

    def funding_history(self, symbol: str, limit: int = 50) -> list[dict]:
        """История ставок фандинга: [{ts, rate}], старые → новые."""
        rows = self._ok(self.http.get_funding_rate_history(category=CATEGORY, symbol=symbol,
                                                           limit=min(200, limit)))["list"]
        return sorted(({"ts": int(r["fundingRateTimestamp"]), "rate": float(r["fundingRate"])} for r in rows),
                      key=lambda x: x["ts"])

    def open_interest(self, symbol: str, interval: str = "1h", limit: int = 48) -> list[dict]:
        """Открытый интерес в монетах: [{ts, oi}], старые → новые. interval: 5min 15min 30min 1h 4h 1d."""
        rows = self._ok(self.http.get_open_interest(category=CATEGORY, symbol=symbol, intervalTime=interval,
                                                    limit=min(200, limit)))["list"]
        return sorted(({"ts": int(r["timestamp"]), "oi": float(r["openInterest"])} for r in rows),
                      key=lambda x: x["ts"])

    def long_short_ratio(self, symbol: str, period: str = "1h", limit: int = 24) -> list[dict]:
        """Доля аккаунтов в лонге/шорте: [{ts, buy, sell}], старые → новые."""
        rows = self._ok(self.http.get_long_short_ratio(category=CATEGORY, symbol=symbol, period=period,
                                                       limit=min(500, limit)))["list"]
        return sorted(({"ts": int(r["timestamp"]), "buy": float(r["buyRatio"]), "sell": float(r["sellRatio"])}
                       for r in rows), key=lambda x: x["ts"])

    def recent_trades(self, symbol: str, limit: int = 60) -> list[dict]:
        """Последние сделки ленты: [{ts, price, qty, side}], новые первыми."""
        rows = self._ok(self.http.get_public_trade_history(category=CATEGORY, symbol=symbol,
                                                           limit=min(1000, limit)))["list"]
        return [{"ts": int(r["time"]), "price": float(r["price"]), "qty": float(r["size"]), "side": r["side"]}
                for r in rows]

    def risk_limits(self, symbol: str) -> list[dict]:
        return self._ok(self.http.get_risk_limit(category=CATEGORY, symbol=symbol))["list"]

    def mark_candles(self, symbol: str, interval: str, limit: int = 200) -> list[Candle]:
        """Свечи цены маркировки (по ней срабатывают стопы и ликвидации). Объёма нет: volume = 0."""
        rows = self._ok(self.http.get_mark_price_kline(category=CATEGORY, symbol=symbol, interval=interval,
                                                       limit=min(1000, limit)))["list"]
        return sorted((Candle(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), 0.0) for r in rows),
                      key=lambda c: c.ts)

    # ---------- аккаунт (приватные) ----------
    def key_permissions(self) -> dict:
        return self._ok(self.http.get_api_key_information())

    def _wallet(self) -> dict:
        live = self.private.snapshot_wallet() if self.private is not None else None
        if live:
            return live
        return self._ok(self.http.get_wallet_balance(accountType="UNIFIED"))["list"][0]

    def equity(self) -> float:
        return float(self._wallet()["totalEquity"])

    def _rest_positions(self) -> list[dict]:
        return self._ok(self.http.get_positions(category=CATEGORY, settleCoin="USDT"))["list"]

    def stream_seed(self) -> dict:
        """Начальное состояние для PrivateStream: REST-снимок после подписки на приватные темы."""
        return {"positions": self._rest_positions(),
                "orders": self._ok(self.http.get_open_orders(category=CATEGORY, settleCoin="USDT"))["list"],
                "wallet": self._ok(self.http.get_wallet_balance(accountType="UNIFIED"))["list"][0]}

    def positions(self) -> list[Position]:
        live = self.private.snapshot_positions() if self.private is not None else None
        rows = live if live is not None else self._rest_positions()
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

    def _require_isolated_testnet(self):
        if (self.testnet is not True or not getattr(self, "_isolated_testnet", False)
                or self.http.endpoint != "https://api-testnet.bybit.com"
                or self.http.max_retries != 1 or self.http.force_retry is not False
                or self.http.client.max_redirects != 0):
            raise ExchangeError("isolated testnet transport is not configured")

    def isolated_testnet_account(self) -> str:
        self._require_isolated_testnet()
        data = self.key_permissions()
        uid, perms = data.get("userID"), data.get("permissions")
        if (type(uid) is not int or uid <= 0 or data.get("isMaster") is not False
                or type(data.get("readOnly")) is not int or data["readOnly"] != 0
                or not isinstance(perms, dict) or perms.get("Wallet") != []
                or not isinstance(perms.get("ContractTrade"), list) or "Order" not in perms["ContractTrade"]):
            raise ExchangeError("dedicated Testnet subaccount with order permission and no wallet permissions required")
        return f"testnet:{uid}"

    def submit_testnet_ioc(self, *, symbol, side, qty, price, stop, target, order_link_id):
        """One signed IOC testnet submission. No retry or fallback to mainnet."""
        self._require_isolated_testnet()
        result = self.http.place_order(
            category=CATEGORY, symbol=symbol, side=side, orderType="Limit", timeInForce="IOC",
            qty=qty, price=price, stopLoss=stop, takeProfit=target, slTriggerBy="MarkPrice",
            tpTriggerBy="LastPrice", tpslMode="Full", positionIdx=0, reduceOnly=False,
            orderLinkId=order_link_id,
        )
        return self._ok(result)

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

    def fee_rates(self, symbol: str = "") -> dict:
        """Фактические комиссии аккаунта: {taker, maker} (доли, 0.00055 = 0.055%)."""
        kw = dict(category=CATEGORY)
        if symbol:
            kw["symbol"] = symbol
        rows = self._ok(self.http.get_fee_rates(**kw))["list"]
        r = rows[0] if rows else {}
        return {"taker": _f(r.get("takerFeeRate")), "maker": _f(r.get("makerFeeRate")), "symbol": r.get("symbol", symbol)}

    def executions(self, symbol: str = "", limit: int = 50) -> list[dict]:
        """Исполнения (fills) с комиссиями. Из WebSocket, если он жив, иначе REST /v5/execution/list."""
        if self.private is not None and self.private.healthy():
            rows = self.private.recent_executions(limit)
            return [r for r in rows if not symbol or r.get("symbol") == symbol]
        kw = dict(category=CATEGORY, limit=min(100, limit))
        if symbol:
            kw["symbol"] = symbol
        return self._ok(self.http.get_executions(**kw))["list"]

    def order_history(self, symbol: str = "", limit: int = 50) -> list[dict]:
        kw = dict(category=CATEGORY, limit=min(50, limit))
        if symbol:
            kw["symbol"] = symbol
        return self._ok(self.http.get_order_history(**kw))["list"]

    def reconcile_order(self, *, symbol: str, order_link_id: str, side: str,
                        expected_qty: str | None = None, reduce_only: bool | None = None
                        ) -> venue_receipt.VenueReceipt:
        """Read one exact order receipt; this method can never send a trade."""
        return venue_receipt.reconcile_order(
            symbol=symbol, order_link_id=order_link_id, side=side,
            expected_qty=expected_qty, reduce_only=reduce_only,
            realtime=lambda **kw: self._ok(self.http.get_open_orders(**kw)),
            history=lambda **kw: self._ok(self.http.get_order_history(**kw)),
            execution=lambda **kw: self._ok(self.http.get_executions(**kw)),
        )

    # ---------- расширенные действия для агента-трейдера
    def tickers(self) -> list[dict]:
        return self._remember(("tickers",), self.TICKERS_TTL,
                              lambda: self._ok(self.http.get_tickers(category=CATEGORY))["list"])

    def orderbook(self, symbol: str, depth: int = 25) -> dict:
        return self._ok(self.http.get_orderbook(category=CATEGORY, symbol=symbol, limit=depth))

    def available_balance(self) -> float:
        return float(self._wallet().get("totalAvailableBalance") or 0)

    def open_orders(self) -> list[dict]:
        live = self.private.snapshot_orders() if self.private is not None else None
        if live is not None:
            return live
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
        self.autopilot_session = None
        self.autopilot_history = []
        if state_file.is_file():
            s = json.loads(state_file.read_text())
            self.cash = s["cash"]
            self.pos = {k: Position(**v) for k, v in s["pos"].items()}
            self.closed = s.get("closed", [])
            self.autopilot_session = s.get("autopilot_session")
            self.autopilot_history = s.get("autopilot_history", [])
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
                snapshot = {"cash": self.cash, "pos": {k: asdict(v) for k, v in self.pos.items()},
                            "closed": self.closed[-200:], "last_check": self.last_check}
                if self.autopilot_session is not None:
                    snapshot["autopilot_session"] = self.autopilot_session
                if self.autopilot_history:
                    snapshot["autopilot_history"] = self.autopilot_history
                json.dump(snapshot, stream)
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
        session_before = copy.deepcopy(self.autopilot_session)
        history_before = self.autopilot_history.copy()
        try:
            yield
            self._save()
        except Exception:
            self.cash, self.pos, self.closed, self.last_check = previous
            self.autopilot_session = session_before
            self.autopilot_history = history_before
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

    # публичная аналитика — та же, что у настоящей биржи
    def ticker(self, s):
        return self.m.ticker(s)

    def instruments_all(self, *a, **k):
        return self.m.instruments_all(*a, **k)

    def server_time_ms(self):
        return self.m.server_time_ms()

    def funding_history(self, *a, **k):
        return self.m.funding_history(*a, **k)

    def open_interest(self, *a, **k):
        return self.m.open_interest(*a, **k)

    def long_short_ratio(self, *a, **k):
        return self.m.long_short_ratio(*a, **k)

    def recent_trades(self, *a, **k):
        return self.m.recent_trades(*a, **k)

    def risk_limits(self, s):
        return self.m.risk_limits(s)

    def mark_candles(self, *a, **k):
        return self.m.mark_candles(*a, **k)

    def fee_rates(self, symbol=""):
        return {"taker": self.fee, "maker": self.fee, "symbol": symbol, "paper": True}

    def executions(self, symbol="", limit=50):
        return []

    def order_history(self, symbol="", limit=50):
        return []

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

    def configured_cycle(self):
        with self.lock:
            return paper_cycles.Session(**self.autopilot_session["spec"]) if self.autopilot_session else None

    def create_cycle_session(self, spec):
        with self.lock:
            state = self.autopilot_session
            if state and state["spec"]["id"] == spec.id:
                if state["spec"] != asdict(spec):
                    raise paper_cycles.CycleRefused("session_mismatch")
                return
            if any(item["spec"]["id"] == spec.id for item in self.autopilot_history):
                raise paper_cycles.CycleRefused("session_mismatch")
            if state and paper_cycles.terms(state, paper_cycles.Session(**state["spec"])) not in (
                    "goal_reached", "loss_limit", "risk_exhausted", "expired", "cycle_limit"):
                raise paper_cycles.CycleRefused("prior_session_active")
            if self.pos or not math.isfinite(self.cash) or self.cash < spec.loss_limit:
                raise paper_cycles.CycleRefused("account_not_idle_or_insufficient_cash")
            if len(self.autopilot_history) >= 20:
                raise paper_cycles.CycleRefused("history_limit")
            if spec.deadline <= time.time():
                raise paper_cycles.CycleRefused("expired")
            with self._persist_change():
                if state:
                    self.autopilot_history.append(state)
                self.autopilot_session = {"spec": asdict(spec), "cycles": []}

    def cycle_budget(self, spec):
        with self.lock:
            return paper_cycles.budget(self.autopilot_session, spec)

    def cycle_status(self, spec):
        with self.lock:
            state = copy.deepcopy(self.autopilot_session)
            reason = paper_cycles.terms(state, spec)
            return {"status": reason, "cycles": state["cycles"] if state else [],
                    "spec": state["spec"] if state else asdict(spec)}

    def market_order(self, symbol, side, qty, stop, take_profit, link_id, *, validate=None, cycle=None):
        if stop <= 0:
            raise ExchangeError("ордер без стопа запрещён")
        with self.lock:
            if symbol in self.pos:
                raise ExchangeError("позиция по символу уже открыта")
            px = self.m.last_price(symbol)
            stop_risk = paper_cycles.check_entry(self.autopilot_session, cycle, px, stop, qty, self.fee) if cycle else 0
            if validate is not None:
                validate(px)
            # The callback may take time; check expiry again just before writing.
            if cycle:
                stop_risk = paper_cycles.check_entry(self.autopilot_session, cycle, px, stop, qty, self.fee)
            entry_fee = px * qty * self.fee
            with self._persist_change():
                self.cash -= entry_fee
                opened = int(time.time() * 1000)
                self.pos[symbol] = Position(symbol, side, qty, px, stop, take_profit, opened=opened, entry_fee=entry_fee)
                if cycle:
                    self.autopilot_session = paper_cycles.entry(
                        self.autopilot_session, cycle, "paper-" + link_id, symbol, px, qty, stop_risk, opened)
            return {"orderId": "paper-" + link_id, "avgPrice": px}

    def _check_cycle_stop(self, symbol, stop):
        rows = self.autopilot_session["cycles"] if self.autopilot_session else []
        if rows and rows[-1]["state"] == "open" and rows[-1]["symbol"] == symbol:
            active = self.pos[symbol]
            if (not math.isfinite(stop) or stop <= 0 or
                    (stop < active.stop if active.side == "Buy" else stop > active.stop)):
                raise ExchangeError("нельзя расширить стоп открытого демо-цикла")

    def move_stop(self, symbol, stop):
        with self.lock:
            if symbol in self.pos:
                self._check_cycle_stop(symbol, stop)
                with self._persist_change():
                    self.pos[symbol].stop = stop

    def cancel_all(self):
        pass

    def _close(self, p: Position, px: float, why: str):
        # Комиссия входа уже списана с cash. Для старых файлов доступна только текущая ставка.
        entry_fee = p.entry_fee if p.entry_fee is not None else p.entry * p.qty * self.fee
        exit_fee = px * p.qty * self.fee
        settlement = self._upnl(p, px) - exit_fee
        self.cash += settlement
        pnl = settlement - entry_fee
        closed_at = int(time.time() * 1000)
        cycle_order = paper_cycles.settle(self.autopilot_session, p.symbol, px, pnl, why, closed_at)
        self.closed.append({"symbol": p.symbol, "side": p.side, "qty": p.qty, "entry": p.entry, "exit": px,
                            "closedPnl": pnl, "reason": why, "updatedTime": closed_at,
                            "createdTime": p.opened, "avgEntryPrice": p.entry, "avgExitPrice": px})
        if cycle_order:
            self.closed[-1]["orderId"] = cycle_order
        del self.pos[p.symbol]
        return dict(symbol=p.symbol, qty=p.qty, entry=p.entry, exit=px, pnl=pnl,
                    fee_usdt=entry_fee + exit_fee, fee_estimated=p.entry_fee is None)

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
                if stop:
                    self._check_cycle_stop(symbol, stop)
                with self._persist_change():
                    if stop:
                        self.pos[symbol].stop = stop
                    if take_profit:
                        self.pos[symbol].take_profit = take_profit

    def close_position_receipt(self, symbol, *, opened=None):
        """Return only the row written by this close, after the Paper snapshot commits."""
        with self.lock:
            p = self.pos.get(symbol)
            if p is None or (opened is not None and p.opened != opened):
                return None
            px = self.m.last_price(symbol)
            if not math.isfinite(px) or px <= 0:
                raise ExchangeError("цена закрытия недоступна")
            with self._persist_change():
                receipt = self._close(p, px, "manual")
            return receipt

    def close_position(self, symbol):
        return self.close_position_receipt(symbol) is not None

    def query(self, method, params):
        return self.m.query(method, params)
