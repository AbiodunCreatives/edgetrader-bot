"""Decision engine (BUILD_SPEC.md section 6).

Plain language: for the active BTC 15-minute window, compare the model's chance
of Up (or Down) with what a share really costs, including Bayse's taker fee.
Enter only when the edge is clearly bigger than the model's own uncertainty and
expected slippage, and only when the market is tradable (tight spread, enough
depth, sensible time left, fresh and agreeing BTC feeds). Otherwise PASS.
Every decision, including every PASS, is returned with reason codes so it can
be journaled.

Steps (BUILD_SPEC section 6):
1. Convert Up/Down quotes to break-even probabilities (price plus fee per share).
2. Normalize the quotes to remove the margin; record the overround.
3. Take p_hat, sigma_p and features from the baseline model; flag big
   model-vs-market disagreement as a warning to recheck the model.
4. Fee-aware EV for a taker buy of Up and of Down at the real ask
   (``bayse_taker_fee`` with the market's own fee rate), and maker-quote EV at a
   resting limit price with a fill-probability haircut.
5. Edge gate: trade only if p_side - (ask + fee_per_share) > k * sigma_p + slippage.
6. Execution-cost gates: spread, depth, minimum order, time to expiry, stale or
   disagreeing BTC feeds.
7. Sizing: min(fractional Kelly * bankroll, per-market cap, remaining budget).
   No martingale, no averaging down, no recovery sizing.
8. Correlation: exposure on the same window and on the previous window counts
   toward the same cap.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from edgetrader.math.fees import bayse_taker_fee, ev_maker
from edgetrader.math.kelly import fractional_kelly, kelly
from edgetrader.math.normalize import (
    normalize_power,
    normalize_proportional,
    normalize_shin,
    overround,
)
from edgetrader.model.baseline import ModelEstimate, compare_with_market

Action = Literal["ENTER", "PASS"]
Side = Literal["Up", "Down"]


@dataclass(frozen=True)
class Quote:
    """Top of book for one outcome."""

    best_bid: Decimal | None
    best_ask: Decimal | None
    ask_depth_shares: Decimal  # shares available at the best ask
    received_ts: datetime | None = None

    @property
    def spread(self) -> Decimal | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid


@dataclass(frozen=True)
class FeedStatus:
    fresh: bool
    disagreement: bool
    detail: str = ""


@dataclass(frozen=True)
class Exposure:
    """Existing paper exposure, used for caps and the no-averaging-down rule."""

    market_id: str
    window_start: datetime
    cost: Decimal


@dataclass(frozen=True)
class EngineConfig:
    k_sigma: Decimal = Decimal("1.0")
    slippage_buffer: Decimal = Decimal("0.005")  # probability points
    kelly_fraction: Decimal = Decimal("0.25")
    max_spread: Decimal = Decimal("0.04")
    min_seconds_to_expiry: float = 60.0
    max_seconds_to_expiry: float = 840.0
    per_market_cap_fraction: Decimal = Decimal("0.05")
    correlated_cap_fraction: Decimal = Decimal("0.05")
    risk_budget_fraction: Decimal = Decimal("0.20")
    min_order_usd: Decimal = Decimal("1")
    maker_fill_prob: Decimal = Decimal("0.5")
    disagreement_threshold: float = 0.15
    normalize_method: str = "proportional"
    live_mode: bool = False

    def __post_init__(self) -> None:
        if self.k_sigma < 1 and self.live_mode:
            raise ValueError("k_sigma must be at least 1.0 in live mode")
        if self.k_sigma <= 0:
            raise ValueError("k_sigma must be positive")
        if not (Decimal(0) < self.kelly_fraction <= Decimal("0.5")):
            raise ValueError("kelly_fraction must be in (0, 0.5]")


@dataclass(frozen=True)
class Decision:
    action: Action
    market_id: str
    decided_ts: datetime
    side: Side | None
    size: Decimal  # USD stake
    shares: Decimal
    price: Decimal | None  # limit price
    p_hat: float | None  # model P(Up)
    sigma_p: float | None
    ask: Decimal | None
    fee: Decimal | None  # fee per share for the chosen side
    ev: Decimal | None
    kelly: Decimal | None  # full Kelly fraction for the chosen side
    reason_codes: tuple[str, ...]
    features: dict[str, Any] = field(default_factory=dict)
    execution: Literal["taker", "maker"] | None = None


def fee_per_share(price: Decimal, fee_rate: Decimal) -> Decimal:
    """Bayse taker fee for one share at ``price`` (market's own fee rate)."""
    return bayse_taker_fee(Decimal(1), price, fee_rate)


def _normalize(qs: list[Decimal], method: str) -> list[Decimal]:
    if method == "proportional":
        return normalize_proportional(qs)
    if method == "power":
        return normalize_power(qs).probabilities
    if method == "shin":
        return normalize_shin(qs).probabilities
    raise ValueError(f"unknown normalization method {method!r}")


def _dec(value: float | Decimal | None) -> str | None:
    return None if value is None else str(value)


def decide(
    *,
    market_id: str,
    window_start: datetime,
    now: datetime,
    seconds_to_expiry: float,
    up: Quote,
    down: Quote,
    estimate: ModelEstimate,
    fee_rate: Decimal | None,
    feed: FeedStatus,
    bankroll: Decimal,
    exposures: list[Exposure],
    min_order: Decimal | None = None,
    config: EngineConfig | None = None,
    risk_block_reasons: tuple[str, ...] = (),
    risk_max_stake: Decimal | None = None,
) -> Decision:
    """Run every gate and return an ENTER or PASS decision.

    ``risk_block_reasons`` comes from the risk manager / kill switch. Any reason
    there turns the decision into a PASS (journaled with those codes).
    ``risk_max_stake`` can only shrink the stake, never enlarge it.
    """
    cfg = config or EngineConfig()
    reasons: list[str] = []
    features: dict[str, Any] = {
        "window_start": window_start.isoformat(),
        "seconds_to_expiry": seconds_to_expiry,
        "fee_rate": _dec(fee_rate),
        "bankroll": str(bankroll),
        "up_bid": _dec(up.best_bid),
        "up_ask": _dec(up.best_ask),
        "down_bid": _dec(down.best_bid),
        "down_ask": _dec(down.best_ask),
        "model": {
            k: (str(v) if isinstance(v, Decimal) else v) for k, v in estimate.features.items()
        },
        "k_sigma": str(cfg.k_sigma),
        "slippage_buffer": str(cfg.slippage_buffer),
    }

    def passed(codes: list[str]) -> Decision:
        codes = codes + [c for c in risk_block_reasons if c not in codes]
        return Decision(
            "PASS",
            market_id,
            now,
            None,
            Decimal(0),
            Decimal(0),
            None,
            estimate.p_hat,
            estimate.sigma_p,
            None,
            None,
            None,
            None,
            tuple(codes),
            features,
            None,
        )

    # Data and model availability -------------------------------------------
    if fee_rate is None:
        reasons.append("FEE_RATE_UNKNOWN")
    if estimate.p_hat is None:
        reasons.append("MODEL_UNAVAILABLE")
    if up.best_ask is None or down.best_ask is None:
        reasons.append("NO_ASK")
    if not feed.fresh:
        reasons.append("STALE_DATA")
    if feed.disagreement:
        reasons.append("FEED_DISAGREEMENT")
    features["feed"] = {
        "fresh": feed.fresh,
        "disagreement": feed.disagreement,
        "detail": feed.detail,
    }

    # Step 6 (time window) ---------------------------------------------------
    if seconds_to_expiry < cfg.min_seconds_to_expiry:
        reasons.append("TOO_CLOSE_TO_EXPIRY")
    if seconds_to_expiry > cfg.max_seconds_to_expiry:
        reasons.append("TOO_FAR_FROM_EXPIRY")

    if reasons:
        return passed(reasons)

    assert estimate.p_hat is not None and fee_rate is not None
    assert up.best_ask is not None and down.best_ask is not None
    p_up = Decimal(str(estimate.p_hat))
    sigma_p = Decimal(str(estimate.sigma_p))

    # Steps 1-2: break-even probabilities, overround, normalization ----------
    fee_up = fee_per_share(up.best_ask, fee_rate)
    fee_down = fee_per_share(down.best_ask, fee_rate)
    features["breakeven_up"] = str(up.best_ask + fee_up)
    features["breakeven_down"] = str(down.best_ask + fee_down)
    try:
        quotes = [up.best_ask, down.best_ask]
        features["overround_asks"] = str(overround(quotes))
        normalized = _normalize(quotes, cfg.normalize_method)
        features["market_p_up_normalized"] = str(normalized[0])
        cmp = compare_with_market(
            float(p_up),
            float(up.best_ask),
            float(down.best_ask),
            cfg.disagreement_threshold,
            cfg.normalize_method,  # type: ignore[arg-type]
        )
        features["model_market_gap"] = cmp.difference
        if cmp.disagreement:
            features["warning"] = cmp.warning
    except ValueError as exc:
        features["normalize_error"] = str(exc)

    # Steps 3-5: evaluate both sides ----------------------------------------
    hurdle = cfg.k_sigma * sigma_p + cfg.slippage_buffer
    features["edge_hurdle"] = str(hurdle)
    candidates: dict[str, dict[str, Any]] = {}
    for side, quote, p_side, fee in (
        ("Up", up, p_up, fee_up),
        ("Down", down, Decimal(1) - p_up, fee_down),
    ):
        assert quote.best_ask is not None
        cost = quote.best_ask + fee
        edge = p_side - cost
        ev = p_side / cost - Decimal(1) if cost > 0 else Decimal(-1)
        maker_price = quote.best_bid
        maker_ev: Decimal | None = None
        if maker_price is not None and 0 < maker_price < 1:
            maker_ev = ev_maker(p_side, maker_price, cfg.maker_fill_prob)
        candidates[side] = {
            "quote": quote,
            "p_side": p_side,
            "fee": fee,
            "cost": cost,
            "edge": edge,
            "ev": ev,
            "maker_price": maker_price,
            "maker_ev": maker_ev,
        }
        features[f"{side.lower()}_edge"] = str(edge)
        features[f"{side.lower()}_ev_taker"] = str(ev)
        features[f"{side.lower()}_ev_maker"] = _dec(maker_ev)

    best_side: Side = "Up" if candidates["Up"]["edge"] >= candidates["Down"]["edge"] else "Down"
    best = candidates[best_side]
    features["candidate_side"] = best_side

    def passed_side(codes: list[str]) -> Decision:
        return Decision(
            "PASS",
            market_id,
            now,
            best_side,
            Decimal(0),
            Decimal(0),
            None,
            estimate.p_hat,
            estimate.sigma_p,
            best["quote"].best_ask,
            best["fee"],
            best["ev"],
            None,
            tuple(codes),
            features,
            None,
        )

    # Step 5: edge gate --------------------------------------------------------
    if best["ev"] <= 0:
        reasons.append("NEGATIVE_EV")
    if best["edge"] <= hurdle:
        reasons.append("EDGE_BELOW_HURDLE")
    # A big model-vs-market gap is recorded as a warning to recheck the model.
    # It never increases size; sizing stays capped by fractional Kelly and caps.
    if features.get("warning"):
        features["model_market_disagreement"] = True

    # Step 6: execution-cost gates --------------------------------------------
    quote = best["quote"]
    spread = quote.spread
    if spread is None or spread > cfg.max_spread:
        reasons.append("SPREAD_TOO_WIDE")

    # Step 8: correlation and existing exposure -------------------------------
    same_market = [e for e in exposures if e.market_id == market_id]
    if same_market:
        reasons.append("ALREADY_EXPOSED_NO_AVERAGING")
    window_seconds = 15 * 60
    correlated = [
        e
        for e in exposures
        if abs((e.window_start - window_start).total_seconds()) <= window_seconds
    ]
    correlated_cost = sum((e.cost for e in correlated), Decimal(0))
    total_cost = sum((e.cost for e in exposures), Decimal(0))
    features["correlated_exposure"] = str(correlated_cost)
    features["total_exposure"] = str(total_cost)

    # Step 7: sizing ------------------------------------------------------------
    price = quote.best_ask
    cost_per_share = best["cost"]
    odds = Decimal(1) / cost_per_share
    full_kelly = kelly(best["p_side"], odds) if odds > 1 else Decimal(-1)
    frac = fractional_kelly(best["p_side"], odds, cfg.kelly_fraction) if odds > 1 else Decimal(0)
    stake = frac * bankroll
    per_market_cap = cfg.per_market_cap_fraction * bankroll
    correlated_room = cfg.correlated_cap_fraction * bankroll - correlated_cost
    budget_room = cfg.risk_budget_fraction * bankroll - total_cost
    stake = min(stake, per_market_cap, correlated_room, budget_room)
    features["kelly_fractional_stake"] = str(frac * bankroll)
    if stake <= 0:
        reasons.append(
            "NO_RISK_BUDGET" if correlated_room <= 0 or budget_room <= 0 else "ZERO_STAKE"
        )
        stake = Decimal(0)

    floor = max(cfg.min_order_usd, min_order if min_order is not None else Decimal(0))
    if 0 < stake < floor:
        reasons.append("BELOW_MIN_ORDER")
    shares = stake / price if price > 0 else Decimal(0)
    if stake > 0 and quote.ask_depth_shares < shares:
        reasons.append("INSUFFICIENT_DEPTH")

    if risk_max_stake is not None and stake > risk_max_stake:
        stake = max(risk_max_stake, Decimal(0))
        shares = stake / price if price > 0 else Decimal(0)
        features["risk_stake_capped_to"] = str(stake)
        if stake < floor:
            reasons.append("BELOW_MIN_ORDER")
    if risk_block_reasons:
        reasons.extend(c for c in risk_block_reasons if c not in reasons)

    if reasons:
        return passed_side(reasons)

    return Decision(
        "ENTER",
        market_id,
        now,
        best_side,
        stake,
        shares,
        price,
        estimate.p_hat,
        estimate.sigma_p,
        price,
        best["fee"],
        best["ev"],
        full_kelly,
        ("EDGE_OK",),
        features,
        "taker",
    )
