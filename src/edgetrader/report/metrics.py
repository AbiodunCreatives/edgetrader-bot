"""Performance, closing-line value and honesty statistics (BUILD_SPEC.md, Milestone 6).

Plain language
--------------
* Net P&L: money made or lost after Bayse fees.
* Hit rate: share of trades that won.
* Closing-line value (CLV): the closing market price of the side we bought,
  minus the price we paid. Positive CLV means we bought cheaper than the market
  priced that side near the close, which is an early sign of skill even when
  the win/loss record is still noisy.
* Bootstrap confidence interval: resample the trades many times to see how much
  the average could vary by luck. If the interval includes zero, the result is
  not distinguishable from luck.
* With too few trades the report refuses to judge and says so.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

MIN_TRADES_FOR_VERDICT = 100
MIN_CLV_FOR_VERDICT = 30


@dataclass(frozen=True)
class Interval:
    low: float
    high: float
    mean: float

    @property
    def excludes_zero(self) -> bool:
        return self.low > 0 or self.high < 0


def bootstrap_mean_ci(
    values: Sequence[float],
    confidence: float = 0.95,
    n_boot: int = 2000,
    seed: int = 12345,
) -> Interval | None:
    """Percentile bootstrap CI for the mean. None if fewer than 2 values."""
    n = len(values)
    if n < 2:
        return None
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_boot):
        means.append(sum(values[rng.randrange(n)] for _ in range(n)) / n)
    means.sort()
    alpha = (1.0 - confidence) / 2.0
    lo = means[max(0, int(math.floor(alpha * n_boot)))]
    hi = means[min(n_boot - 1, int(math.ceil((1.0 - alpha) * n_boot)) - 1)]
    return Interval(lo, hi, sum(values) / n)


def max_drawdown(equity: Sequence[Decimal]) -> Decimal:
    """Largest peak-to-trough fall of the equity curve (positive number)."""
    peak: Decimal | None = None
    worst = Decimal(0)
    for value in equity:
        peak = value if peak is None else max(peak, value)
        worst = max(worst, peak - value)
    return worst


def clv(close_mid: float, entry_price: float) -> float:
    """Closing-line value in price points: closing mid of bought side - entry price."""
    return close_mid - entry_price


@dataclass(frozen=True)
class TradeStats:
    n_trades: int
    wins: int
    hit_rate: float | None
    gross_pnl: Decimal  # before fees
    fees: Decimal
    net_pnl: Decimal
    avg_net_return: float | None  # mean pnl / cost
    avg_edge: float | None  # mean model edge at entry
    max_drawdown: Decimal
    return_ci: Interval | None
    n_clv: int
    avg_clv: float | None
    clv_ci: Interval | None
    verdict: str


def summarize_trades(
    *,
    pnls: Sequence[Decimal],
    costs: Sequence[Decimal],
    fees: Sequence[Decimal],
    wins: Sequence[bool],
    edges: Sequence[float | None],
    clvs: Sequence[float | None],
    equity_curve: Sequence[Decimal],
    min_trades: int = MIN_TRADES_FOR_VERDICT,
) -> TradeStats:
    n = len(pnls)
    net = sum(pnls, Decimal(0))
    fee_total = sum(fees, Decimal(0))
    gross = net + fee_total
    n_wins = sum(1 for w in wins if w)
    returns = [float(p / c) for p, c in zip(pnls, costs, strict=True) if c > 0]
    edge_vals = [e for e in edges if e is not None]
    clv_vals = [c for c in clvs if c is not None]
    ret_ci = bootstrap_mean_ci(returns)
    clv_ci = bootstrap_mean_ci(clv_vals)

    if n == 0:
        verdict = "No simulated trades: nothing to judge. No performance claim can be made."
    elif n < min_trades:
        verdict = (
            f"Insufficient sample: {n} trades, below the minimum of {min_trades}. "
            "Results are not evidence of an edge. No performance claim."
        )
    elif ret_ci is not None and ret_ci.low > 0:
        verdict = (
            f"On {n} trades the average net return is positive and its 95% bootstrap "
            "interval excludes zero. Promising, but confirm on later out-of-sample data."
        )
    elif ret_ci is not None and ret_ci.high < 0:
        verdict = (
            f"On {n} trades the average net return is negative and its 95% bootstrap "
            "interval excludes zero. No edge; the strategy loses after fees."
        )
    else:
        verdict = (
            f"On {n} trades the average net return is not distinguishable from zero "
            "(95% bootstrap interval includes zero). No demonstrated edge."
        )

    return TradeStats(
        n_trades=n,
        wins=n_wins,
        hit_rate=(n_wins / n) if n else None,
        gross_pnl=gross,
        fees=fee_total,
        net_pnl=net,
        avg_net_return=(sum(returns) / len(returns)) if returns else None,
        avg_edge=(sum(edge_vals) / len(edge_vals)) if edge_vals else None,
        max_drawdown=max_drawdown(equity_curve),
        return_ci=ret_ci,
        n_clv=len(clv_vals),
        avg_clv=(sum(clv_vals) / len(clv_vals)) if clv_vals else None,
        clv_ci=clv_ci,
        verdict=verdict,
    )


def clv_verdict(n_clv: int, ci: Interval | None, min_n: int = MIN_CLV_FOR_VERDICT) -> str:
    if n_clv < min_n or ci is None:
        return (
            f"CLV sample too small ({n_clv} trades with a closing line, minimum {min_n}). "
            "No conclusion."
        )
    if ci.low > 0:
        return f"Average CLV is positive and its 95% interval excludes zero ({n_clv} trades)."
    if ci.high < 0:
        return f"Average CLV is negative and its 95% interval excludes zero ({n_clv} trades)."
    return f"Average CLV is not distinguishable from zero ({n_clv} trades)."
