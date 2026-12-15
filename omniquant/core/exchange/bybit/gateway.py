"""Bybit V5 implementation of :class:`ExchangeGateway` for a Unified Trading Account.

* Orders go through the WebSocket Trade API (``/v5/trade``) when it is connected and authenticated, otherwise
  through REST. Both paths use the same deterministic ``orderLinkId``.
* The private stream (``order``, ``execution``, ``position``, ``wallet``) feeds :class:`ExecutionEvents`.
* Spot orders are always sent with ``isLeverage=0`` (no implicit borrowing) and market buys with
  ``marketUnit=baseCoin`` so quantities are always in the base coin.
"""
from __future__ import annotations

import asyncio
import itertools
import time
from decimal import Decimal
from typing import Any

from ...errors import (OrderRejectedError, RateLimitedError, RetryableError, UnknownOrderStateError, classify,
                       ORDER_NOT_FOUND_CODES)
from ...market_data.multiplexer import PRIVATE_URL, TRADE_URL, WsConnection
from ...market_data.rate_limiter import INFO_PRIORITY
from ...market_data.sequence_guard import RestSnapshot
from ...math.fees import FeeRate
from ...types import (Category, Fill, Instrument, OrderRequest, OrderState, OrderStatus, OrderType,
                      PositionSnapshot, Purpose, TickerSnapshot, WalletSnapshot)
from ..gateway import ExecutionEvents
from ..instruments import InstrumentRegistry
from . import codec
from .rest import BybitRest
from ....ops.logging import get

log = get(__name__)

PRIVATE_TOPICS = ["order", "execution", "position", "wallet"]
WRITE_PRIORITY = 1


class BybitGateway:
    def __init__(self, rest: BybitRest, events: ExecutionEvents, registry: InstrumentRegistry, *, testnet: bool,
                 ws_order_timeout_s: float = 3.0) -> None:
        self.rest, self.events, self.registry = rest, events, registry
        self.testnet = testnet
        self.ws_order_timeout = ws_order_timeout_s
        self._req_ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.trade_ws: WsConnection | None = None
        self.private_ws: WsConnection | None = None
        self.trade_authed = False
        self.private_authed = False
        self.positions_cache: dict[str, PositionSnapshot] = {}
        self.wallet_cache: WalletSnapshot | None = None

    # ------------------------------------------------------------------ streams
    def _base_of(self) -> dict[tuple[Category, str], str]:
        return {(i.category, i.symbol): i.base for cat in (Category.SPOT, Category.LINEAR)
                for i in self.registry.all(cat)}

    def build_streams(self) -> list[WsConnection]:
        self.private_ws = WsConnection(PRIVATE_URL[self.testnet], "bybit-private", self._on_private,
                                       on_open=self._auth_private, on_disconnect=self._private_down,
                                       ping_s=20, stale_s=45)
        self.trade_ws = WsConnection(TRADE_URL[self.testnet], "bybit-trade", self._on_trade, on_open=self._auth_trade,
                                     on_disconnect=self._trade_down, ping_s=20, stale_s=45)
        return [self.private_ws, self.trade_ws]

    async def _auth(self, ws: WsConnection) -> None:
        expires = int(time.time() * 1000) + 10_000
        await ws.send({"op": "auth", "args": [self.rest.key, expires, codec.sign_ws(self.rest.secret, expires)]})

    async def _auth_private(self, ws: WsConnection) -> None:
        self.private_authed = False
        await self._auth(ws)
        await ws.subscribe(PRIVATE_TOPICS)

    async def _auth_trade(self, ws: WsConnection) -> None:
        self.trade_authed = False
        await self._auth(ws)

    def _private_down(self) -> None:
        self.private_authed = False

    def _trade_down(self) -> None:
        self.trade_authed = False
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(UnknownOrderStateError("trade stream dropped before ack"))
        self._pending.clear()

    def _on_private(self, msg: dict[str, Any]) -> None:
        if msg.get("op") == "auth":
            self.private_authed = bool(msg.get("success"))
            if not self.private_authed:
                log.error("private_ws_auth_failed", msg=msg.get("ret_msg"))
            return
        topic = msg.get("topic", "")
        rows = msg.get("data") or []
        if topic == "order":
            base_of = self._base_of()
            for r in rows:
                if r.get("orderLinkId"):
                    self.events.publish_order(codec.order_state(r, base_of))
        elif topic == "execution":
            for r in rows:
                if r.get("orderLinkId") and r.get("execType", "Trade") == "Trade":
                    self.events.publish_fill(codec.fill(r))
        elif topic == "position":
            for r in rows:
                if r.get("category", "linear") == "linear":
                    inst = self.registry.maybe(Category.LINEAR, r["symbol"])
                    self.positions_cache[r["symbol"]] = codec.position(r, inst.multiplier if inst else Decimal(1))
        elif topic == "wallet":
            for r in rows:
                if r.get("accountType", "UNIFIED") == "UNIFIED":
                    self.wallet_cache = codec.wallet(r, int(msg.get("creationTime") or 0))

    def _on_trade(self, msg: dict[str, Any]) -> None:
        if msg.get("op") == "auth":
            self.trade_authed = int(msg.get("retCode", -1)) == 0
            if not self.trade_authed:
                log.error("trade_ws_auth_failed", msg=msg.get("retMsg"))
            return
        fut = self._pending.pop(str(msg.get("reqId", "")), None)
        if fut is not None and not fut.done():
            fut.set_result(msg)

    async def _ws_op(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        assert self.trade_ws is not None
        req_id = f"oq{next(self._req_ids)}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        await self.trade_ws.send({"reqId": req_id, "op": op, "args": [args],
                                  "header": {"X-BAPI-TIMESTAMP": str(self.rest.clock_ms()),
                                             "X-BAPI-RECV-WINDOW": str(self.rest.recv_window)}})
        try:
            msg = await asyncio.wait_for(fut, self.ws_order_timeout)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            self._pending.pop(req_id, None)
            raise UnknownOrderStateError(f"{op}: no ack within {self.ws_order_timeout}s") from exc
        code = int(msg.get("retCode", -1))
        if code != 0:
            err = classify(code, f"{op}: {msg.get('retMsg')}")
            if isinstance(err, RetryableError) and not isinstance(err, RateLimitedError):
                raise UnknownOrderStateError(str(err), code)
            raise err
        return msg.get("data") or {}

    @property
    def ws_trading(self) -> bool:
        return self.trade_ws is not None and self.trade_authed and self.trade_ws.connected.is_set()

    async def _write(self, op: str, path: str, args: dict[str, Any], priority: int) -> dict[str, Any]:
        if self.ws_trading:
            return await self._ws_op(op, args)
        result: dict[str, Any] = await self.rest.request("POST", path, args, priority=priority, write=True)
        return result

    # ------------------------------------------------------------------ market data
    async def server_time_ms(self) -> int:
        return await self.rest.server_time_ms()

    async def instruments(self, category: Category) -> list[Instrument]:
        rows = await self.rest.paged("/v5/market/instruments-info", {"category": category.value, "limit": 1000})
        out = []
        for r in rows:
            try:
                out.append(codec.instrument(category, r))
            except (KeyError, ValueError) as exc:
                log.warning("instrument_parse_failed", symbol=r.get("symbol"), error=str(exc))
        return out

    async def tickers(self, category: Category) -> list[TickerSnapshot]:
        res = await self.rest.request("GET", "/v5/market/tickers", {"category": category.value}, signed=False)
        return [codec.ticker(category, r) for r in res.get("list") or []]

    async def orderbook(self, category: Category, symbol: str, depth: int) -> RestSnapshot:
        limit = min(depth, 200 if category is Category.SPOT else 500)
        res = await self.rest.request("GET", "/v5/market/orderbook", {"category": category.value, "symbol": symbol,
                                                                       "limit": limit}, signed=False, priority=2)
        return RestSnapshot(res.get("b") or [], res.get("a") or [], int(res.get("u") or 0), int(res.get("seq") or 0),
                            int(res.get("ts") or 0))

    async def funding_history(self, symbol: str, start_ms: int | None = None, end_ms: int | None = None,
                              limit: int = 200) -> list[dict[str, Any]]:
        res = await self.rest.request("GET", "/v5/market/funding/history",
                                      {"category": "linear", "symbol": symbol, "startTime": start_ms,
                                       "endTime": end_ms, "limit": limit}, signed=False)
        return list(res.get("list") or [])

    async def open_interest(self, symbol: str, interval: str = "5min", limit: int = 200,
                            end_ms: int | None = None) -> list[dict[str, Any]]:
        res = await self.rest.request("GET", "/v5/market/open-interest",
                                      {"category": "linear", "symbol": symbol, "intervalTime": interval,
                                       "limit": limit, "endTime": end_ms}, signed=False)
        return list(res.get("list") or [])

    async def premium_klines(self, symbol: str, interval: str, limit: int = 1000,
                             end_ms: int | None = None) -> list[list[str]]:
        """Premium index (perp vs index basis) klines: ``[startTime, open, high, low, close]``, newest first."""
        res = await self.rest.request("GET", "/v5/market/premium-index-price-kline",
                                      {"category": "linear", "symbol": symbol, "interval": interval,
                                       "limit": limit, "end": end_ms}, signed=False)
        return list(res.get("list") or [])

    async def klines(self, category: Category, symbol: str, interval: str, limit: int = 1000,
                     end_ms: int | None = None) -> list[list[str]]:
        res = await self.rest.request("GET", "/v5/market/kline", {"category": category.value, "symbol": symbol,
                                                                  "interval": interval, "limit": limit,
                                                                  "end": end_ms}, signed=False)
        return list(res.get("list") or [])

    # ------------------------------------------------------------------ account
    async def fee_rates(self, category: Category) -> dict[str, FeeRate]:
        res = await self.rest.request("GET", "/v5/account/fee-rate", {"category": category.value})
        return {r["symbol"]: FeeRate(codec.dec(r.get("makerFeeRate")), codec.dec(r.get("takerFeeRate")))
                for r in res.get("list") or [] if r.get("symbol")}

    async def wallet(self) -> WalletSnapshot:
        res = await self.rest.request("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"}, priority=3)
        rows = res.get("list") or []
        if not rows:
            raise RetryableError("empty wallet response")
        return codec.wallet(rows[0], int(time.time() * 1000))

    async def positions(self) -> list[PositionSnapshot]:
        rows = await self.rest.paged("/v5/position/list", {"category": "linear", "settleCoin": "USDT", "limit": 200},
                                     signed=True, priority=3)
        out = []
        for r in rows:
            inst = self.registry.maybe(Category.LINEAR, r["symbol"])
            p = codec.position(r, inst.multiplier if inst else Decimal(1))
            if p.size != 0:
                out.append(p)
        return out

    async def funding_settlements(self, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        """Perp funding settlements from the UTA transaction log (``funding`` > 0 means received).

        The endpoint accepts at most a 7-day window; longer ranges are split.
        """
        out: list[dict[str, Any]] = []
        week = 7 * 86_400_000 - 1
        lo = start_ms
        while lo < end_ms:
            hi = min(lo + week, end_ms)
            out.extend(await self.rest.paged("/v5/account/transaction-log",
                                             {"accountType": "UNIFIED", "category": "linear", "type": "SETTLEMENT",
                                              "startTime": lo, "endTime": hi, "limit": 50}, signed=True))
            lo = hi + 1
        return out

    async def spot_borrow_hourly_rate(self, coin: str) -> Decimal:
        res = await self.rest.request("GET", "/v5/account/collateral-info", {"currency": coin})
        rows = res.get("list") or []
        return codec.dec(rows[0].get("hourlyBorrowRate")) if rows else Decimal(0)

    async def collateral_ratios(self) -> dict[str, Decimal]:
        res = await self.rest.request("GET", "/v5/account/collateral-info", {})
        return {r["currency"]: codec.dec(r.get("collateralRatio"), Decimal(0)) for r in res.get("list") or []}

    # ------------------------------------------------------------------ orders
    def _order_args(self, req: OrderRequest) -> dict[str, Any]:
        args: dict[str, Any] = {"category": req.category.value, "symbol": req.symbol, "side": req.side.value,
                                "orderType": req.order_type.value, "qty": codec.fmt(req.qty),
                                "orderLinkId": req.client_order_id}
        if req.order_type is OrderType.LIMIT:
            if req.price is None:
                raise OrderRejectedError("limit order without price")
            args["price"] = codec.fmt(req.price)
            args["timeInForce"] = req.tif.value
        if req.category is Category.SPOT:
            args["isLeverage"] = 0
            if req.order_type is OrderType.MARKET:
                args["marketUnit"] = "baseCoin"
        else:
            args["positionIdx"] = 0
            if req.reduce_only:
                args["reduceOnly"] = True
        return args

    async def place_order(self, req: OrderRequest) -> OrderState:
        data = await self._write("order.create", "/v5/order/create", self._order_args(req),
                                 req.purpose.priority)
        return OrderState(req.client_order_id, req.category, req.symbol, req.side, req.qty, OrderStatus.NEW,
                          exchange_order_id=str(data.get("orderId", "")), price=req.price)

    async def amend_order(self, category: Category, symbol: str, client_order_id: str, *,
                          price: Decimal | None = None, qty: Decimal | None = None) -> None:
        args: dict[str, Any] = {"category": category.value, "symbol": symbol, "orderLinkId": client_order_id}
        if price is not None:
            args["price"] = codec.fmt(price)
        if qty is not None:
            args["qty"] = codec.fmt(qty)
        await self._write("order.amend", "/v5/order/amend", args, Purpose.QUOTE.priority)

    async def cancel_order(self, category: Category, symbol: str, client_order_id: str) -> None:
        await self._write("order.cancel", "/v5/order/cancel",
                          {"category": category.value, "symbol": symbol, "orderLinkId": client_order_id},
                          Purpose.UNWIND.priority)

    async def cancel_all(self, category: Category, symbol: str | None = None) -> None:
        args: dict[str, Any] = {"category": category.value}
        if symbol:
            args["symbol"] = symbol
        elif category is Category.LINEAR:
            args["settleCoin"] = "USDT"
        await self.rest.request("POST", "/v5/order/cancel-all", args, priority=0, write=True)

    async def get_order(self, category: Category, symbol: str, client_order_id: str) -> OrderState | None:
        base_of = self._base_of()
        for path in ("/v5/order/realtime", "/v5/order/history"):
            try:
                res = await self.rest.request("GET", path, {"category": category.value, "symbol": symbol,
                                                            "orderLinkId": client_order_id}, priority=2)
            except OrderRejectedError as exc:
                if exc.code in ORDER_NOT_FOUND_CODES:
                    continue
                raise
            rows = [r for r in res.get("list") or [] if r.get("orderLinkId") == client_order_id]
            if rows:
                rows[0].setdefault("category", category.value)
                return codec.order_state(rows[0], base_of)
        return None

    async def open_orders(self, category: Category) -> list[OrderState]:
        params: dict[str, Any] = {"category": category.value, "limit": 50}
        if category is Category.LINEAR:
            params["settleCoin"] = "USDT"
        rows = await self.rest.paged("/v5/order/realtime", params, signed=True, priority=INFO_PRIORITY)
        base_of = self._base_of()
        out = []
        for r in rows:
            r.setdefault("category", category.value)
            out.append(codec.order_state(r, base_of))
        return out

    async def recent_fills(self, category: Category, client_order_id: str) -> list[Fill]:
        res = await self.rest.request("GET", "/v5/execution/list", {"category": category.value,
                                                                    "orderLinkId": client_order_id})
        out = []
        for r in res.get("list") or []:
            r.setdefault("category", category.value)
            out.append(codec.fill(r))
        return out
