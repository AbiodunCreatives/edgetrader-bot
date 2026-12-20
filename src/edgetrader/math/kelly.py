"""Kelly stake sizing (BUILD_SPEC.md section 3).

The Kelly fraction is the share of bankroll that maximises long-run growth
for a known edge. Because our probability is only an estimate, the spec uses
*fractional* Kelly (default 0.25, max 0.5) and then caps the stake.
Stake size must come only from these functions plus caps: no martingale,
no averaging down, no recovery sizing (AGENTS.md section 2.4).
"""

from __future__ import annotations

from decimal import Decimal

from edgetrader.math._validate import (
    Number,
    require_decimal_odds,
    require_probability,
    to_decimal,
)


def kelly(p: Number, d: Number) -> Decimal:
    """Full Kelly fraction of bankroll: ``(p * d - 1) / (d - 1)``.

    A negative result means there is no edge, so the stake should be zero.
    This function returns the raw (possibly negative) value; use
    :func:`kelly_stake_fraction` or :func:`fractional_kelly` for sizing,
    which clamp negatives to 0.

    Worked example: ``p = 0.575, d = 1.8 -> 0.04375 (4.4%)``.
    """
    prob = require_probability(p, "p", inclusive=True)
    odds = require_decimal_odds(d, "d")
    return (prob * odds - Decimal(1)) / (odds - Decimal(1))


def kelly_stake_fraction(p: Number, d: Number) -> Decimal:
    """Full Kelly clamped at 0 (never a negative stake)."""
    return max(kelly(p, d), Decimal(0))


def fractional_kelly(p: Number, d: Number, frac: Number) -> Decimal:
    """Fractional Kelly: ``frac * max(kelly(p, d), 0)``.

    ``frac`` must be in ``(0, 1]``. Negative Kelly is clamped to 0 before
    scaling, so a negative edge always yields a zero stake.

    Worked example: ``p = 0.575, d = 1.8, frac = 0.25 -> ~0.0109 (1.1%)``.
    """
    fraction = to_decimal(frac, "frac")
    if not (Decimal(0) < fraction <= Decimal(1)):
        raise ValueError(f"frac must be in (0, 1], got {fraction}")
    return fraction * kelly_stake_fraction(p, d)
