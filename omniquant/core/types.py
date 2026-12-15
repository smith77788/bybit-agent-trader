"""Domain types shared by every layer. Quantities and prices that reach the exchange are ``Decimal``."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

ZERO = Decimal(0)


class Category(StrEnum):
    SPOT = "spot"
    LINEAR = "linear"


class Side(StrEnum):
    BUY = "Buy"
    SELL = "Sell"

    @property
    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1


class OrderType(StrEnum):
    LIMIT = "Limit"
    MARKET = "Market"


class TimeInForce(StrEnum):
    GTC = "GTC"
    IOC = "IOC"
    FOK = "FOK"
    POST_ONLY = "PostOnly"


class OrderStatus(StrEnum):
    PENDING_SUBMIT = "PendingSubmit"   # recorded locally, not yet acknowledged
    NEW = "New"
    PARTIALLY_FILLED = "PartiallyFilled"
    FILLED = "Filled"
    CANCELLED = "Cancelled"
    PARTIALLY_FILLED_CANCELLED = "PartiallyFilledCanceled"
    REJECTED = "Rejected"
    DEACTIVATED = "Deactivated"
    UNKNOWN = "Unknown"                # submit outcome unknown (timeout) — must be queried, never resent

    @property
    def final(self) -> bool:
        return self in _FINAL


_FINAL = frozenset({OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.PARTIALLY_FILLED_CANCELLED,
                    OrderStatus.REJECTED, OrderStatus.DEACTIVATED})


class Purpose(StrEnum):
    ENTRY = "ENTRY"
    HEDGE = "HEDGE"
    EXIT = "EXIT"
    UNWIND = "UNWIND"
    REBALANCE = "REBALANCE"
    QUOTE = "QUOTE"
    KILL = "KILL"

    @property
    def priority(self) -> int:
        """Lower is more urgent. Risk-reducing orders always jump the queue."""
        return _PRIORITY[self]


_PRIORITY = {Purpose.KILL: 0, Purpose.UNWIND: 1, Purpose.HEDGE: 2, Purpose.REBALANCE: 3, Purpose.EXIT: 4,
             Purpose.QUOTE: 5, Purpose.ENTRY: 6}


@dataclass(frozen=True, slots=True)
class Instrument:
    """Trading rules of one symbol in one category, parsed from /v5/market/instruments-info."""

    category: Category
    symbol: str
    base: str
    quote: str
    tick: Decimal
    step: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal
    max_leverage: Decimal = Decimal(1)
    collateral_ratio: Decimal = Decimal(1)
    funding_interval_min: int = 0          # perpetuals only
    multiplier: Decimal = Decimal(1)       # base units per contract unit (1000PEPEUSDT -> 1000)
    trading: bool = True


@dataclass(slots=True)
class OrderRequest:
    client_order_id: str
    category: Category
    symbol: str
    side: Side
    order_type: OrderType
    qty: Decimal
    purpose: Purpose
    price: Decimal | None = None
    tif: TimeInForce = TimeInForce.GTC
    reduce_only: bool = False


@dataclass(slots=True)
class OrderState:
    client_order_id: str
    category: Category
    symbol: str
    side: Side
    qty: Decimal
    status: OrderStatus
    filled_qty: Decimal = ZERO
    avg_price: Decimal = ZERO
    exchange_order_id: str = ""
    price: Decimal | None = None
    reject_reason: str = ""
    cum_fee: Decimal = ZERO
    fee_ccy: str = ""

    @property
    def remaining(self) -> Decimal:
        return self.qty - self.filled_qty


@dataclass(frozen=True, slots=True)
class Fill:
    exec_id: str
    client_order_id: str
    category: Category
    symbol: str
    side: Side
    price: Decimal
    qty: Decimal
    fee: Decimal
    fee_ccy: str
    is_maker: bool
    ts_ms: int


@dataclass(frozen=True, slots=True)
class PositionSnapshot:
    category: Category
    symbol: str
    size: Decimal          # signed, in base units (contracts × multiplier for linear)
    avg_price: Decimal
    mark_price: Decimal
    liq_price: Decimal = ZERO


@dataclass(frozen=True, slots=True)
class WalletSnapshot:
    equity: Decimal
    available: Decimal
    initial_margin_rate: Decimal
    maintenance_margin_rate: Decimal
    coins: dict[str, Decimal] = field(default_factory=dict)   # coin -> wallet balance (signed: negative = borrowed)
    ts_ms: int = 0


@dataclass(frozen=True, slots=True)
class TickerSnapshot:
    category: Category
    symbol: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    turnover_24h: Decimal
    funding_rate: Decimal = ZERO
    next_funding_ms: int = 0
    mark_price: Decimal = ZERO
    index_price: Decimal = ZERO
    open_interest: Decimal = ZERO

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> float:
        mid = self.mid
        return float((self.ask - self.bid) / mid * 10_000) if mid > 0 else float("inf")
