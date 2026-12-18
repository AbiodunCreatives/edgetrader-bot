"""Tests for the decision engine gates (M4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from edgetrader.math.fees import bayse_taker_fee
from edgetrader.model.baseline import ModelEstimate
from edgetrader.strategy.engine import (
    Decision,
    EngineConfig,
    Exposure,
    FeedStatus,
    Quote,
    decide,
)

NOW = datetime(2026, 12, 18, 18, 5, tzinfo=UTC)
WINDOW = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
FRESH = FeedStatus(True, False)


def est(p: float | None, sigma_p: float = 0.02) -> ModelEstimate:
    return ModelEstimate(p, sigma_p, {})


def q(bid: str | None, ask: str | None, depth: str = "1000") -> Quote:
    return Quote(
        Decimal(bid) if bid is not None else None,
        Decimal(ask) if ask is not None else None,
        Decimal(depth),
    )


def run(
    *,
    p: float | None = 0.80,
    sigma_p: float = 0.02,
    up: Quote | None = None,
    down: Quote | None = None,
    fee: str | None = "0.10",
    feed: FeedStatus = FRESH,
    seconds_left: float = 400.0,
    exposures: list[Exposure] | None = None,
    bankroll: str = "1000",
    config: EngineConfig | None = None,
    min_order: str | None = "1",
) -> Decision:
    return decide(
        market_id="m1",
        window_start=WINDOW,
        now=NOW,
        seconds_to_expiry=seconds_left,
        up=up or q("0.48", "0.50"),
        down=down or q("0.48", "0.50"),
        estimate=est(p, sigma_p),
        fee_rate=Decimal(fee) if fee is not None else None,
        feed=feed,
        bankroll=Decimal(bankroll),
        exposures=exposures or [],
        min_order=Decimal(min_order) if min_order is not None else None,
        config=config,
    )


def test_strong_edge_enters_up() -> None:
    d = run(p=0.80)
    assert d.action == "ENTER"
    assert d.side == "Up"
    assert d.reason_codes == ("EDGE_OK",)
    assert d.size > 0 and d.shares > 0
    assert d.price == Decimal("0.50")
    assert d.fee == bayse_taker_fee(1, Decimal("0.50"), Decimal("0.10"))


def test_strong_edge_on_down_side() -> None:
    d = run(p=0.20)
    assert d.action == "ENTER" and d.side == "Down"


def test_small_edge_passes_edge_gate() -> None:
    # Fair-ish: model 0.56 vs ask 0.50 plus fee; edge below hurdle.
    d = run(p=0.56, sigma_p=0.05)
    assert d.action == "PASS"
    assert "EDGE_BELOW_HURDLE" in d.reason_codes
    assert d.size == 0


def test_bayse_fee_eats_marginal_edge() -> None:
    # Model 0.56 at ask 0.50. Without a fee the edge is 0.06; with Bayse's 10%
    # fee, fee per share = 0.10 * 0.50 * 0.5 = 0.025, so the edge is 0.035.
    fee = bayse_taker_fee(1, Decimal("0.50"), Decimal("0.10"))
    assert fee == Decimal("0.025")
    cfg = EngineConfig(k_sigma=Decimal("1"), slippage_buffer=Decimal("0"))
    no_fee = run(p=0.56, sigma_p=0.04, fee="0", config=cfg)
    with_fee = run(p=0.56, sigma_p=0.04, fee="0.10", config=cfg)
    assert no_fee.action == "ENTER"
    assert with_fee.action == "PASS"
    assert "EDGE_BELOW_HURDLE" in with_fee.reason_codes


def test_negative_ev_passes_with_zero_stake() -> None:
    d = run(p=0.50)
    assert d.action == "PASS"
    assert "NEGATIVE_EV" in d.reason_codes
    assert d.size == 0 and d.shares == 0


def test_wide_spread_passes() -> None:
    d = run(p=0.85, up=q("0.30", "0.50"), down=q("0.30", "0.50"))
    assert d.action == "PASS" and "SPREAD_TOO_WIDE" in d.reason_codes


def test_insufficient_depth_passes() -> None:
    d = run(p=0.85, up=q("0.48", "0.50", depth="0.5"), down=q("0.48", "0.50", depth="0.5"))
    assert d.action == "PASS" and "INSUFFICIENT_DEPTH" in d.reason_codes


def test_below_minimum_order_passes() -> None:
    # Tiny bankroll makes the Kelly stake smaller than the $1 minimum.
    d = run(p=0.80, bankroll="5")
    assert d.action == "PASS" and "BELOW_MIN_ORDER" in d.reason_codes


def test_time_window_gates() -> None:
    close = run(p=0.85, seconds_left=30)
    assert "TOO_CLOSE_TO_EXPIRY" in close.reason_codes
    far = run(p=0.85, seconds_left=890)
    assert "TOO_FAR_FROM_EXPIRY" in far.reason_codes
    assert close.action == far.action == "PASS"


def test_stale_and_disagreeing_feeds_pass() -> None:
    stale = run(p=0.85, feed=FeedStatus(False, False))
    assert "STALE_DATA" in stale.reason_codes
    dis = run(p=0.85, feed=FeedStatus(True, True))
    assert "FEED_DISAGREEMENT" in dis.reason_codes


def test_missing_model_fee_or_ask_passes() -> None:
    assert "MODEL_UNAVAILABLE" in run(p=None).reason_codes
    assert "FEE_RATE_UNKNOWN" in run(fee=None).reason_codes
    d = run(up=q("0.48", None), down=q("0.48", "0.50"))
    assert "NO_ASK" in d.reason_codes


def test_model_market_disagreement_is_warning_not_size_up() -> None:
    # Market prices Up near 0.60 while the model says 0.80: gap flagged as a
    # warning; the stake is still bounded by the per-market cap.
    d = run(p=0.80, up=q("0.58", "0.60"), down=q("0.38", "0.40"))
    assert d.features.get("model_market_disagreement") is True
    assert d.size <= Decimal("50")
    calm = run(p=0.62)
    assert "model_market_disagreement" not in calm.features


def test_no_averaging_down_same_market() -> None:
    d = run(p=0.85, exposures=[Exposure("m1", WINDOW, Decimal("10"))])
    assert d.action == "PASS" and "ALREADY_EXPOSED_NO_AVERAGING" in d.reason_codes


def test_correlated_exposure_cap_previous_window() -> None:
    prev = WINDOW - timedelta(minutes=15)
    # Previous window already uses the whole 5% correlated cap (50 of 1000).
    d = run(p=0.85, exposures=[Exposure("m0", prev, Decimal("50"))])
    assert d.action == "PASS" and "NO_RISK_BUDGET" in d.reason_codes
    # Older, non-consecutive window does not count as correlated.
    older = WINDOW - timedelta(minutes=45)
    d2 = run(p=0.85, exposures=[Exposure("mx", older, Decimal("50"))])
    assert d2.action == "ENTER"


def test_correlated_cap_reduces_stake() -> None:
    full = run(p=0.85)
    prev = WINDOW - timedelta(minutes=15)
    reduced = run(p=0.85, exposures=[Exposure("m0", prev, Decimal("40"))])
    assert full.action == "ENTER"
    assert reduced.action == "ENTER"
    assert reduced.size <= Decimal("10")
    assert reduced.size < full.size


def test_stake_respects_per_market_cap_and_kelly_cap() -> None:
    d = run(p=0.95, up=q("0.48", "0.50"), down=q("0.48", "0.50"))
    assert d.action == "ENTER"
    assert d.size <= Decimal("50")  # 5% of 1000
    with pytest.raises(ValueError):
        EngineConfig(kelly_fraction=Decimal("0.6"))


def test_k_sigma_below_one_rejected_in_live_mode() -> None:
    with pytest.raises(ValueError):
        EngineConfig(k_sigma=Decimal("0.5"), live_mode=True)


def test_features_record_overround_and_breakeven() -> None:
    d = run(p=0.80, up=q("0.48", "0.52"), down=q("0.46", "0.50"))
    assert "overround_asks" in d.features
    assert "breakeven_up" in d.features
    assert Decimal(d.features["overround_asks"]) == Decimal("0.02")
