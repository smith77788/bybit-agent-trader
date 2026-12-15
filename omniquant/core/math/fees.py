"""Fee schedules and fee-currency rules (Bybit UTA).

Bybit spot charges the fee in the asset *received*: a buy pays in the base coin, a sell in the quote coin.
Linear perpetuals settle fees in USDT. Rates come from ``/v5/account/fee-rate`` for the account's tier; a
negative maker rate is a rebate.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..types import Category, Side


@dataclass(frozen=True, slots=True)
class FeeRate:
    maker: Decimal
    taker: Decimal

    def rate(self, is_maker: bool) -> Decimal:
        return self.maker if is_maker else self.taker


class FeeBook:
    """Per-symbol fee rates with a per-category fallback (the account tier default)."""

    def __init__(self, defaults: dict[Category, FeeRate]) -> None:
        self._defaults = dict(defaults)
        self._symbols: dict[tuple[Category, str], FeeRate] = {}

    def update(self, category: Category, symbol: str, rate: FeeRate) -> None:
        self._symbols[(category, symbol)] = rate

    def get(self, category: Category, symbol: str) -> FeeRate:
        return self._symbols.get((category, symbol)) or self._defaults[category]


def fee_currency(category: Category, side: Side, base: str, quote: str) -> str:
    if category is Category.SPOT:
        return base if side is Side.BUY else quote
    return quote


def net_received_base(category: Category, side: Side, gross_qty: Decimal, rate: Decimal) -> Decimal:
    """Base units actually credited by a buy (Q_net = Q_gross·(1−f) on spot); perps are unaffected."""
    if category is Category.SPOT and side is Side.BUY:
        return gross_qty * (Decimal(1) - rate)
    return gross_qty


def fee_in_quote(category: Category, side: Side, qty: Decimal, price: Decimal, rate: Decimal) -> Decimal:
    """Fee value in quote currency regardless of the currency it is charged in."""
    return qty * price * rate


def roundtrip_bps(rates: list[tuple[FeeRate, bool, bool]]) -> float:
    """Sum of entry+exit fees in bps of notional for each leg: ``(rate, entry_is_maker, exit_is_maker)``."""
    total = Decimal(0)
    for fr, entry_maker, exit_maker in rates:
        total += fr.rate(entry_maker) + fr.rate(exit_maker)
    return float(total * 10_000)
