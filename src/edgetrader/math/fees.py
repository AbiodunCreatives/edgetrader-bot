"""Venue fee model and fee-aware expected value (BUILD_SPEC.md section 3).

IMPORTANT (venue note): BUILD_SPEC.md quotes a Polymarket-style taker fee
``fee = shares * fee_rate * p * (1 - p)`` with makers paying 0. This project
targets **Bayse Market**, whose official fee formula is DIFFERENT:

    fee = fee_rate * shares * p * max(1 - p, 0.5)      (capped at $1,000 per trade)

Source: https://docs.bayse.markets/concepts/fees (checked 2026-12-18). On CLOB
markets only takers pay; makers pay no fee. Use ``bayse_taker_fee`` for Bayse.
``taker_fee`` below keeps the spec's Polymarket-style formula for reproducing
the spec. The fee rate is always passed in by the caller from market metadata
(Bayse field ``feePercentage`` / 100; observed 10 on BTC 15m markets), never
hard-coded.
"""

from __future__ import annotations

from decimal import Decimal

from edgetrader.math._validate import (
    Number,
    require_non_negative,
    require_probability,
)


def taker_fee(shares: Number, price: Number, rate: Number) -> Decimal:
    """Taker fee for ``shares`` bought at ``price``: ``shares * rate * p * (1 - p)``.

    ``rate`` must come from market metadata. ``price`` may be 0 or 1, in which
    case the fee is 0 under this formula. Prices outside [0, 1], and negative
    shares or rates, are rejected.
    """
    share_count = require_non_negative(shares, "shares")
    p = require_probability(price, "price", inclusive=True)
    fee_rate = require_non_negative(rate, "rate")
    return share_count * fee_rate * p * (Decimal(1) - p)


def taker_fee_per_share(price: Number, rate: Number) -> Decimal:
    """Taker fee for a single share at ``price``."""
    return taker_fee(1, price, rate)


def ev_taker(p_model: Number, ask: Number, fee_rate: Number) -> Decimal:
    """Fee-aware EV of buying one share as a taker at the ask.

    ``cost = ask + fee_per_share``; ``EV = p_model / cost - 1``.

    A binary share pays $1 if it wins, so ``p_model`` is the expected payout
    and dividing by the all-in cost gives the return per $1 spent.
    """
    p = require_probability(p_model, "p_model", inclusive=True)
    ask_price = require_probability(ask, "ask")
    fee = taker_fee_per_share(ask_price, fee_rate)
    cost = ask_price + fee
    return p / cost - Decimal(1)


def ev_maker(p_model: Number, bid: Number, fill_prob: Number) -> Decimal:
    """EV of a resting (maker) limit buy at ``bid``, with a fill-probability haircut.

    Makers are assumed to pay no fee (per BUILD_SPEC.md section 3; verify for
    Bayse in M2). If filled, the return is ``p_model / bid - 1``; if not
    filled, the return is 0. So::

        EV_maker = fill_prob * (p_model / bid - 1)

    Caveat: orders tend to fill exactly when the price moves against you
    (adverse selection), so ``fill_prob`` should be estimated conservatively.
    """
    p = require_probability(p_model, "p_model", inclusive=True)
    bid_price = require_probability(bid, "bid")
    fill = require_probability(fill_prob, "fill_prob", inclusive=True)
    return fill * (p / bid_price - Decimal(1))


BAYSE_FEE_CAP_USD = Decimal("1000")


def bayse_taker_fee(
    shares: Number,
    price: Number,
    rate: Number,
    cap: Number | None = BAYSE_FEE_CAP_USD,
) -> Decimal:
    """Bayse taker fee: ``rate * shares * price * max(1 - price, 0.5)``, capped.

    Source: https://docs.bayse.markets/concepts/fees (checked 2026-12-18).
    The cap is "$1,000 per trade" in the docs; pass ``cap=None`` to disable it,
    or the NGN equivalent if trading in NGN (not documented; verify before use).
    On buys the fee is deducted from shares received; on sells from proceeds.
    """
    share_count = require_non_negative(shares, "shares")
    p = require_probability(price, "price", inclusive=True)
    fee_rate = require_non_negative(rate, "rate")
    factor = max(Decimal(1) - p, Decimal("0.5"))
    fee = fee_rate * share_count * p * factor
    if cap is not None:
        cap_value = require_non_negative(cap, "cap")
        fee = min(fee, cap_value)
    return fee
