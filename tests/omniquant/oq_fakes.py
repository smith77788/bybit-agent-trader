"""Test doubles: an in-process exchange with scripted fill behaviour, persisted to JSON so that it survives a
SIGKILL of the engine process (like a real exchange would)."""
from __future__ import annotations

import asyncio
import json
import os
import signal
from decimal import Decimal as D
from pathlib import Path

from omniquant.core.errors import OrderRejectedError, UnknownOrderStateError
from omniquant.core.exchange.gateway import ExecutionEvents
from omniquant.core.exchange.instruments import InstrumentRegistry
from omniquant.core.market_data.sequence_guard import RestSnapshot, SequenceGuard
from omniquant.core.math.fees import FeeRate
from omniquant.core.types import (Category, Fill, Instrument, OrderRequest, OrderState, OrderStatus, OrderType,
                                  PositionSnapshot, Side, TickerSnapshot, TimeInForce, WalletSnapshot)

SPOT = Instrument(Category.SPOT, "ETHUSDT", "ETH", "USDT", D("0.01"), D("0.0001"), D("0.0001"), D(10_000), D(5))
PERP = Instrument(Category.LINEAR, "ETHUSDT", "ETH", "USDT", D("0.01"), D("0.01"), D("0.01"), D(10_000), D(5),
                  funding_interval_min=480)
FEES = {Category.SPOT: FeeRate(D("0.001"), D("0.001")), Category.LINEAR: FeeRate(D("0.0002"), D("0.00055"))}


def book_msg(category: str, symbol: str, bid: float, ask: float, u: int = 1, size: float = 50.0) -> dict:
    bids = [[str(round(bid - i * 0.01, 2)), str(size)] for i in range(20)]
    asks = [[str(round(ask + i * 0.01, 2)), str(size)] for i in range(20)]
    return {"topic": f"orderbook.50.{symbol}", "type": "snapshot", "ts": 1,
            "data": {"s": symbol, "b": bids, "a": asks, "u": u, "seq": u}}


def make_books(spot_bid=3000.0, spot_ask=3000.01, perp_bid=3001.5, perp_ask=3001.51) -> SequenceGuard:
    async def fetch(category, symbol, depth):
        raise RuntimeError("no rest in tests")

    async def resub(category, symbol):
        return None

    g = SequenceGuard(fetch, resub)
    g.on_message("spot", book_msg("spot", "ETHUSDT", spot_bid, spot_ask))
    g.on_message("linear", book_msg("linear", "ETHUSDT", perp_bid, perp_ask))
    return g


def make_registry() -> InstrumentRegistry:
    r = InstrumentRegistry()
    r.update([SPOT, PERP])
    return r


class FakeExchange:
    """Behaviour per (category, purpose-code) key, e.g. ("linear", "H"): one of
    ``fill`` | ``none`` | ``partial:0.5`` | ``timeout_filled`` | ``reject`` | ``kill``."""

    def __init__(self, events: ExecutionEvents, state_file: Path | None = None, prices: dict | None = None) -> None:
        self.events = events
        self.state_file = state_file
        self.behaviour: dict[tuple[str, str], str] = {}
        self.prices = prices or {"spot": (D("3000.00"), D("3000.01")), "linear": (D("3001.50"), D("3001.51"))}
        self.orders: dict[str, dict] = {}
        self.placed: list[str] = []
        self.exec_seq = 0
        self.cancel_all_calls: list[str] = []
        self.linear_offset = D(0)                  # simulates ADL / liquidation outside our orders
        self.wallet_override: WalletSnapshot | None = None
        self.usdt = D(10_000)
        if state_file and state_file.exists():
            data = json.loads(state_file.read_text())
            self.orders = data["orders"]
            self.exec_seq = data["exec_seq"]

    # ------------------------------------------------------------------ persistence
    def _save(self) -> None:
        if self.state_file:
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"orders": self.orders, "exec_seq": self.exec_seq}))
            os.replace(tmp, self.state_file)

    def _state(self, o: dict) -> OrderState:
        return OrderState(o["cid"], Category(o["category"]), o["symbol"], Side(o["side"]), D(o["qty"]),
                          OrderStatus(o["status"]), D(o["filled"]), D(o["avg"]), o["oid"],
                          None if o["price"] is None else D(o["price"]), "", D(o["fee"]), o["fee_ccy"])

    def _behaviour(self, req_cat: str, cid: str) -> str:
        code = cid.rsplit("_", 2)[1][1]
        return self.behaviour.get((req_cat, code), self.behaviour.get((req_cat, "*"), "fill"))

    def _fill(self, o: dict, qty: D) -> None:
        cat = Category(o["category"])
        bid, ask = self.prices.get(o["symbol"]) or self.prices[o["category"]]
        px = D(o["price"]) if o["price"] is not None and o["type"] == "Limit" and o["tif"] != "IOC" else (
            ask if o["side"] == "Buy" else bid)
        rate = FEES[cat].taker
        base = o["symbol"][:-4] if o["symbol"].endswith("USDT") else o["symbol"][:-3]
        if cat is Category.SPOT and o["side"] == "Buy":
            fee, ccy = qty * rate, base
        else:
            fee, ccy = qty * px * rate, "USDT"
        filled = D(o["filled"]) + qty
        o["avg"] = str((D(o["avg"]) * D(o["filled"]) + px * qty) / filled)
        o["filled"] = str(filled)
        o["fee"] = str(D(o["fee"]) + fee)
        o["fee_ccy"] = ccy
        o["status"] = "Filled" if filled >= D(o["qty"]) else "PartiallyFilled"
        self.exec_seq += 1
        self._save()
        self.events.publish_fill(Fill(f"e{self.exec_seq}", o["cid"], cat, o["symbol"], Side(o["side"]), px, qty, fee,
                                      ccy, False, 0))

    # ------------------------------------------------------------------ gateway API
    async def server_time_ms(self) -> int:
        return 0

    async def place_order(self, req: OrderRequest) -> OrderState:
        if req.client_order_id in self.orders:
            raise OrderRejectedError("duplicate orderLinkId", 110072)
        mode = self._behaviour(req.category.value, req.client_order_id)
        if mode == "reject":
            raise OrderRejectedError("rejected by test", 110007)
        if mode == "kill":
            os.kill(os.getpid(), signal.SIGKILL)
        o = {"cid": req.client_order_id, "category": req.category.value, "symbol": req.symbol,
             "side": req.side.value, "qty": str(req.qty), "price": None if req.price is None else str(req.price),
             "type": req.order_type.value, "tif": req.tif.value, "status": "New", "filled": "0", "avg": "0",
             "fee": "0", "fee_ccy": "", "oid": f"x{len(self.orders)}"}
        self.orders[req.client_order_id] = o
        self.placed.append(req.client_order_id)
        self._save()
        ioc = req.tif is TimeInForce.IOC or req.order_type is OrderType.MARKET
        if mode in ("fill", "timeout_filled"):
            self._fill(o, req.qty)
        elif mode.startswith("partial:"):
            self._fill(o, (req.qty * D(mode.split(":")[1])).quantize(D("0.0001")))
            if ioc:
                o["status"] = "PartiallyFilledCanceled"
        elif mode == "none" and ioc:
            o["status"] = "Cancelled"
        self._save()
        st = self._state(o)
        loop = asyncio.get_running_loop()
        loop.call_soon(self.events.publish_order, st)
        if mode == "timeout_filled":
            raise UnknownOrderStateError("timeout")
        return OrderState(st.client_order_id, st.category, st.symbol, st.side, st.qty, OrderStatus.NEW,
                          price=st.price)

    async def amend_order(self, category, symbol, client_order_id, *, price=None, qty=None) -> None:
        o = self.orders.get(client_order_id)
        if o is None or o["status"] in ("Filled", "Cancelled", "PartiallyFilledCanceled", "Rejected"):
            raise OrderRejectedError("order not modifiable", 110001)
        if price is not None:
            o["price"] = str(price)
        self._save()

    async def cancel_order(self, category, symbol, client_order_id) -> None:
        o = self.orders.get(client_order_id)
        if o is None or o["status"] in ("Filled", "Cancelled", "PartiallyFilledCanceled", "Rejected"):
            raise OrderRejectedError("order not exists or too late to cancel", 110001)
        o["status"] = "PartiallyFilledCanceled" if D(o["filled"]) > 0 else "Cancelled"
        self._save()
        asyncio.get_running_loop().call_soon(self.events.publish_order, self._state(o))

    async def cancel_all(self, category, symbol=None) -> None:
        self.cancel_all_calls.append(category.value)
        for o in self.orders.values():
            if o["category"] == category.value and o["status"] in ("New", "PartiallyFilled"):
                o["status"] = "PartiallyFilledCanceled" if D(o["filled"]) > 0 else "Cancelled"
                self.events.publish_order(self._state(o))
        self._save()

    async def get_order(self, category, symbol, client_order_id) -> OrderState | None:
        o = self.orders.get(client_order_id)
        return None if o is None else self._state(o)

    async def open_orders(self, category) -> list[OrderState]:
        return [self._state(o) for o in self.orders.values()
                if o["category"] == category.value and o["status"] in ("New", "PartiallyFilled")]

    async def recent_fills(self, category, client_order_id) -> list[Fill]:
        return []

    def fill_resting(self, purpose_code: str = "E", fraction: D = D(1)) -> None:
        for o in self.orders.values():
            if o["status"] in ("New", "PartiallyFilled") and o["cid"].rsplit("_", 2)[1][1] == purpose_code:
                remaining = D(o["qty"]) - D(o["filled"])
                self._fill(o, (remaining * fraction).quantize(D("0.0001")))
                self.events.publish_order(self._state(o))

    # ---- account views
    def net_position(self, category: str) -> D:
        total = D(0)
        for o in self.orders.values():
            if o["category"] == category:
                q = D(o["filled"])
                if o["symbol"] != "ETHUSDT":
                    continue
                if category == "spot" and o["side"] == "Buy" and o["fee_ccy"] == "ETH":
                    q -= D(o["fee"])
                total += q if o["side"] == "Buy" else -q
        return total

    async def positions(self) -> list[PositionSnapshot]:
        size = self.net_position("linear") + self.linear_offset
        if size == 0:
            return []
        return [PositionSnapshot(Category.LINEAR, "ETHUSDT", size, D("3001.5"), D("3001.5"))]

    async def wallet(self) -> WalletSnapshot:
        if self.wallet_override is not None:
            return self.wallet_override
        return WalletSnapshot(D(10_000), D(8_000), D("0.01"), D("0.005"),
                              {"USDT": self.usdt, "ETH": self.net_position("spot")})

    async def instruments(self, category):
        return [SPOT] if category is Category.SPOT else [PERP]

    async def tickers(self, category) -> list[TickerSnapshot]:
        bid, ask = self.prices[category.value]
        return [TickerSnapshot(category, "ETHUSDT", bid, ask, ask, D(10**9))]

    async def orderbook(self, category, symbol, depth) -> RestSnapshot:
        bid, ask = self.prices[category.value]
        return RestSnapshot([[str(bid), "50"]], [[str(ask), "50"]], 1, 1, 0)

    async def fee_rates(self, category):
        return {}

    async def spot_borrow_hourly_rate(self, coin) -> D:
        return D(0)
