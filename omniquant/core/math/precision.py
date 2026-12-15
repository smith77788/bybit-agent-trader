"""Instrument precision, LCM lot alignment and fee-currency compensation for multi-leg trades.

All arithmetic is exact ``Decimal``. A perpetual quantity is expressed in contracts; one contract equals
``multiplier`` base units (``1000PEPEUSDT`` → 1000 PEPE), so the perpetual's step *in base units* is
``step × multiplier``.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from ..types import ZERO, Instrument


class PrecisionError(ValueError):
    """The requested size cannot be expressed within the instruments' rules."""


def floor_to(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise PrecisionError("step must be positive")
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def ceil_to(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise PrecisionError("step must be positive")
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def round_price(price: Decimal, tick: Decimal, *, passive_side_buy: bool | None = None) -> Decimal:
    """Round to tick. For passive quotes round *away* from the touch so a maker order never crosses."""
    if passive_side_buy is True:
        return floor_to(price, tick)
    if passive_side_buy is False:
        return ceil_to(price, tick)
    return (price / tick).to_integral_value() * tick


def _exponent(d: Decimal) -> int:
    exp = d.normalize().as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


def decimal_lcm(*steps: Decimal) -> Decimal:
    """Least common multiple of decimal steps (e.g. lcm(0.001, 0.0025) = 0.005)."""
    if not steps or any(s <= 0 for s in steps):
        raise PrecisionError("steps must be positive")
    scale = max(_exponent(s) for s in steps)
    factor = Decimal(10) ** scale
    ints = [int((s * factor).to_integral_exact()) for s in steps]
    lcm = ints[0]
    for v in ints[1:]:
        lcm = lcm * v // math.gcd(lcm, v)
    return Decimal(lcm) / factor


def base_step(inst: Instrument) -> Decimal:
    return inst.step * inst.multiplier


def common_base_step(*instruments: Instrument) -> Decimal:
    return decimal_lcm(*(base_step(i) for i in instruments))


def to_exchange_qty(inst: Instrument, base_qty: Decimal) -> Decimal:
    """Base units → exchange quantity units (contracts for multiplied perps). Must already be on step."""
    qty = base_qty / inst.multiplier
    if qty != floor_to(qty, inst.step):
        raise PrecisionError(f"{base_qty} base is not a multiple of {inst.symbol} step")
    return qty


def validate_order(inst: Instrument, qty: Decimal, price: Decimal) -> None:
    """Raise if an order would be rejected by the exchange's lot, notional or tick filters."""
    if not inst.trading:
        raise PrecisionError(f"{inst.symbol} is not trading")
    if qty != floor_to(qty, inst.step):
        raise PrecisionError(f"{inst.symbol}: qty {qty} not on step {inst.step}")
    if qty < inst.min_qty or qty > inst.max_qty:
        raise PrecisionError(f"{inst.symbol}: qty {qty} outside [{inst.min_qty}, {inst.max_qty}]")
    if price <= 0 or price != floor_to(price, inst.tick):
        raise PrecisionError(f"{inst.symbol}: price {price} not on tick {inst.tick}")
    if qty * price < inst.min_notional:      # price is quoted per exchange unit (per 1000 for 1000x perps)
        raise PrecisionError(f"{inst.symbol}: notional {qty * price} below {inst.min_notional}")


@dataclass(frozen=True, slots=True)
class HedgePlan:
    """Sizes for a spot-buy / perp-short pair with fee charged in the base coin on the spot buy."""

    spot_gross_qty: Decimal        # quantity sent on the spot buy order (spot units)
    spot_net_base: Decimal         # expected base coin received after the base-coin fee
    perp_qty: Decimal              # contracts sent on the perp short
    perp_base: Decimal             # base exposure of the perp short
    residual_base: Decimal         # spot_net_base − perp_base (≥ 0, < one spot step)


def plan_spot_perp_hedge(spot: Instrument, perp: Instrument, target_base: Decimal,
                         spot_fee_rate_base: Decimal) -> HedgePlan:
    """Size both legs so that net delta is zero up to sub-step residue.

    The perp leg is the binding constraint: its base quantity ``P`` is floored to the perp step. The spot buy
    must deliver ``Q_net = Q_gross · (1 − f) ≥ P``; ``Q_gross`` is the smallest spot-step multiple achieving
    that, so the unhedged residue ``Q_net − P`` is strictly less than one spot step (and zero when ``f = 0``
    and the steps align).
    """
    if not ZERO <= spot_fee_rate_base < 1:
        raise PrecisionError("fee rate must be in [0, 1)")
    if target_base <= 0:
        raise PrecisionError("target must be positive")
    perp_base = floor_to(target_base, base_step(perp))
    keep = Decimal(1) - spot_fee_rate_base
    while perp_base > 0:
        gross = ceil_to(perp_base / keep, spot.step)
        if gross <= spot.max_qty:
            net = gross * keep
            perp_qty = perp_base / perp.multiplier
            if gross < spot.min_qty or perp_qty < perp.min_qty:
                raise PrecisionError("target below minimum order size of a leg")
            return HedgePlan(gross, net, perp_qty, perp_base, net - perp_base)
        perp_base -= base_step(perp)
    raise PrecisionError("target below one perp step")


def hedge_for_fill(perp: Instrument, net_base_received: Decimal) -> tuple[Decimal, Decimal]:
    """Post-fill hedge: perp contracts matching the *actual* net base received, and the residue left."""
    base = floor_to(net_base_received, base_step(perp))
    return base / perp.multiplier, net_base_received - base


def max_dust_base(spot: Instrument, perp: Instrument) -> Decimal:
    """Upper bound of unavoidable residue between the legs, in base units."""
    return max(spot.step, base_step(perp))
