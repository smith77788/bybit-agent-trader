"""Strategy interface, shared market context and capital-aware sizing."""
from __future__ import annotations

import abc
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..config import Settings, StrategyName
from ..core.exchange.instruments import InstrumentRegistry
from ..core.market_data.orderbook import L2Book
from ..core.market_data.sequence_guard import SequenceGuard
from ..core.market_data.time_sync import LatencyTracker
from ..core.math.fees import FeeBook
from ..core.math.gatekeeper import EvBreakdown
from ..core.types import ZERO, Category, Instrument, TickerSnapshot
from ..execution.executor import Executor
from ..execution.state_machine import Cycle
from ..execution.store import Store
from ..risk.circuit_breaker import CircuitBreaker
from ..risk.state import TradingState


@dataclass(frozen=True, slots=True)
class AlphaOpportunity:
    strategy: StrategyName
    key: str                                  # unique per opportunity (symbol, pair or cycle path)
    instruments: tuple[Instrument, ...]
    ev: EvBreakdown
    notional_usdt: Decimal
    expected_hold_s: float
    score: float                              # EV per hour, bps — comparable across strategies
    plan: dict[str, Any] = field(default_factory=dict)

    @property
    def coins(self) -> frozenset[str]:
        return frozenset(i.base for i in self.instruments)


@dataclass(slots=True)
class MarketContext:
    settings: Settings
    registry: InstrumentRegistry
    books: SequenceGuard
    fees: FeeBook
    latency: LatencyTracker
    cb: CircuitBreaker
    state: TradingState
    executor: Executor
    store: Store
    tickers: dict[tuple[Category, str], TickerSnapshot] = field(default_factory=dict)
    equity: Decimal = ZERO
    available: Decimal = ZERO
    clock_ms: Callable[[], int] = field(default=lambda: time.time_ns() // 1_000_000)
    want_books: Callable[[Category, str], None] = field(default=lambda c, s: None)

    def ticker(self, category: Category, symbol: str) -> TickerSnapshot | None:
        return self.tickers.get((category, symbol))

    def book(self, inst: Instrument) -> L2Book | None:
        if not self.books.is_tradeable(inst.category.value, inst.symbol):
            self.want_books(inst.category, inst.symbol)
            return None
        return self.books.book(inst.category.value, inst.symbol)

    @property
    def deployable(self) -> Decimal:
        """Capital the engine may deploy: equity (optionally capped) minus the free-margin reserve."""
        base = self.equity
        cap = self.settings.capital_limit_usdt
        if cap > 0:
            base = min(base, cap)
        return base * (Decimal(1) - Decimal(str(self.settings.min_free_margin_reserve)))


def unrealized_pnl(ctx: MarketContext, c: Cycle) -> Decimal | None:
    """Mark-to-mid PnL of what the cycle still holds (USDT); None if a price is missing."""
    total = ZERO
    for lg in c.legs:
        delta = lg.net_base_delta
        if delta == 0 or lg.avg_price <= 0:
            continue
        t = ctx.ticker(lg.category, lg.symbol)
        if t is None or t.bid <= 0 or t.ask <= 0:
            return None
        total += delta / lg.multiplier * (t.mid - lg.avg_price)
    return total


def depth_notional(book: L2Book, is_bid: bool, levels: int = 5) -> Decimal:
    prices, sizes = book.levels(is_bid, levels)
    return Decimal(str(float((prices * sizes).sum())))


def size_cap(ctx: MarketContext, books: list[tuple[L2Book, bool]], coin_exposure: Decimal,
             strategy_budget: Decimal) -> Decimal:
    """Largest cycle notional (USDT) allowed by every rail:

    * strategy budget left (meta-allocator);
    * per-asset weight: ``max_asset_weight × equity`` minus what the coin already carries;
    * single order: ``max_single_order_equity_frac × equity``;
    * book: ``max_single_order_book_frac`` of the visible 5-level depth on the side we take, for every leg.
    """
    s = ctx.settings
    caps = [strategy_budget,
            Decimal(str(s.max_asset_weight)) * ctx.equity - coin_exposure,
            Decimal(str(s.max_single_order_equity_frac)) * ctx.equity]
    for book, take_asks in books:
        caps.append(Decimal(str(s.max_single_order_book_frac)) * depth_notional(book, not take_asks))
    return max(min(caps), ZERO)


class BaseAlphaStrategy(abc.ABC):
    name: StrategyName
    tag: str            # 1-3 lowercase letters used in cycle ids

    def __init__(self, ctx: MarketContext) -> None:
        self.ctx = ctx

    @abc.abstractmethod
    async def scan(self, budget: Decimal, exposure: dict[str, Decimal]) -> list[AlphaOpportunity]:
        """Return admitted opportunities (Gatekeeper passed) sized within ``budget``."""

    @abc.abstractmethod
    async def execute(self, opp: AlphaOpportunity) -> Cycle | None:
        """Open the opportunity; returns the resulting cycle."""

    @abc.abstractmethod
    async def manage(self, cycles: list[Cycle], best_new: list[AlphaOpportunity]) -> None:
        """Exit/rotate/stop this strategy's open cycles."""

    def on_book(self, category: Category, symbol: str, book: L2Book, ts_ms: int) -> None:
        """Microstructure hook called on every synced book update (default: nothing to track)."""
        return None

    def on_trade(self, category: Category, symbol: str, price: float, qty: float, taker_buy: bool, ts_ms: int) -> None:
        """Public trade hook (default: nothing to track)."""
        return None

    def symbols_of_interest(self) -> list[tuple[Category, str]]:
        """Books this strategy needs streamed (refreshed by the engine every scan)."""
        return []
