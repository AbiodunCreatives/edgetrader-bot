"""Sample-size statistics (BUILD_SPEC.md section 3 and section 9)."""

from __future__ import annotations

from decimal import Decimal

from edgetrader.math._validate import Number, require_positive

# z-value used by the article for the required-sample formula.
SAMPLE_Z = Decimal("2.33")


def required_sample(sigma: Number, edge: Number) -> Decimal:
    """Trades needed to distinguish a real edge from luck: ``(2.33 * sigma / edge) ** 2``.

    ``sigma`` is the standard deviation of per-trade returns and ``edge`` is
    the average edge per trade, both as fractions.

    Worked example: ``sigma = 0.89, edge = 0.01 -> ~43,000``.
    """
    s = require_positive(sigma, "sigma")
    e = require_positive(edge, "edge")
    return (SAMPLE_Z * s / e) ** 2
