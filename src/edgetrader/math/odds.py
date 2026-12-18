"""Odds conversions and break-even probabilities (BUILD_SPEC.md section 3)."""

from __future__ import annotations

from decimal import Decimal

from edgetrader.math._validate import Number, require_decimal_odds, to_decimal


def american_to_decimal(american: Number) -> Decimal:
    """Convert American odds to decimal odds.

    * Negative odds ``a``: ``1 + 100 / |a|`` (how much you stake to win 100).
    * Positive odds ``a``: ``1 + a / 100`` (profit on a 100 stake, plus the stake).

    Worked examples: ``-125 -> 1.800``, ``+105 -> 2.050``.
    ``0`` is not valid American odds.
    """
    odds = to_decimal(american, "american odds")
    if odds == 0:
        raise ValueError("american odds cannot be 0")
    if odds < 0:
        return Decimal(1) + Decimal(100) / abs(odds)
    return Decimal(1) + odds / Decimal(100)


def breakeven(decimal_odds: Number) -> Decimal:
    """Break-even probability implied by decimal odds: ``q = 1 / d``.

    This is the win probability at which the bet has zero expected value,
    before removing the bookmaker/market margin.

    Worked examples: ``1.800 -> 0.5556 (55.6%)``, ``2.050 -> 0.4878 (48.8%)``.
    """
    odds = require_decimal_odds(decimal_odds)
    return Decimal(1) / odds


def probability_to_decimal(probability: Number) -> Decimal:
    """Decimal odds implied by a share price: ``d = 1 / p``.

    On a binary market a share priced at 44 cents pays $1 if it wins, so its
    decimal odds are ``1 / 0.44``.
    """
    from edgetrader.math._validate import require_probability

    prob = require_probability(probability, "price/probability")
    return Decimal(1) / prob
