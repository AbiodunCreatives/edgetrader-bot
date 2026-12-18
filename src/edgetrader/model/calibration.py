"""Calibration and evaluation of probability forecasts (BUILD_SPEC section 5).

Plain language
--------------
* Brier score: average of (forecast - outcome)^2, where outcome is 1 for Up and
  0 for Down. Lower is better. Always saying 50% scores 0.25.
* Log loss: penalises confident wrong forecasts heavily. Lower is better.
  Always saying 50% scores ln(2) = 0.6931.
* Reliability table: groups forecasts into 5% bands and compares the average
  forecast in each band with how often Up actually happened.
* Calibration slope/intercept: fit a logistic regression
      logit(P(Up)) = intercept + slope * logit(forecast)
  A perfectly calibrated forecast has intercept 0 and slope 1. Slope below 1
  means forecasts are too extreme; slope above 1 means too timid.

Recalibration (Platt = logistic, isotonic = monotone step fit) is fitted on the
earlier part of the data only and scored once on the later holdout part.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np
from numpy.typing import NDArray

NAIVE_BRIER = 0.25
NAIVE_LOG_LOSS = math.log(2.0)
EPS = 1e-6

FloatArray = NDArray[np.float64]


def _check(probs: Sequence[float], outcomes: Sequence[int]) -> tuple[FloatArray, FloatArray]:
    if len(probs) != len(outcomes):
        raise ValueError("probs and outcomes must have the same length")
    if len(probs) == 0:
        raise ValueError("need at least one forecast")
    p = np.clip(np.asarray(probs, dtype=np.float64), EPS, 1.0 - EPS)
    y = np.asarray(outcomes, dtype=np.float64)
    if not np.all((y == 0) | (y == 1)):
        raise ValueError("outcomes must be 0 or 1")
    return p, y


def brier_score(probs: Sequence[float], outcomes: Sequence[int]) -> float:
    p, y = _check(probs, outcomes)
    return float(np.mean((p - y) ** 2))


def log_loss(probs: Sequence[float], outcomes: Sequence[int]) -> float:
    p, y = _check(probs, outcomes)
    return float(-np.mean(y * np.log(p) + (1.0 - y) * np.log(1.0 - p)))


def logit(p: FloatArray) -> FloatArray:
    q = np.clip(p, EPS, 1.0 - EPS)
    return np.log(q / (1.0 - q))


def sigmoid(x: FloatArray) -> FloatArray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -700, 700)))


# ---------------------------------------------------------------------------
# Reliability table
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReliabilityBin:
    lower: float
    upper: float
    count: int
    mean_predicted: float | None
    empirical_up_frequency: float | None
    gap: float | None  # empirical - predicted


def reliability_table(
    probs: Sequence[float], outcomes: Sequence[int], bin_width: float = 0.05
) -> list[ReliabilityBin]:
    """Bins [0, w), [w, 2w), ..., up to and including 1.0 in the last bin."""
    p, y = _check(probs, outcomes)
    n_bins = round(1.0 / bin_width)
    index = np.minimum((p / bin_width).astype(int), n_bins - 1)
    table: list[ReliabilityBin] = []
    for b in range(n_bins):
        mask = index == b
        count = int(mask.sum())
        lower = b * bin_width
        upper = 1.0 if b == n_bins - 1 else (b + 1) * bin_width
        if count == 0:
            table.append(ReliabilityBin(lower, upper, 0, None, None, None))
            continue
        mean_p = float(p[mask].mean())
        freq = float(y[mask].mean())
        table.append(ReliabilityBin(lower, upper, count, mean_p, freq, freq - mean_p))
    return table


# ---------------------------------------------------------------------------
# Logistic fit (used for calibration slope and Platt scaling)
# ---------------------------------------------------------------------------


def fit_logistic(
    x: FloatArray, y: FloatArray, l2: float = 1e-6, max_iter: int = 100
) -> tuple[float, float]:
    """Fit P(y=1) = sigmoid(a + b*x) by Newton's method. Returns (a, b)."""
    a, b = 0.0, 1.0
    design = np.column_stack([np.ones_like(x), x])
    for _ in range(max_iter):
        eta = a + b * x
        mu = sigmoid(eta)
        w = np.maximum(mu * (1.0 - mu), 1e-12)
        grad = design.T @ (y - mu) - l2 * np.array([a, b])
        hess = design.T @ (design * w[:, None]) + l2 * np.eye(2)
        try:
            step = np.linalg.solve(hess, grad)
        except np.linalg.LinAlgError:
            break
        a += float(step[0])
        b += float(step[1])
        if float(np.max(np.abs(step))) < 1e-10:
            break
    return a, b


def calibration_slope_intercept(
    probs: Sequence[float], outcomes: Sequence[int]
) -> tuple[float | None, float | None]:
    """Logistic calibration intercept and slope. None if outcomes are all one class."""
    p, y = _check(probs, outcomes)
    if y.min() == y.max() or len(p) < 3 or float(np.std(p)) == 0.0:
        return None, None
    a, b = fit_logistic(logit(p), y)
    return a, b


# ---------------------------------------------------------------------------
# Recalibration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlattScaler:
    intercept: float
    slope: float

    def apply(self, probs: Sequence[float]) -> list[float]:
        p = np.clip(np.asarray(probs, dtype=np.float64), EPS, 1 - EPS)
        out = sigmoid(self.intercept + self.slope * logit(p))
        return [float(v) for v in np.clip(out, EPS, 1 - EPS)]


def fit_platt(probs: Sequence[float], outcomes: Sequence[int]) -> PlattScaler:
    p, y = _check(probs, outcomes)
    if y.min() == y.max():
        raise ValueError("Platt scaling needs both Up and Down outcomes in training data")
    a, b = fit_logistic(logit(p), y)
    return PlattScaler(a, b)


@dataclass(frozen=True)
class IsotonicCalibrator:
    """Monotone non-decreasing step function from pool-adjacent-violators."""

    thresholds: tuple[float, ...]
    values: tuple[float, ...]

    def apply(self, probs: Sequence[float]) -> list[float]:
        xs = np.asarray(self.thresholds)
        vs = np.asarray(self.values)
        out: list[float] = []
        for p in probs:
            idx = int(np.searchsorted(xs, p, side="right")) - 1
            idx = min(max(idx, 0), len(vs) - 1)
            out.append(float(min(max(vs[idx], EPS), 1 - EPS)))
        return out


def fit_isotonic(probs: Sequence[float], outcomes: Sequence[int]) -> IsotonicCalibrator:
    """Isotonic regression via pool adjacent violators (PAV), pure numpy."""
    p, y = _check(probs, outcomes)
    order = np.argsort(p, kind="stable")
    xs = p[order]
    ys = y[order]
    # blocks: [start value x, weighted mean, weight]
    blocks: list[list[float]] = []
    for xi, yi in zip(xs, ys, strict=True):
        blocks.append([float(xi), float(yi), 1.0])
        while len(blocks) > 1 and blocks[-2][1] > blocks[-1][1]:
            x2, m2, w2 = blocks.pop()
            x1, m1, w1 = blocks.pop()
            blocks.append([x1, (m1 * w1 + m2 * w2) / (w1 + w2), w1 + w2])
    thresholds: list[float] = []
    values: list[float] = []
    # expand block means back; threshold is the first x of each block
    pos = 0
    for bx, bm, bw in blocks:
        thresholds.append(bx)
        values.append(bm)
        pos += int(bw)
    return IsotonicCalibrator(tuple(thresholds), tuple(values))


def chronological_split(n: int, holdout_frac: float) -> int:
    """Index where the holdout starts. Data must already be sorted by time."""
    if not 0 < holdout_frac < 1:
        raise ValueError("holdout_frac must be between 0 and 1")
    cut = int(math.floor(n * (1.0 - holdout_frac)))
    return min(max(cut, 1), max(n - 1, 1))


# ---------------------------------------------------------------------------
# Evaluation report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScoreSet:
    n: int
    brier: float | None
    log_loss: float | None
    intercept: float | None = None
    slope: float | None = None


def score(probs: Sequence[float], outcomes: Sequence[int]) -> ScoreSet:
    if len(probs) == 0:
        return ScoreSet(0, None, None)
    a, b = calibration_slope_intercept(probs, outcomes)
    return ScoreSet(len(probs), brier_score(probs, outcomes), log_loss(probs, outcomes), a, b)


def brier_difference_stderr(probs: Sequence[float], outcomes: Sequence[int]) -> float | None:
    """Standard error of (model Brier - naive 0.25 Brier), paired per forecast."""
    if len(probs) < 2:
        return None
    p, y = _check(probs, outcomes)
    diff = (p - y) ** 2 - NAIVE_BRIER
    return float(np.std(diff, ddof=1) / math.sqrt(len(diff)))


def empirical_sigma_p(
    probs: Sequence[float], outcomes: Sequence[int], min_samples: int
) -> float | None:
    """Model error band from out-of-sample residuals.

    Defined as the root-mean-square of (outcome - forecast) on the holdout,
    i.e. sqrt(Brier). This is the typical size of the forecast error in
    probability points when the outcome is 0/1. None if the holdout is smaller
    than min_samples.
    """
    if len(probs) < max(min_samples, 1):
        return None
    return math.sqrt(brier_score(probs, outcomes))


@dataclass
class CalibrationReport:
    n_total: int
    n_train: int
    n_holdout: int
    recalibrate: str
    raw_all: ScoreSet
    raw_holdout: ScoreSet
    recalibrated_holdout: ScoreSet | None
    market_holdout: ScoreSet | None
    reliability: list[ReliabilityBin]
    sigma_p_empirical: float | None
    brier_diff_stderr: float | None
    verdict: str
    notes: list[str] = field(default_factory=list)
    recalibrator_params: dict[str, object] = field(default_factory=dict)


def honesty_verdict(
    eval_probs: Sequence[float],
    eval_outcomes: Sequence[int],
    min_samples: int,
    label: str,
) -> str:
    n = len(eval_probs)
    if n == 0:
        return "No evaluated forecasts: nothing can be said about model quality yet."
    brier = brier_score(eval_probs, eval_outcomes)
    if n < min_samples:
        return (
            f"Sample too small to judge: {n} evaluated forecasts ({label}), below the "
            f"minimum of {min_samples}. The Brier score {brier:.4f} vs naive 0.25 is not "
            "evidence either way. Keep recording."
        )
    se = brier_difference_stderr(eval_probs, eval_outcomes) or 0.0
    diff = brier - NAIVE_BRIER
    if se > 0 and diff + 1.96 * se < 0:
        return (
            f"On {n} forecasts ({label}), Brier {brier:.4f} is lower than the naive 0.25 "
            f"by more than about 2 standard errors ({se:.4f}). Promising, but one period "
            "of data; confirm on later data before relying on it."
        )
    if se > 0 and diff - 1.96 * se > 0:
        return (
            f"On {n} forecasts ({label}), Brier {brier:.4f} is WORSE than the naive 0.25 "
            f"by more than about 2 standard errors ({se:.4f}). The model is not useful as is."
        )
    return (
        f"On {n} forecasts ({label}), Brier {brier:.4f} is not clearly different from the "
        f"naive 0.25 (standard error of the difference {se:.4f}). No demonstrated edge."
    )


def evaluate(
    probs: Sequence[float],
    outcomes: Sequence[int],
    *,
    times: Sequence[float] | None = None,
    market_probs: Sequence[float | None] | None = None,
    recalibrate: str = "none",
    holdout_frac: float = 0.3,
    min_samples: int = 100,
) -> CalibrationReport:
    """Evaluate forecasts that are already in chronological order (or sorted by times).

    If recalibrate is 'platt' or 'isotonic', the recalibrator is fitted on the
    earlier training part and applied once to the later holdout part.
    """
    if recalibrate not in ("none", "platt", "isotonic"):
        raise ValueError("recalibrate must be none, platt or isotonic")
    idx = list(range(len(probs)))
    if times is not None:
        idx.sort(key=lambda i: times[i])
    p = [float(probs[i]) for i in idx]
    y = [int(outcomes[i]) for i in idx]
    m: list[float | None] | None = (
        [market_probs[i] for i in idx] if market_probs is not None else None
    )
    n = len(p)
    notes: list[str] = []

    use_split = recalibrate != "none" or n >= 2
    cut = chronological_split(n, holdout_frac) if use_split and n >= 2 else 0
    hold_p, hold_y = p[cut:], y[cut:]
    train_p, train_y = p[:cut], y[:cut]

    recal_hold: ScoreSet | None = None
    params: dict[str, object] = {}
    eval_p = hold_p
    if recalibrate != "none":
        try:
            if recalibrate == "platt":
                platt = fit_platt(train_p, train_y)
                params = {"intercept": platt.intercept, "slope": platt.slope}
                eval_p = platt.apply(hold_p)
            else:
                iso = fit_isotonic(train_p, train_y)
                params = {
                    "thresholds": list(iso.thresholds),
                    "values": list(iso.values),
                }
                eval_p = iso.apply(hold_p)
            recal_hold = score(eval_p, hold_y)
        except ValueError as exc:
            notes.append(f"recalibration skipped: {exc}")
            eval_p = hold_p

    market_hold: ScoreSet | None = None
    if m is not None:
        pairs = [(mp, yy) for mp, yy in zip(m[cut:], hold_y, strict=True) if mp is not None]
        if pairs:
            market_hold = score([a for a, _ in pairs], [b for _, b in pairs])

    label = "holdout" if cut else "all data"
    return CalibrationReport(
        n_total=n,
        n_train=cut,
        n_holdout=len(hold_p),
        recalibrate=recalibrate,
        raw_all=score(p, y),
        raw_holdout=score(hold_p, hold_y),
        recalibrated_holdout=recal_hold,
        market_holdout=market_hold,
        reliability=reliability_table(eval_p, hold_y) if hold_p else [],
        sigma_p_empirical=empirical_sigma_p(eval_p, hold_y, min_samples),
        brier_diff_stderr=brier_difference_stderr(eval_p, hold_y) if len(eval_p) >= 2 else None,
        verdict=honesty_verdict(eval_p, hold_y, min_samples, label),
        notes=notes,
        recalibrator_params=params,
    )
