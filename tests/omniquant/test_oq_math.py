from __future__ import annotations

import math
from decimal import Decimal as D

import pytest
from hypothesis import given, settings, strategies as st

from omniquant.core.ids import CycleIdFactory, order_id, parse_order_id
from omniquant.core.math import fees, gatekeeper, precision
from omniquant.core.math.slippage import walk_levels
from omniquant.core.types import Category, Instrument, Purpose, Side


def spot(step="0.0001", min_qty="0.0001", tick="0.01"):
    return Instrument(Category.SPOT, "ETHUSDT", "ETH", "USDT", D(tick), D(step), D(min_qty), D(10_000), D(5))


def perp(step="0.01", min_qty="0.01", tick="0.01", mult="1", symbol="ETHUSDT"):
    return Instrument(Category.LINEAR, symbol, "ETH", "USDT", D(tick), D(step), D(min_qty), D(100_000), D(5),
                      funding_interval_min=480, multiplier=D(mult))


# ------------------------------------------------------------------ precision
def test_decimal_lcm():
    assert precision.decimal_lcm(D("0.001"), D("0.0025")) == D("0.005")
    assert precision.decimal_lcm(D("0.01"), D("0.0001")) == D("0.01")
    assert precision.decimal_lcm(D("1"), D("1000")) == D("1000")


def test_floor_ceil_are_exact():
    assert precision.floor_to(D("1.23456789"), D("0.0001")) == D("1.2345")
    assert precision.ceil_to(D("1.23450001"), D("0.0001")) == D("1.2346")
    assert precision.floor_to(D("0.3"), D("0.1")) == D("0.3")   # float would give 0.2


def test_passive_price_never_crosses():
    assert precision.round_price(D("100.017"), D("0.01"), passive_side_buy=True) == D("100.01")
    assert precision.round_price(D("100.011"), D("0.01"), passive_side_buy=False) == D("100.02")


@settings(max_examples=400, deadline=None)
@given(target=st.decimals(min_value=D("0.05"), max_value=D("500"), places=6),
       fee=st.sampled_from([D(0), D("0.001"), D("0.0008"), D("0.0002"), D("0.00055")]),
       spot_step=st.sampled_from([D("0.0001"), D("0.00001"), D("0.001")]),
       perp_step=st.sampled_from([D("0.01"), D("0.001"), D("0.1")]))
def test_zero_delta_with_step_and_base_fee(target, fee, spot_step, perp_step):
    s, p = spot(step=str(spot_step), min_qty=str(spot_step)), perp(step=str(perp_step), min_qty=str(perp_step))
    try:
        plan = precision.plan_spot_perp_hedge(s, p, target, fee)
    except precision.PrecisionError:
        assume_small = target < perp_step + spot_step
        assert assume_small
        return
    # both legs are exchange-valid multiples
    assert plan.spot_gross_qty == precision.floor_to(plan.spot_gross_qty, s.step)
    assert plan.perp_qty == precision.floor_to(plan.perp_qty, p.step)
    # net base after the base-coin fee covers the short and the residue is below one spot step
    net = fees.net_received_base(Category.SPOT, Side.BUY, plan.spot_gross_qty, fee)
    assert net == plan.spot_net_base
    assert D(0) <= net - plan.perp_base < s.step
    assert plan.perp_base <= target


def test_zero_residue_when_fee_in_quote_and_steps_align():
    plan = precision.plan_spot_perp_hedge(spot(), perp(), D("1.237"), D(0))
    assert plan.residual_base == 0
    assert plan.spot_gross_qty == plan.perp_base == D("1.23")


def test_multiplied_perp_contracts():
    pepe_spot = Instrument(Category.SPOT, "PEPEUSDT", "PEPE", "USDT", D("0.00000001"), D("1"), D("1"),
                           D(10**12), D(1))
    pepe_perp = Instrument(Category.LINEAR, "1000PEPEUSDT", "PEPE", "USDT", D("0.0000001"), D("100"), D("100"),
                           D(10**9), D(5), funding_interval_min=240, multiplier=D(1000))
    plan = precision.plan_spot_perp_hedge(pepe_spot, pepe_perp, D(12_345_678), D("0.001"))
    assert plan.perp_base == D(12_300_000) and plan.perp_qty == D(12_300)
    assert 0 <= plan.residual_base < 1
    assert precision.common_base_step(pepe_spot, pepe_perp) == D(100_000)


def test_hedge_for_actual_fill():
    qty, residue = precision.hedge_for_fill(perp(), D("2.0479"))
    assert qty == D("2.04") and residue == D("0.0079")


def test_validate_order_rejects_bad_sizes():
    s = spot()
    precision.validate_order(s, D("0.01"), D("3000.00"))
    with pytest.raises(precision.PrecisionError):
        precision.validate_order(s, D("0.00005"), D("3000"))
    with pytest.raises(precision.PrecisionError):
        precision.validate_order(s, D("0.001"), D("3000"))        # notional 3 < 5
    with pytest.raises(precision.PrecisionError):
        precision.validate_order(s, D("0.01"), D("3000.001"))


# ------------------------------------------------------------------ fees
def test_fee_currency_rules():
    assert fees.fee_currency(Category.SPOT, Side.BUY, "ETH", "USDT") == "ETH"
    assert fees.fee_currency(Category.SPOT, Side.SELL, "ETH", "USDT") == "USDT"
    assert fees.fee_currency(Category.LINEAR, Side.SELL, "ETH", "USDT") == "USDT"
    book = fees.FeeBook({Category.SPOT: fees.FeeRate(D("0.001"), D("0.001")),
                         Category.LINEAR: fees.FeeRate(D("0.0002"), D("0.00055"))})
    book.update(Category.LINEAR, "BTCUSDT", fees.FeeRate(D("-0.00005"), D("0.0003")))
    assert book.get(Category.LINEAR, "BTCUSDT").maker == D("-0.00005")
    rt = fees.roundtrip_bps([(book.get(Category.SPOT, "X"), False, True),
                             (book.get(Category.LINEAR, "ETHUSDT"), False, True)])
    assert rt == pytest.approx(10 + 10 + 5.5 + 2)


# ------------------------------------------------------------------ slippage
def test_walk_levels_vwap_and_slippage():
    est = walk_levels([100.0, 100.1, 100.5], [1.0, 2.0, 5.0], 3, 2.5, True)
    assert est.vwap_price == pytest.approx((100 + 1.5 * 100.1) / 2.5)
    assert est.slippage_bps == pytest.approx((est.vwap_price - 100) / 100 * 1e4)
    assert est.available_liquidity == 8.0 and est.complete
    sell = walk_levels([99.9, 99.8], [1.0, 1.0], 2, 1.5, False)
    assert sell.slippage_bps == pytest.approx((99.9 - (99.9 + 0.5 * 99.8) / 1.5) / 99.9 * 1e4)


def test_walk_levels_insufficient_depth_is_infinite_cost():
    est = walk_levels([100.0], [1.0], 1, 3.0, True)
    assert not est.complete and est.filled_qty == 1.0 and math.isinf(est.slippage_bps)


# ------------------------------------------------------------------ gatekeeper
def test_gatekeeper_formula_and_rejection():
    ok = gatekeeper.evaluate(30.0, 15.5, 3.0, 1.0, 5.0)
    assert ok.net_ev_bps == pytest.approx(10.5) and ok.admitted
    assert not gatekeeper.evaluate(20.0, 15.5, 3.0, 0.0, 5.0).admitted
    assert not gatekeeper.evaluate(100.0, 10.0, math.inf, 0.0, 5.0).admitted
    assert not gatekeeper.evaluate(math.nan, 0.0, 0.0, 0.0, 5.0).admitted


def test_fundings_in_window_respects_entry_latency_and_interval():
    now = 1_000_000_000_000
    nxt = now + 10 * 60_000                 # next settlement in 10 min, 1h interval
    assert gatekeeper.fundings_in_window(nxt, 60, now, 5_000, 3 * 3_600_000) == 3
    # the hedge would not be done before the first settlement -> it is skipped
    assert gatekeeper.fundings_in_window(nxt, 60, now, 11 * 60_000, 3 * 3_600_000) == 2
    assert gatekeeper.fundings_in_window(nxt, 480, now, 1000, 3 * 3_600_000) == 1


def test_funding_alpha_discounts_by_persistence():
    full = gatekeeper.funding_alpha_bps(0.0001, 1.0, 3, 3)
    assert full == pytest.approx(3.0)
    partial = gatekeeper.funding_alpha_bps(0.0001, 0.5, 3, 3)
    q = 0.5 ** (1 / 3)
    assert partial == pytest.approx(1 + q + q * q)
    assert gatekeeper.funding_alpha_bps(-0.0001, 1.0, 3, 3) == 0.0
    assert gatekeeper.annualised_pct(0.0001, 480) == pytest.approx(10.95)


# ------------------------------------------------------------------ ids
def test_order_ids_deterministic_and_parseable():
    ticks = iter([1000, 1000, 1001])
    f = CycleIdFactory(clock_ms=lambda: next(ticks))
    a, b, c = f.new("fd"), f.new("fd"), f.new("fd")
    assert len({a, b, c}) == 3 and a < b < c
    oid = order_id(a, 2, Purpose.HEDGE, 37)
    assert oid == order_id(a, 2, Purpose.HEDGE, 37)
    assert parse_order_id(oid) == (a, 2, Purpose.HEDGE, 37)
    assert parse_order_id("tb-123abc") is None
    real = CycleIdFactory().new("tri")
    assert len(order_id(real, 9, Purpose.UNWIND, 46655)) <= 36
