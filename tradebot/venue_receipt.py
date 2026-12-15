"""Exact-ID, read-only reconciliation of Bybit linear USDT order receipts.

Transport and persistence stay outside this module. No result, including a
confirmed cancellation, authorizes placement or retry of an order.
"""
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from typing import Callable
import re

_ID = re.compile(r"[A-Za-z0-9_-]{1,36}", re.ASCII)
_NUMBER = re.compile(r"-?[0-9]{1,20}(?:\.[0-9]{1,18})?", re.ASCII)
_SYMBOL = re.compile(r"[A-Z0-9]{1,24}USDT", re.ASCII)
_STATUS = {"New": "open", "PartiallyFilled": "partial", "Filled": "filled",
           "Cancelled": "cancelled", "PartiallyFilledCanceled": "cancelled",
           "Rejected": "rejected", "Deactivated": "cancelled",
           "Untriggered": "open", "Triggered": "open", "Created": "open"}
_MAX_EXEC_PAGES = 3


@dataclass(frozen=True)
class VenueReceipt:
    state: str = "unknown"
    reason: str = "not_observed"
    source: str | None = None
    order_id: str | None = None
    filled_qty: str | None = None
    avg_fill_price: str | None = None
    execution_details_verified: bool = False
    fees: tuple[tuple[str, str], ...] = ()
    fees_verified: bool = False


def _number(value, *, signed=False):
    if not isinstance(value, str) or not _NUMBER.fullmatch(value):
        raise ValueError("bad decimal")
    x = Decimal(value)
    if x < 0 and not signed:
        raise ValueError("negative value")
    return x


def _page(read, **kwargs):
    reply = read(**kwargs)
    if (not isinstance(reply, dict) or reply.get("category") != "linear"
            or not isinstance(reply.get("list"), list) or len(reply["list"]) > kwargs["limit"]
            or any(not isinstance(row, dict) for row in reply["list"])):
        raise ValueError("invalid page")
    cursor = reply.get("nextPageCursor", "")
    if not isinstance(cursor, str) or len(cursor) > 2048:
        raise ValueError("invalid cursor")
    return reply["list"], cursor


def _order(row, symbol, link_id, source, expected_side, expected_qty, reduce_only):
    oid = row.get("orderId")
    if (not isinstance(oid, str) or not _ID.fullmatch(oid) or row.get("orderLinkId") != link_id
            or row.get("symbol") != symbol or row.get("side") != expected_side):
        raise ValueError("order identity")
    state = _STATUS.get(row.get("orderStatus"))
    total = _number(row.get("qty"))
    filled = _number(row.get("cumExecQty"))
    if expected_qty is not None and total != _number(expected_qty):
        raise ValueError("order quantity differs from stored intent")
    if reduce_only is not None and (type(reduce_only) is not bool or row.get("reduceOnly") is not reduce_only):
        raise ValueError("reduce-only differs from stored intent")
    if (not state or total <= 0 or filled > total
            or (state == "filled" and filled != total)
            or (state == "partial" and not 0 < filled < total)
            or (state in ("rejected", "open") and filled != 0)):
        raise ValueError("order totals")
    return VenueReceipt(state, "venue_status", source, oid, format(filled, "f"))


def _executions(receipt, read, symbol, link_id, expected_side):
    fills, seen_cursors = {}, set()
    cursor = ""
    for _ in range(_MAX_EXEC_PAGES):
        kwargs = dict(category="linear", symbol=symbol, orderId=receipt.order_id, limit=100)
        if cursor:
            kwargs["cursor"] = cursor
        rows, cursor = _page(read, **kwargs)
        for row in rows:
            eid = row.get("execId")
            if (row.get("orderId") != receipt.order_id or row.get("orderLinkId") not in (None, "", link_id)
                    or row.get("symbol") != symbol or row.get("side") != expected_side
                    or row.get("execType") != "Trade" or not isinstance(eid, str) or not _ID.fullmatch(eid)):
                raise ValueError("execution identity")
            qty, price = _number(row.get("execQty")), _number(row.get("execPrice"))
            if qty <= 0 or price <= 0:
                raise ValueError("execution totals")
            currency = row.get("feeCurrency")
            # The venue may omit the currency. Never infer it from the instrument.
            # Extra fees are not covered by execFee; do not present a complete fee total.
            if (not isinstance(currency, str) or not re.fullmatch(r"[A-Z0-9]{1,16}", currency)
                    or row.get("extraFees") not in (None, "", [])):
                fee = None
            else:
                try:
                    fee = (currency, _number(row.get("execFee"), signed=True))
                except ValueError:
                    fee = None
            value = (qty, price, fee)
            if eid in fills and fills[eid] != value:
                raise ValueError("conflicting duplicate")
            fills[eid] = value
        if not cursor:
            break
        if cursor in seen_cursors:
            raise ValueError("cursor repeated")
        seen_cursors.add(cursor)
    else:
        raise ValueError("execution pagination incomplete")

    with localcontext() as ctx:
        ctx.prec = 88
        total = sum((qty for qty, _, _ in fills.values()), Decimal(0))
        if total <= 0 or total != Decimal(receipt.filled_qty):
            raise ValueError("matched executions do not cover status snapshot")
        weighted = sum(qty * price for qty, price, _ in fills.values()) / total
        avg = weighted.quantize(Decimal("0.000000000000000001"), rounding=ROUND_HALF_EVEN)
        # Avoid reporting an unrepresentable positive price as zero.
        if avg <= 0:
            raise ValueError("average below supported precision")
        totals, verified = {}, all(fee is not None for _, _, fee in fills.values())
        if verified:
            for _, _, (cur, amt) in fills.values():
                totals[cur] = totals.get(cur, Decimal(0)) + amt
        return replace(receipt, reason="matched_executions", avg_fill_price=format(avg.normalize(), "f"),
                       execution_details_verified=True, fees_verified=verified,
                       fees=tuple((cur, format(amt, "f")) for cur, amt in sorted(totals.items())))


def reconcile_order(*, symbol: str, order_link_id: str, side: str,
                    realtime: Callable, history: Callable, execution: Callable,
                    expected_qty: str | None = None, reduce_only: bool | None = None) -> VenueReceipt:
    """Check one persisted local intent. A missing record never means 'not sent'."""
    if (not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol)
            or not isinstance(order_link_id, str) or not _ID.fullmatch(order_link_id)
            or side not in ("Buy", "Sell")):
        raise ValueError("invalid local order identity")
    params = dict(category="linear", symbol=symbol, orderLinkId=order_link_id, limit=2)
    try:
        for source, read in (("realtime", realtime), ("history", history)):
            rows, cursor = _page(read, **params)
            if cursor:
                return VenueReceipt(reason="order_identity_ambiguous")
            if rows:
                if len(rows) != 1:
                    return VenueReceipt(reason="order_identity_ambiguous")
                receipt = _order(rows[0], symbol, order_link_id, source, side, expected_qty, reduce_only)
                break
        else:
            return VenueReceipt()
    except ValueError:
        return VenueReceipt(reason="order_evidence_invalid")
    except Exception:
        return VenueReceipt(reason="order_read_unavailable")

    if Decimal(receipt.filled_qty) == 0:
        return receipt
    try:
        return _executions(receipt, execution, symbol, order_link_id, side)
    except Exception:
        return replace(receipt, reason="execution_details_unconfirmed")
