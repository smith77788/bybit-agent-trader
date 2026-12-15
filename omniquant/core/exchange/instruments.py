"""Instrument registry: trading rules for spot and linear symbols, and spot↔perp pairing.

Bybit lists some low-priced perps with a size multiplier in the symbol (``1000PEPEUSDT``, ``10000SATSUSDT``,
``1000000MOGUSDT``); their base coin is reported without the prefix, so pairing is done by base coin and the
multiplier is parsed from the symbol.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal

from ..types import Category, Instrument

_MULT = re.compile(r"^(10+)([A-Z][A-Z0-9]*)$")


def normalise_perp_base(symbol: str, base_coin: str) -> tuple[str, Decimal]:
    """Underlying coin and base units per contract for a linear perp.

    Handles both conventions seen on Bybit: base coin reported with the prefix (``1000PEPE``) or without it
    (``PEPE`` with symbol ``1000PEPEUSDT``).
    """
    m = _MULT.match(base_coin)
    if m:
        return m.group(2), Decimal(m.group(1))
    m = _MULT.match(symbol)
    if m and m.group(2).startswith(base_coin) and not symbol.startswith(base_coin):
        return base_coin, Decimal(m.group(1))
    return base_coin, Decimal(1)


@dataclass(frozen=True, slots=True)
class CarryPair:
    spot: Instrument
    perp: Instrument

    @property
    def base(self) -> str:
        return self.spot.base


class InstrumentRegistry:
    def __init__(self) -> None:
        self._items: dict[tuple[Category, str], Instrument] = {}

    def update(self, instruments: list[Instrument]) -> None:
        for inst in instruments:
            if inst.category is Category.LINEAR and inst.multiplier == 1:
                base, mult = normalise_perp_base(inst.symbol, inst.base)
                if mult != 1:
                    inst = replace(inst, base=base, multiplier=mult)
            self._items[(inst.category, inst.symbol)] = inst

    def get(self, category: Category, symbol: str) -> Instrument:
        try:
            return self._items[(category, symbol)]
        except KeyError:
            raise KeyError(f"unknown instrument {category}:{symbol}") from None

    def maybe(self, category: Category, symbol: str) -> Instrument | None:
        return self._items.get((category, symbol))

    def all(self, category: Category) -> list[Instrument]:
        return [i for (c, _), i in self._items.items() if c is category]

    def carry_pairs(self, quote: str = "USDT") -> list[CarryPair]:
        """Every tradeable (spot, USDT-perp) pair sharing a base coin."""
        spots = {i.base: i for i in self.all(Category.SPOT) if i.quote == quote and i.trading}
        out = []
        for p in self.all(Category.LINEAR):
            if p.quote == quote and p.trading and p.funding_interval_min > 0 and p.base in spots:
                out.append(CarryPair(spots[p.base], p))
        return sorted(out, key=lambda cp: cp.perp.symbol)

    def base_of(self) -> dict[str, str]:
        return {i.symbol: i.base for i in self._items.values()}

    def __len__(self) -> int:
        return len(self._items)
