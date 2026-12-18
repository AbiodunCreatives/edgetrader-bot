"""Pure money-math functions (BUILD_SPEC.md section 3).

Note: this package is ``edgetrader.math``; the standard library ``math``
module is unaffected because imports inside the package are absolute.
"""

from edgetrader.math.ev import (
    CrossVenueLock,
    PriceShift,
    combo_margin,
    cross_venue_lock,
    ev,
    price_shift,
)
from edgetrader.math.fees import (
    bayse_taker_fee,
    ev_maker,
    ev_taker,
    taker_fee,
    taker_fee_per_share,
)
from edgetrader.math.kelly import fractional_kelly, kelly, kelly_stake_fraction
from edgetrader.math.normalize import (
    PowerResult,
    ShinResult,
    normalize_power,
    normalize_proportional,
    normalize_shin,
    overround,
)
from edgetrader.math.odds import american_to_decimal, breakeven, probability_to_decimal
from edgetrader.math.stats import required_sample

__all__ = [
    "bayse_taker_fee",
    "CrossVenueLock",
    "PowerResult",
    "PriceShift",
    "ShinResult",
    "american_to_decimal",
    "breakeven",
    "combo_margin",
    "cross_venue_lock",
    "ev",
    "ev_maker",
    "ev_taker",
    "fractional_kelly",
    "kelly",
    "kelly_stake_fraction",
    "normalize_power",
    "normalize_proportional",
    "normalize_shin",
    "overround",
    "price_shift",
    "probability_to_decimal",
    "required_sample",
    "taker_fee",
    "taker_fee_per_share",
]
