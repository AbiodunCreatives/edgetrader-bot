"""Removing the market margin (overround) from implied probabilities.

Implied probabilities from prices usually add up to more than 100%. The
excess is the *overround* (the market's built-in margin). Normalizing turns
them back into probabilities that add up to 100%. Three methods are provided
(BUILD_SPEC.md section 3).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal

from edgetrader.math._validate import Number, require_implied_probs

_TOLERANCE = 1e-14
_MAX_ITERATIONS = 200


def overround(qs: Iterable[Number]) -> Decimal:
    """Overround ``S - 1`` where ``S = sum(qs)``.

    Worked example: ``(1/1.8, 1/2.05) -> 0.0434`` (about 4.3 points).
    """
    values = require_implied_probs(qs)
    return sum(values, Decimal(0)) - Decimal(1)


def normalize_proportional(qs: Iterable[Number]) -> list[Decimal]:
    """Proportional normalization: ``q_i / S``.

    Worked example: 3-way decimal odds ``1.85 / 3.75 / 4.20`` give implied
    probabilities whose normalized values are about ``51.7% / 25.5% / 22.8%``.
    """
    values = require_implied_probs(qs)
    total = sum(values, Decimal(0))
    return [q / total for q in values]


def _bisect(func: Callable[[float], float], low: float, high: float) -> float:
    """Bisection root finder for a monotone function with a sign change."""
    f_low = func(low)
    f_high = func(high)
    if f_low == 0:
        return low
    if f_high == 0:
        return high
    if (f_low > 0) == (f_high > 0):
        raise ValueError("could not bracket a root for normalization")
    for _ in range(_MAX_ITERATIONS):
        mid = (low + high) / 2.0
        f_mid = func(mid)
        if abs(f_mid) < _TOLERANCE or (high - low) / 2.0 < _TOLERANCE:
            return mid
        if (f_mid > 0) == (f_low > 0):
            low, f_low = mid, f_mid
        else:
            high = mid
    return (low + high) / 2.0


@dataclass(frozen=True)
class PowerResult:
    """Result of power normalization."""

    probabilities: list[Decimal]
    k: Decimal


def normalize_power(qs: Iterable[Number]) -> PowerResult:
    """Power normalization: find ``k`` such that ``sum(q_i ** k) = 1``.

    Unlike the proportional method, raising to a power shrinks long shots
    more than favourites (the favourite-longshot adjustment).

    Worked example: ``-125 / +105 -> ~53.5% / 46.5%`` with ``k ~ 1.065``.
    If the implied probabilities already sum to 1, ``k = 1``.
    """
    values = require_implied_probs(qs)
    floats = [float(q) for q in values]

    def gap(k: float) -> float:
        # float ** float is typed as Any in typeshed (it can return complex).
        total = sum(float(q**k) for q in floats)
        return total - 1.0

    # q_i < 1, so q_i**k decreases as k grows: gap is strictly decreasing.
    k = _bisect(gap, 1e-6, 100.0)
    powered = [q**k for q in floats]
    total = sum(powered)
    probabilities = [Decimal(repr(p / total)) for p in powered]
    return PowerResult(probabilities=probabilities, k=Decimal(repr(k)))


@dataclass(frozen=True)
class ShinResult:
    """Result of Shin normalization."""

    probabilities: list[Decimal]
    z: Decimal


def _shin_probabilities(qs: list[float], z: float) -> list[float]:
    booksum = sum(qs)
    result: list[float] = []
    for q in qs:
        inside = z * z + 4.0 * (1.0 - z) * q * q / booksum
        p: float = (inside**0.5 - z) / (2.0 * (1.0 - z))
        result.append(p)
    return result


def normalize_shin(qs: Iterable[Number]) -> ShinResult:
    """Shin's method: assumes a fraction ``z`` of money comes from insiders.

    ``p_i = (sqrt(z^2 + 4 (1 - z) q_i^2 / S) - z) / (2 (1 - z))`` with
    ``S = sum(q)``, and ``z`` chosen so the ``p_i`` sum to 1.

    Worked example: ``-125 / +105 -> ~53.4% / 46.6%`` with ``z ~ 0.043``.

    If the implied probabilities sum to 1 or less (no margin), ``z = 0`` and
    the result is the proportional normalization.
    """
    values = require_implied_probs(qs)
    floats = [float(q) for q in values]
    booksum = sum(floats)

    if booksum <= 1.0:
        proportional = [Decimal(repr(q / booksum)) for q in floats]
        return ShinResult(probabilities=proportional, z=Decimal(0))

    def gap(z: float) -> float:
        return sum(_shin_probabilities(floats, z)) - 1.0

    z = _bisect(gap, 0.0, 1.0 - 1e-9)
    probs = _shin_probabilities(floats, z)
    total = sum(probs)
    probabilities = [Decimal(repr(p / total)) for p in probs]
    return ShinResult(probabilities=probabilities, z=Decimal(repr(z)))
