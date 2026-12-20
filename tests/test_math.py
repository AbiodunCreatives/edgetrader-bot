"""Unit tests for edgetrader.math reproducing the BUILD_SPEC.md section 3 worked examples."""

from __future__ import annotations

from decimal import Decimal

import pytest

from edgetrader.math import (
    american_to_decimal,
    breakeven,
    combo_margin,
    cross_venue_lock,
    ev,
    ev_maker,
    ev_taker,
    fractional_kelly,
    kelly,
    kelly_stake_fraction,
    normalize_power,
    normalize_proportional,
    normalize_shin,
    overround,
    price_shift,
    probability_to_decimal,
    required_sample,
    taker_fee,
    taker_fee_per_share,
)

D = Decimal


def pct(value: Decimal, places: str = "0.1") -> Decimal:
    """Express a fraction as a percentage rounded to ``places``."""
    return (value * 100).quantize(D(places))


def implied(american: int) -> Decimal:
    return breakeven(american_to_decimal(american))


# ── Odds ─────────────────────────────────────────────────────────────────────


def test_american_to_decimal_worked_examples() -> None:
    assert american_to_decimal(-125).quantize(D("0.001")) == D("1.800")
    assert american_to_decimal(105).quantize(D("0.001")) == D("2.050")


def test_american_to_decimal_even_money() -> None:
    assert american_to_decimal(100) == 2
    assert american_to_decimal(-100) == 2


def test_american_to_decimal_accepts_strings_and_decimals() -> None:
    assert american_to_decimal("-125") == american_to_decimal(D(-125))


def test_american_zero_rejected() -> None:
    with pytest.raises(ValueError):
        american_to_decimal(0)


def test_breakeven_worked_examples() -> None:
    assert pct(breakeven("1.800")) == D("55.6")
    assert pct(breakeven("2.050")) == D("48.8")


@pytest.mark.parametrize("bad", ["1", "0.5", "0", "-2"])
def test_breakeven_rejects_odds_not_above_one(bad: str) -> None:
    with pytest.raises(ValueError):
        breakeven(bad)


def test_probability_to_decimal() -> None:
    assert probability_to_decimal("0.5") == 2
    with pytest.raises(ValueError):
        probability_to_decimal("0")


# ── Normalization ────────────────────────────────────────────────────────────


def test_overround_worked_example() -> None:
    result = overround([implied(-125), implied(105)])
    assert pct(result) == D("4.3")


def test_overround_needs_two_outcomes() -> None:
    with pytest.raises(ValueError):
        overround(["0.5"])


def test_normalize_proportional_three_way() -> None:
    qs = [D(1) / D("1.85"), D(1) / D("3.75"), D(1) / D("4.20")]
    result = normalize_proportional(qs)
    assert [pct(p) for p in result] == [D("51.7"), D("25.5"), D("22.8")]
    assert sum(result) == pytest.approx(D(1))


def test_normalize_proportional_rejects_out_of_range() -> None:
    with pytest.raises(ValueError):
        normalize_proportional(["0.5", "1.2"])
    with pytest.raises(ValueError):
        normalize_proportional(["0.5", "0"])


def test_normalize_power_worked_example() -> None:
    result = normalize_power([implied(-125), implied(105)])
    assert [pct(p) for p in result.probabilities] == [D("53.5"), D("46.5")]
    assert result.k.quantize(D("0.001")) == D("1.065")
    assert sum(result.probabilities) == pytest.approx(D(1), abs=D("1e-12"))


def test_normalize_power_no_margin_gives_k_one() -> None:
    result = normalize_power(["0.5", "0.5"])
    assert result.k == pytest.approx(D(1), abs=D("1e-9"))


def test_normalize_shin_worked_example() -> None:
    result = normalize_shin([implied(-125), implied(105)])
    assert [pct(p) for p in result.probabilities] == [D("53.4"), D("46.6")]
    assert result.z.quantize(D("0.001")) == D("0.043")
    assert sum(result.probabilities) == pytest.approx(D(1), abs=D("1e-12"))


def test_normalize_shin_without_margin_falls_back_to_proportional() -> None:
    result = normalize_shin(["0.45", "0.55"])
    assert result.z == 0
    assert result.probabilities == normalize_proportional(["0.45", "0.55"])


# ── EV, Kelly ────────────────────────────────────────────────────────────────


def test_ev_worked_example() -> None:
    assert pct(ev("0.575", "1.8")) == D("3.5")


def test_ev_negative_when_no_edge() -> None:
    assert ev("0.5", "1.8") < 0


def test_ev_rejects_bad_probability() -> None:
    with pytest.raises(ValueError):
        ev("1.5", "1.8")
    with pytest.raises(ValueError):
        ev("-0.1", "1.8")


def test_kelly_worked_example() -> None:
    assert pct(kelly("0.575", "1.8")) == D("4.4")


def test_kelly_negative_is_raw_but_stake_fraction_clamps_to_zero() -> None:
    assert kelly("0.5", "1.8") < 0
    assert kelly_stake_fraction("0.5", "1.8") == 0
    assert fractional_kelly("0.5", "1.8", "0.25") == 0


def test_fractional_kelly_worked_example() -> None:
    assert pct(fractional_kelly("0.575", "1.8", "0.25")) == D("1.1")


@pytest.mark.parametrize("frac", ["0", "-0.25", "1.5"])
def test_fractional_kelly_rejects_bad_fraction(frac: str) -> None:
    with pytest.raises(ValueError):
        fractional_kelly("0.575", "1.8", frac)


# ── Locks, combos, price shift ───────────────────────────────────────────────


def test_cross_venue_lock_worked_example() -> None:
    result = cross_venue_lock(["1.96", "2.14"])
    assert result.a.quantize(D("0.0001")) == D("0.9775")
    assert result.payout_multiple.quantize(D("0.001")) == D("1.023")
    assert result.locked_return is not None
    assert pct(result.locked_return) == D("2.3")
    assert result.is_locked


def test_cross_venue_lock_none_when_no_lock() -> None:
    result = cross_venue_lock(["1.8", "2.05"])
    assert result.locked_return is None
    assert not result.is_locked


def test_combo_margin_six_minus_120_legs() -> None:
    odds = american_to_decimal(-120)
    result = combo_margin([(D("0.5"), odds)] * 6)
    assert pct(result) == D("40.7")


def test_combo_margin_empty_rejected() -> None:
    with pytest.raises(ValueError):
        combo_margin([])


def test_price_shift_worked_example() -> None:
    result = price_shift("0.44", "0.47")
    assert result.shift == D("0.03")
    assert pct(result.ratio) == D("6.8")


def test_price_shift_negative_when_price_falls() -> None:
    result = price_shift("0.47", "0.44")
    assert result.shift < 0
    assert result.ratio < 0


def test_price_shift_rejects_zero_or_one() -> None:
    with pytest.raises(ValueError):
        price_shift("0", "0.5")
    with pytest.raises(ValueError):
        price_shift("0.5", "1")


# ── Sample size ──────────────────────────────────────────────────────────────


def test_required_sample_worked_example() -> None:
    result = required_sample("0.89", "0.01")
    assert round(result / 1000) == 43
    assert result.quantize(D("0.01")) == D("43002.32")


def test_required_sample_rejects_non_positive() -> None:
    with pytest.raises(ValueError):
        required_sample("0.89", "0")
    with pytest.raises(ValueError):
        required_sample("-1", "0.01")


# ── Fees ─────────────────────────────────────────────────────────────────────


def test_taker_fee_formula() -> None:
    # 100 shares at 0.50, rate 0.05: 100 * 0.05 * 0.5 * 0.5 = 1.25
    assert taker_fee(100, "0.50", "0.05") == D("1.2500")


def test_taker_fee_near_half_is_about_2_5_percent_of_stake() -> None:
    # Spec section 13: roughly 2.5% of stake near 50 cents at rate 0.05.
    fee = taker_fee_per_share("0.50", "0.05")
    assert fee / D("0.50") == D("0.025")


def test_taker_fee_symmetric_and_zero_at_extremes() -> None:
    assert taker_fee(10, "0.30", "0.05") == taker_fee(10, "0.70", "0.05")
    assert taker_fee(10, "0", "0.05") == 0
    assert taker_fee(10, "1", "0.05") == 0


def test_taker_fee_zero_rate_means_no_fee() -> None:
    assert taker_fee(10, "0.5", "0") == 0


@pytest.mark.parametrize(
    ("shares", "price", "rate"),
    [("-1", "0.5", "0.05"), ("1", "1.2", "0.05"), ("1", "-0.1", "0.05"), ("1", "0.5", "-0.01")],
)
def test_taker_fee_rejects_invalid_inputs(shares: str, price: str, rate: str) -> None:
    with pytest.raises(ValueError):
        taker_fee(shares, price, rate)


def test_ev_taker_subtracts_fee_from_edge() -> None:
    no_fee = ev_taker("0.55", "0.50", "0")
    with_fee = ev_taker("0.55", "0.50", "0.05")
    assert no_fee == D("0.55") / D("0.50") - 1
    assert with_fee < no_fee
    cost = D("0.50") + D("0.05") * D("0.50") * D("0.50")
    assert with_fee == D("0.55") / cost - 1


def test_ev_taker_rejects_zero_or_one_ask() -> None:
    with pytest.raises(ValueError):
        ev_taker("0.5", "0", "0.05")
    with pytest.raises(ValueError):
        ev_taker("0.5", "1", "0.05")


def test_ev_maker_fill_probability_haircut() -> None:
    full = ev_maker("0.55", "0.50", "1")
    half = ev_maker("0.55", "0.50", "0.5")
    none = ev_maker("0.55", "0.50", "0")
    assert full == D("0.55") / D("0.50") - 1  # maker pays no fee
    assert half == full / 2
    assert none == 0


def test_ev_maker_better_than_taker_when_filled_at_lower_price() -> None:
    maker = ev_maker("0.55", "0.49", "1")
    taker = ev_taker("0.55", "0.50", "0.05")
    assert maker > taker


def test_ev_maker_rejects_bad_fill_prob() -> None:
    with pytest.raises(ValueError):
        ev_maker("0.55", "0.50", "1.1")
