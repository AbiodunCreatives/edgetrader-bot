"""Expected value (EV) and related margin / lock calculations.

EV is the average profit or loss per $1 staked if the same bet were repeated
many times. ``+0.035`` means +3.5%.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from edgetrader.math._validate import (
    Number,
    require_decimal_odds,
    require_probability,
)


def ev(p: Number, d: Number) -> Decimal:
    """Expected value per $1 staked: ``p * d - 1``.

    Worked example: ``p = 0.575, d = 1.8 -> +0.035 (+3.5%)``.
    """
    prob = require_probability(p, "p", inclusive=True)
    odds = require_decimal_odds(d, "d")
    return prob * odds - Decimal(1)


@dataclass(frozen=True)
class CrossVenueLock:
    """Result of :func:`cross_venue_lock`."""

    a: Decimal
    """``A = sum(1 / d_i)``: total implied cost of covering every outcome."""
    payout_multiple: Decimal
    """``1 / A``."""
    locked_return: Decimal | None
    """``1 / A - 1`` when ``A < 1`` (a guaranteed profit exists), else ``None``."""

    @property
    def is_locked(self) -> bool:
        return self.locked_return is not None


def cross_venue_lock(ds: Iterable[Number]) -> CrossVenueLock:
    """Check whether backing every outcome at the best available odds locks a profit.

    Worked example: ``1.96 / 2.14 -> A = 0.9775``, ``1 / A = 1.023``
    (about 2.3% locked).

    Note: cross-venue arbitrage is listed as out of scope in BUILD_SPEC.md
    section 2. This function exists only to reproduce the article's worked
    example; the strategy does not use it.
    """
    odds = [require_decimal_odds(d, f"d[{i}]") for i, d in enumerate(ds)]
    if len(odds) < 2:
        raise ValueError(f"need at least 2 outcomes, got {len(odds)}")
    a = sum((Decimal(1) / d for d in odds), Decimal(0))
    payout_multiple = Decimal(1) / a
    locked = payout_multiple - Decimal(1) if a < 1 else None
    return CrossVenueLock(a=a, payout_multiple=payout_multiple, locked_return=locked)


def combo_margin(legs: Sequence[tuple[Number, Number]]) -> Decimal:
    """Combined margin of a multi-leg bet: ``1 - prod(p_k * d_k)``.

    Each leg is ``(p_k, d_k)``: the true probability and the decimal odds offered.

    Worked example: six ``-120`` legs (``d = 1 + 100/120``) each with
    ``p = 0.5`` -> about ``40.7%``.
    """
    if len(legs) == 0:
        raise ValueError("need at least 1 leg")
    product = Decimal(1)
    for index, (p_k, d_k) in enumerate(legs):
        prob = require_probability(p_k, f"p[{index}]", inclusive=True)
        odds = require_decimal_odds(d_k, f"d[{index}]")
        product = product * prob * odds
    return Decimal(1) - product


@dataclass(frozen=True)
class PriceShift:
    """Result of :func:`price_shift`."""

    shift: Decimal
    """``p_close - p_entry`` (probability points, as a fraction)."""
    ratio: Decimal
    """``d_entry / d_close - 1`` where ``d = 1 / p``."""


def price_shift(p_entry: Number, p_close: Number) -> PriceShift:
    """Entry-vs-close price movement (closing line value, CLV).

    A positive shift means the price moved in your favour after entry, which
    is the fastest evidence that entries were better than the market's later
    view.

    Worked example: ``0.44 -> 0.47`` gives ``+0.03`` (+3 points) and
    ``+0.0682`` (+6.8%).
    """
    entry = require_probability(p_entry, "p_entry")
    close = require_probability(p_close, "p_close")
    d_entry = Decimal(1) / entry
    d_close = Decimal(1) / close
    return PriceShift(shift=close - entry, ratio=d_entry / d_close - Decimal(1))

