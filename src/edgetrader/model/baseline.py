"""Baseline probability model for BTC Up/Down 15-minute markets (BUILD_SPEC section 5).

Plain-language idea
-------------------
The market asks: will BTC finish the 15-minute window at or above the "price to
beat" (S0)? If BTC is already above S0, Up is more likely; how much more depends
on how far it is and how much BTC usually moves in the time left.

Core formula (zero drift assumed over 15 minutes):

    p_up = Phi( ln(S_t / S0) / (sigma * sqrt(tau_eff)) )

* S0    reference "price to beat" (Bayse eventThreshold: the opening
        Chainlink 60-second TWAP).
* S_t   current BTC price. We use the Coinbase/Kraken spot consensus as a
        STAND-IN for Chainlink's price. Spot is not the Chainlink TWAP, so there
        is a small basis error (see docs/BAYSE_RULES.md).
* tau   seconds remaining until the window ends.
* sigma short-horizon volatility: standard deviation of log returns per
        square-root second, estimated with an EWMA of recent BTC ticks.
* Phi   standard normal CDF.

Settlement adjustment. Bayse settles on the Chainlink 60-second TWAP at the
window end, compared with the TWAP at the window start; a tie resolves Up.
The approximation below assumes log-price is a driftless Brownian motion with
volatility sigma and treats the TWAP as an average of the price path.

1. Outside the final 60 seconds (tau > 60): the settlement value is the average
   over the last 60 seconds, not the price at the close. Its variance, measured
   from now, is
       Var = sigma^2 * (tau - 60) + sigma^2 * 60 / 3 = sigma^2 * (tau - 40)
   because the price travels for (tau - 60) seconds before averaging starts, and
   the average of a Brownian path over a window of length L has variance
   sigma^2 * L / 3 around its starting point. So tau_eff = tau - 40.
2. Inside the final 60 seconds (tau <= 60): part of the settlement average is
   already fixed. Let r = tau (seconds still to average) and e = 60 - r
   (seconds already averaged), and let A_obs be the average price observed so
   far in the averaging window. The settlement average is approximately
       A = (e * A_obs + r * A_future) / 60
   and A_future, the average of the remaining path, has mean about S_t and
   variance sigma^2 * r / 3. Working in log space around S_t:
       numerator = (e * ln(A_obs / S0) + r * ln(S_t / S0)) / 60
       sd        = (r / 60) * sigma * sqrt(r / 3)
       p_up      = Phi(numerator / sd)
   If no observed average is supplied, A_obs falls back to S_t (approximation:
   assumes the price so far in the averaging window was near S_t).
   As r -> 0 the outcome becomes known; ties resolve Up.

This is an approximation. It ignores jumps, drift, volatility clustering and
the spot-vs-Chainlink basis. It must be judged by calibration, not assumed.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from statistics import NormalDist
from typing import Literal

from edgetrader.math.normalize import normalize_power, normalize_proportional, normalize_shin

TWAP_WINDOW_SECONDS = 60.0
PROB_CLIP = 1e-6
MIN_SIGMA = 1e-12
# Conservative default model-error band used until calibration supplies one.
DEFAULT_SIGMA_P = 0.10

_NORMAL = NormalDist()

NormalizeMethod = Literal["proportional", "power", "shin"]


def normal_cdf(x: float) -> float:
    """Phi(x): probability that a standard normal draw is <= x."""
    return _NORMAL.cdf(x)


# ---------------------------------------------------------------------------
# Volatility
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PricePoint:
    ts: datetime
    price: float


def ewma_sigma_per_sqrt_second(
    points: Sequence[PricePoint],
    half_life_seconds: float = 300.0,
    min_returns: int = 5,
) -> float | None:
    """EWMA realized volatility, in log-return units per square-root second.

    Ticks arrive at irregular intervals, so each squared log return is divided
    by the seconds between the two ticks, giving a variance per second.
    Newer returns get more weight: a return whose tick is ``age`` seconds older
    than the last tick gets weight ``0.5 ** (age / half_life_seconds)``.

    Returns None if there are fewer than ``min_returns`` usable returns.
    """
    if half_life_seconds <= 0:
        raise ValueError("half_life_seconds must be positive")
    ordered = sorted(points, key=lambda p: p.ts)
    per_second: list[tuple[datetime, float]] = []
    for prev, cur in zip(ordered, ordered[1:], strict=False):
        dt = (cur.ts - prev.ts).total_seconds()
        if dt <= 0 or prev.price <= 0 or cur.price <= 0:
            continue
        r = math.log(cur.price / prev.price)
        per_second.append((cur.ts, r * r / dt))
    if len(per_second) < min_returns:
        return None
    last_ts = per_second[-1][0]
    weight_sum = 0.0
    weighted = 0.0
    for ts, var_per_s in per_second:
        age = (last_ts - ts).total_seconds()
        w = 0.5 ** (age / half_life_seconds)
        weight_sum += w
        weighted += w * var_per_s
    if weight_sum <= 0:
        return None
    return math.sqrt(weighted / weight_sum)


# ---------------------------------------------------------------------------
# Baseline estimate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelEstimate:
    """Model output for P(Up).

    ``p_hat`` is None when inputs are missing. ``sigma_p`` is the model's own
    error band (probability points); a conservative default until calibration
    replaces it with a value measured out of sample.
    """

    p_hat: float | None
    sigma_p: float
    features: dict[str, object] = field(default_factory=dict)
    reason: str | None = None


def clip_probability(p: float, clip: float = PROB_CLIP) -> float:
    return min(max(p, clip), 1.0 - clip)


def _sign_probability(distance: float) -> float:
    """Deterministic outcome when no uncertainty is left. Tie resolves Up."""
    return 1.0 - PROB_CLIP if distance >= 0 else PROB_CLIP


def baseline_probability(
    s0: float | None,
    s_t: float | None,
    tau_seconds: float,
    sigma_per_sqrt_second: float | None,
    *,
    observed_twap_avg: float | None = None,
    sigma_p: float = DEFAULT_SIGMA_P,
    twap_window_seconds: float = TWAP_WINDOW_SECONDS,
) -> ModelEstimate:
    """Estimate P(Up) with the baseline formula and the Bayse TWAP adjustment."""
    features: dict[str, object] = {
        "S0": s0,
        "S_t": s_t,
        "tau_seconds": tau_seconds,
        "sigma_per_sqrt_sec": sigma_per_sqrt_second,
        "observed_twap_avg": observed_twap_avg,
        "twap_adjusted": False,
        "price_source_note": (
            "S_t is Coinbase/Kraken spot consensus, a stand-in for Chainlink TWAP"
        ),
    }

    if s0 is None or s_t is None or s0 <= 0 or s_t <= 0:
        return ModelEstimate(None, sigma_p, features, "missing or non-positive S0 or S_t")

    log_ratio = math.log(s_t / s0)

    if tau_seconds <= 0:
        # Window over: outcome decided by the settlement value. Use the observed
        # averaging-window value if we have it, else S_t. Tie resolves Up.
        settle = observed_twap_avg if observed_twap_avg and observed_twap_avg > 0 else s_t
        features["twap_adjusted"] = True
        features["settled"] = True
        return ModelEstimate(
            _sign_probability(math.log(settle / s0)), sigma_p, features, "window ended"
        )

    if sigma_per_sqrt_second is None:
        return ModelEstimate(None, sigma_p, features, "volatility unavailable")

    sigma = float(sigma_per_sqrt_second)

    if tau_seconds <= twap_window_seconds:
        # Inside the final averaging window (module docstring, case 2).
        r = tau_seconds
        e = twap_window_seconds - r
        has_obs = observed_twap_avg is not None and observed_twap_avg > 0
        a_obs = observed_twap_avg if has_obs and observed_twap_avg is not None else s_t
        numerator = (e * math.log(a_obs / s0) + r * log_ratio) / twap_window_seconds
        sd = (r / twap_window_seconds) * sigma * math.sqrt(r / 3.0)
        features["twap_adjusted"] = True
        features["twap_case"] = "inside_final_window"
        features["observed_avg_is_fallback_to_spot"] = not has_obs
    else:
        # Before the averaging window (case 1): tau_eff = tau - 2L/3.
        numerator = log_ratio
        tau_eff = tau_seconds - 2.0 * twap_window_seconds / 3.0
        sd = sigma * math.sqrt(tau_eff)
        features["twap_adjusted"] = True
        features["twap_case"] = "before_final_window"

    features["numerator"] = numerator
    features["sd"] = sd
    features["tau_eff_seconds"] = (sd / sigma) ** 2 if sigma > MIN_SIGMA else None

    if sigma <= MIN_SIGMA or sd <= MIN_SIGMA:
        # Essentially no movement possible: outcome follows the sign. Tie -> Up.
        features["degenerate_sigma"] = True
        return ModelEstimate(_sign_probability(numerator), sigma_p, features, "zero or tiny sigma")

    p = clip_probability(normal_cdf(numerator / sd))
    return ModelEstimate(p, sigma_p, features)


# ---------------------------------------------------------------------------
# Market as reference
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarketComparison:
    p_hat: float
    p_market: float
    method: str
    difference: float
    threshold: float
    disagreement: bool
    warning: str | None


def market_probability(
    up_price: float,
    down_price: float,
    method: NormalizeMethod = "proportional",
) -> float:
    """Market-implied P(Up) from the Up and Down prices, with the margin removed.

    Prices are 0-1 and act as implied probabilities directly. Use the same kind
    of quote for both sides (both asks, both bids, or both mids).
    """
    if not (0 < up_price < 1 and 0 < down_price < 1):
        raise ValueError("market prices must be strictly between 0 and 1")
    qs = [up_price, down_price]
    if method == "proportional":
        probs = normalize_proportional(qs)
    elif method == "power":
        probs = normalize_power(qs).probabilities
    elif method == "shin":
        probs = normalize_shin(qs).probabilities
    else:
        raise ValueError(f"unknown normalization method {method!r}")
    return float(probs[0])


def compare_with_market(
    p_hat: float,
    up_price: float,
    down_price: float,
    threshold: float = 0.10,
    method: NormalizeMethod = "proportional",
) -> MarketComparison:
    """Compare the model with the market.

    A large gap (|p_hat - p_market| > threshold) is a WARNING to recheck the
    model and its inputs, not a reason to size up: the market aggregates many
    traders, so a big disagreement is often a model error rather than free money.
    """
    p_market = market_probability(up_price, down_price, method)
    diff = p_hat - p_market
    flag = abs(diff) > threshold
    warning = (
        f"model and market disagree by {abs(diff):.3f} (> {threshold:.3f}); "
        "recheck model inputs before trusting this estimate"
        if flag
        else None
    )
    return MarketComparison(p_hat, p_market, method, diff, threshold, flag, warning)
