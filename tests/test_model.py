"""Tests for the baseline probability model (M3)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from statistics import NormalDist

import pytest

from edgetrader.model.baseline import (
    PricePoint,
    baseline_probability,
    compare_with_market,
    ewma_sigma_per_sqrt_second,
    market_probability,
)

T0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


def test_phi_formula_outside_final_window() -> None:
    # tau = 600 > 60, so tau_eff = 600 - 40 = 560.
    s0, st, sigma = 45000.0, 45050.0, 0.00005
    est = baseline_probability(s0, st, 600.0, sigma)
    expected = NormalDist().cdf(math.log(st / s0) / (sigma * math.sqrt(560.0)))
    assert est.p_hat == pytest.approx(expected, abs=1e-12)
    assert est.features["tau_eff_seconds"] == pytest.approx(560.0)
    assert est.features["twap_case"] == "before_final_window"
    assert est.sigma_p == pytest.approx(0.10)


def test_at_the_money_is_half_and_monotone() -> None:
    assert baseline_probability(100.0, 100.0, 500.0, 1e-4).p_hat == pytest.approx(0.5)
    low = baseline_probability(100.0, 99.9, 500.0, 1e-4).p_hat
    high = baseline_probability(100.0, 100.1, 500.0, 1e-4).p_hat
    assert low is not None and high is not None
    assert low < 0.5 < high


def test_less_time_or_less_vol_makes_lead_more_certain() -> None:
    far = baseline_probability(100.0, 100.05, 800.0, 1e-4).p_hat
    near = baseline_probability(100.0, 100.05, 120.0, 1e-4).p_hat
    assert far is not None and near is not None
    assert near > far


def test_twap_inside_final_window_uses_observed_average() -> None:
    # tau = 30 -> r = 30, e = 30. Observed average so far is below S0, which pulls p down.
    s0, st, sigma = 100.0, 100.02, 1e-4
    r, e = 30.0, 30.0
    a_obs = 99.97
    est = baseline_probability(s0, st, 30.0, sigma, observed_twap_avg=a_obs)
    numerator = (e * math.log(a_obs / s0) + r * math.log(st / s0)) / 60.0
    sd = (r / 60.0) * sigma * math.sqrt(r / 3.0)
    assert est.p_hat == pytest.approx(NormalDist().cdf(numerator / sd), abs=1e-12)
    assert est.features["twap_case"] == "inside_final_window"
    assert est.features["observed_avg_is_fallback_to_spot"] is False
    fallback = baseline_probability(s0, st, 30.0, sigma)
    assert fallback.features["observed_avg_is_fallback_to_spot"] is True
    assert fallback.p_hat is not None and est.p_hat is not None
    assert est.p_hat < fallback.p_hat


def test_twap_adjustment_reduces_uncertainty_near_close() -> None:
    # Same lead 10 s before close should be more decisive than the unadjusted
    # spot formula with sd = sigma*sqrt(10).
    sigma = 1e-4
    est = baseline_probability(100.0, 100.01, 10.0, sigma)
    unadjusted = NormalDist().cdf(math.log(100.01 / 100.0) / (sigma * math.sqrt(10.0)))
    assert est.p_hat is not None
    assert est.p_hat > unadjusted


def test_window_over_tie_resolves_up() -> None:
    tie = baseline_probability(100.0, 100.0, 0.0, 1e-4)
    assert tie.p_hat == pytest.approx(1 - 1e-6)
    down = baseline_probability(100.0, 99.0, -5.0, 1e-4)
    assert down.p_hat == pytest.approx(1e-6)
    # Observed settlement average decides when supplied.
    settled = baseline_probability(100.0, 101.0, 0.0, 1e-4, observed_twap_avg=99.5)
    assert settled.p_hat == pytest.approx(1e-6)


def test_zero_sigma_follows_sign_and_tie_is_up() -> None:
    assert baseline_probability(100.0, 100.5, 300.0, 0.0).p_hat == pytest.approx(1 - 1e-6)
    assert baseline_probability(100.0, 99.5, 300.0, 0.0).p_hat == pytest.approx(1e-6)
    assert baseline_probability(100.0, 100.0, 300.0, 0.0).p_hat == pytest.approx(1 - 1e-6)


def test_extreme_probabilities_are_clipped() -> None:
    est = baseline_probability(100.0, 200.0, 300.0, 1e-6)
    assert est.p_hat is not None and est.p_hat <= 1 - 1e-6
    est = baseline_probability(200.0, 100.0, 300.0, 1e-6)
    assert est.p_hat is not None and est.p_hat >= 1e-6


def test_missing_inputs_return_none() -> None:
    assert baseline_probability(None, 100.0, 300.0, 1e-4).p_hat is None
    assert baseline_probability(100.0, None, 300.0, 1e-4).p_hat is None
    assert baseline_probability(100.0, 100.0, 300.0, None).p_hat is None
    assert baseline_probability(-1.0, 100.0, 300.0, 1e-4).p_hat is None


def test_ewma_sigma_constant_vol_and_insufficient_data() -> None:
    # Alternating +/- 0.1% moves every 5 seconds.
    pts = []
    price = 100.0
    for i in range(40):
        pts.append(PricePoint(T0 + timedelta(seconds=5 * i), price))
        price *= math.exp(0.001 if i % 2 == 0 else -0.001)
    sigma = ewma_sigma_per_sqrt_second(pts)
    assert sigma == pytest.approx(0.001 / math.sqrt(5.0), rel=1e-9)
    assert ewma_sigma_per_sqrt_second(pts[:3]) is None
    # Flat prices -> zero volatility.
    flat = [PricePoint(T0 + timedelta(seconds=5 * i), 100.0) for i in range(10)]
    assert ewma_sigma_per_sqrt_second(flat) == 0.0


def test_ewma_weights_recent_returns_more() -> None:
    # Calm first, then volatile: short half-life should give higher sigma.
    pts = [PricePoint(T0, 100.0)]
    price = 100.0
    for i in range(1, 61):
        step = 0.0001 if i < 40 else 0.002
        price *= math.exp(step if i % 2 == 0 else -step)
        pts.append(PricePoint(T0 + timedelta(seconds=5 * i), price))
    short = ewma_sigma_per_sqrt_second(pts, half_life_seconds=20.0)
    long = ewma_sigma_per_sqrt_second(pts, half_life_seconds=100000.0)
    assert short is not None and long is not None
    assert short > long


def test_market_probability_removes_margin() -> None:
    assert market_probability(0.55, 0.50) == pytest.approx(0.55 / 1.05)
    for method in ("power", "shin"):
        p = market_probability(0.55, 0.50, method)
        assert 0.5 < p < 0.56
    with pytest.raises(ValueError):
        market_probability(1.2, 0.5)


def test_market_disagreement_flag_is_a_warning() -> None:
    cmp = compare_with_market(0.75, 0.50, 0.52, threshold=0.10)
    assert cmp.disagreement
    assert cmp.warning is not None and "recheck" in cmp.warning
    close = compare_with_market(0.52, 0.50, 0.50, threshold=0.10)
    assert not close.disagreement and close.warning is None
