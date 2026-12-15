"""Bybit V5 payload ↔ domain type conversion and request signing."""
from __future__ import annotations

import hashlib
import hmac
from decimal import Decimal, InvalidOperation
from typing import Any

from ...math.fees import fee_currency
from ...types import (ZERO, Category, Fill, Instrument, OrderState, OrderStatus, PositionSnapshot, Side,
                      TickerSnapshot, WalletSnapshot)

STATUS_MAP = {
    "Created": OrderStatus.NEW, "New": OrderStatus.NEW, "Untriggered": OrderStatus.NEW,
    "PartiallyFilled": OrderStatus.PARTIALLY_FILLED, "Filled": OrderStatus.FILLED,
    "Cancelled": OrderStatus.CANCELLED, "PartiallyFilledCanceled": OrderStatus.PARTIALLY_FILLED_CANCELLED,
    "Rejected": OrderStatus.REJECTED, "Deactivated": OrderStatus.DEACTIVATED, "Triggered": OrderStatus.NEW,
}


def dec(v: Any, default: Decimal = ZERO) -> Decimal:
    if v is None or v == "":
        return default
    try:
        return Decimal(str(v))
    except InvalidOperation:
        return default


def fmt(d: Decimal) -> str:
    """Plain decimal string without exponent or trailing zeros (what Bybit expects)."""
    s = format(d.normalize(), "f")
    return s if "." not in s else s.rstrip("0").rstrip(".") or "0"


def sign_rest(secret: str, timestamp: int, api_key: str, recv_window: int, payload: str) -> str:
    """V5 REST: HMAC_SHA256(secret, timestamp + api_key + recv_window + (query string | JSON body))."""
    msg = f"{timestamp}{api_key}{recv_window}{payload}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def sign_ws(secret: str, expires: int) -> str:
    """V5 WebSocket auth: HMAC_SHA256(secret, "GET/realtime" + expires)."""
    return hmac.new(secret.encode(), f"GET/realtime{expires}".encode(), hashlib.sha256).hexdigest()


def instrument(category: Category, r: dict[str, Any]) -> Instrument:
    lot, pf = r.get("lotSizeFilter") or {}, r.get("priceFilter") or {}
    if category is Category.SPOT:
        step = dec(lot.get("basePrecision"), Decimal("0.000001"))
        return Instrument(category, r["symbol"], r["baseCoin"], r["quoteCoin"], dec(pf.get("tickSize")), step,
                          dec(lot.get("minOrderQty"), step), dec(lot.get("maxOrderQty"), Decimal(10) ** 12),
                          dec(lot.get("minOrderAmt"), Decimal(1)), trading=r.get("status") == "Trading")
    lev = r.get("leverageFilter") or {}
    return Instrument(category, r["symbol"], r["baseCoin"], r["quoteCoin"], dec(pf.get("tickSize")),
                      dec(lot.get("qtyStep")), dec(lot.get("minOrderQty")),
                      min(dec(lot.get("maxOrderQty"), Decimal(10) ** 12), dec(lot.get("maxMktOrderQty"),
                                                                               Decimal(10) ** 12)),
                      dec(lot.get("minNotionalValue"), Decimal(5)), dec(lev.get("maxLeverage"), Decimal(1)),
                      funding_interval_min=int(r.get("fundingInterval") or 0),
                      trading=r.get("status") == "Trading" and r.get("contractType", "LinearPerpetual")
                      == "LinearPerpetual")


def ticker(category: Category, r: dict[str, Any]) -> TickerSnapshot:
    return TickerSnapshot(category, r["symbol"], dec(r.get("bid1Price")), dec(r.get("ask1Price")),
                          dec(r.get("lastPrice")), dec(r.get("turnover24h")), dec(r.get("fundingRate")),
                          int(r.get("nextFundingTime") or 0), dec(r.get("markPrice")), dec(r.get("indexPrice")),
                          dec(r.get("openInterest")))


def _fee(category: Category, side: Side, symbol_base: str, r: dict[str, Any]) -> tuple[Decimal, str]:
    detail = r.get("cumFeeDetail")
    if isinstance(detail, dict) and detail:
        if symbol_base in detail:
            return dec(detail[symbol_base]), symbol_base
        ccy, amount = next(iter(detail.items()))
        return dec(amount), str(ccy)
    fee = dec(r.get("cumExecFee"))
    ccy = r.get("feeCurrency") or fee_currency(category, side, symbol_base, "USDT")
    return fee, str(ccy)


def order_state(r: dict[str, Any], base_of: dict[tuple[Category, str], str]) -> OrderState:
    category = Category(r.get("category", "linear"))
    side = Side(r["side"])
    base = base_of.get((category, r["symbol"]), "")
    fee, ccy = _fee(category, side, base, r)
    price = dec(r.get("price"))
    return OrderState(r.get("orderLinkId", ""), category, r["symbol"], side, dec(r.get("qty")),
                      STATUS_MAP.get(r.get("orderStatus", ""), OrderStatus.UNKNOWN), dec(r.get("cumExecQty")),
                      dec(r.get("avgPrice")), r.get("orderId", ""), price if price > 0 else None,
                      "" if r.get("rejectReason") in (None, "", "EC_NoError") else str(r.get("rejectReason")),
                      fee, ccy)


def fill(r: dict[str, Any]) -> Fill:
    return Fill(r["execId"], r.get("orderLinkId", ""), Category(r.get("category", "linear")), r["symbol"],
                Side(r["side"]), dec(r.get("execPrice")), dec(r.get("execQty")), dec(r.get("execFee")),
                str(r.get("feeCurrency") or ""), bool(r.get("isMaker")), int(r.get("execTime") or 0))


def position(r: dict[str, Any], multiplier: Decimal = Decimal(1)) -> PositionSnapshot:
    size = dec(r.get("size")) * multiplier
    if r.get("side") == "Sell":
        size = -size
    elif r.get("side") not in ("Buy", "Sell"):
        size = ZERO
    return PositionSnapshot(Category.LINEAR, r["symbol"], size, dec(r.get("avgPrice") or r.get("entryPrice")),
                            dec(r.get("markPrice")), dec(r.get("liqPrice")))


def wallet(r: dict[str, Any], ts_ms: int = 0) -> WalletSnapshot:
    coins = {}
    for c in r.get("coin") or []:
        bal = dec(c.get("walletBalance")) - dec(c.get("borrowAmount"))
        coins[c["coin"]] = bal
    return WalletSnapshot(dec(r.get("totalEquity")), dec(r.get("totalAvailableBalance")),
                          dec(r.get("accountIMRate")), dec(r.get("accountMMRate")), coins, ts_ms)
