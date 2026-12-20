"""Shared input validation for the pure math functions.

All money/price functions accept ``Decimal``, ``int``, ``float`` or numeric
strings and convert through ``str`` so that e.g. ``Decimal("0.44")`` stays
exact instead of picking up binary float noise.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

Number = Decimal | int | float | str


def to_decimal(value: Number, name: str) -> Decimal:
    """Convert ``value`` to ``Decimal`` (via ``str``) and reject NaN/inf."""
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a number, got bool")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} is not a valid number: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def require_decimal_odds(value: Number, name: str = "decimal odds") -> Decimal:
    """Decimal odds must be strictly greater than 1 (1.0 pays nothing)."""
    odds = to_decimal(value, name)
    if odds <= 1:
        raise ValueError(f"{name} must be > 1, got {odds}")
    return odds


def require_probability(
    value: Number, name: str = "probability", *, inclusive: bool = False
) -> Decimal:
    """Probability in (0, 1), or [0, 1] when ``inclusive`` is True."""
    prob = to_decimal(value, name)
    if inclusive:
        ok = Decimal(0) <= prob <= Decimal(1)
        bounds = "[0, 1]"
    else:
        ok = Decimal(0) < prob < Decimal(1)
        bounds = "(0, 1)"
    if not ok:
        raise ValueError(f"{name} must be in {bounds}, got {prob}")
    return prob


def require_implied_probs(qs: Iterable[Number], *, min_len: int = 2) -> list[Decimal]:
    """Validate a list of implied probabilities, each strictly between 0 and 1."""
    values = [require_probability(q, f"implied probability[{i}]") for i, q in enumerate(qs)]
    if len(values) < min_len:
        raise ValueError(f"need at least {min_len} outcomes, got {len(values)}")
    return values


def require_non_negative(value: Number, name: str) -> Decimal:
    number = to_decimal(value, name)
    if number < 0:
        raise ValueError(f"{name} must be >= 0, got {number}")
    return number


def require_positive(value: Number, name: str) -> Decimal:
    number = to_decimal(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be > 0, got {number}")
    return number
