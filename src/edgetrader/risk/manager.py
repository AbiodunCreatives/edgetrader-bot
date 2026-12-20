"""Risk manager (BUILD_SPEC.md section 8).

Checks every proposed entry against hard limits and circuit breakers and
returns reason codes when an entry must be blocked. It can only block or
shrink a stake; it never increases one. Sizing never grows after losses:
stakes are computed from the configured bankroll and caps only, never from
recent results (no martingale, no averaging down, no recovery sizing).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from edgetrader.risk.kill_switch import KillSwitch
from edgetrader.risk.limits import RiskLimits


@dataclass(frozen=True)
class SettledResult:
    settled_at: datetime
    pnl: Decimal  # payout - cost
    forecast_p_up: float | None = None
    outcome_up: int | None = None


@dataclass(frozen=True)
class RiskVerdict:
    allowed: bool
    reason_codes: tuple[str, ...]
    max_stake: Decimal  # largest stake still allowed by caps
    trip_kill_switch: str | None = None  # reason if a breaker demands a trip


@dataclass
class RiskManager:
    limits: RiskLimits = field(default_factory=RiskLimits)
    kill_switch: KillSwitch | None = None
    api_errors: deque[datetime] = field(default_factory=deque)

    def record_api_error(self, now: datetime) -> None:
        self.api_errors.append(now)

    def _recent_api_errors(self, now: datetime) -> int:
        cutoff = now - timedelta(minutes=self.limits.api_error_window_minutes)
        while self.api_errors and self.api_errors[0] < cutoff:
            self.api_errors.popleft()
        return len(self.api_errors)

    def evaluate(
        self,
        *,
        now: datetime,
        bankroll: Decimal,
        proposed_stake: Decimal,
        market_exposure: Decimal,
        correlated_exposure: Decimal,
        total_exposure: Decimal,
        settled: list[SettledResult],
        feed_ok: bool,
    ) -> RiskVerdict:
        """Decide whether a new entry is allowed and how large it may be."""
        reasons: list[str] = []
        trip: str | None = None

        if self.kill_switch is not None and self.kill_switch.is_tripped():
            reasons.append("KILL_SWITCH_TRIPPED")

        if not feed_ok:
            reasons.append("RISK_FEED_HALT")

        if self._recent_api_errors(now) >= self.limits.max_api_errors_in_window:
            reasons.append("API_ERROR_BURST")

        ordered = sorted(settled, key=lambda s: s.settled_at)

        # Daily loss limit (UTC day).
        day_pnl = sum((s.pnl for s in ordered if s.settled_at.date() == now.date()), Decimal(0))
        if day_pnl <= -self.limits.daily_loss_fraction * bankroll:
            reasons.append("DAILY_LOSS_LIMIT")
            trip = trip or "daily loss limit reached"

        # Rolling drawdown from the equity peak over the window.
        window_start = now - timedelta(days=self.limits.drawdown_window_days)
        equity = bankroll
        peak = bankroll
        for s in ordered:
            if s.settled_at < window_start:
                continue
            equity += s.pnl
            peak = max(peak, equity)
        if peak - equity >= self.limits.drawdown_fraction * bankroll:
            reasons.append("DRAWDOWN_LIMIT")
            trip = trip or "drawdown limit reached"

        # Consecutive-loss cooldown.
        streak = 0
        last_loss_at: datetime | None = None
        for s in reversed(ordered):
            if s.pnl < 0:
                streak += 1
                if last_loss_at is None:
                    last_loss_at = s.settled_at
            else:
                break
        if (
            streak >= self.limits.max_consecutive_losses
            and last_loss_at is not None
            and now - last_loss_at < timedelta(minutes=self.limits.cooldown_minutes)
        ):
            reasons.append("CONSECUTIVE_LOSS_COOLDOWN")

        # Model error-rate breaker: recent Brier score of settled forecasts.
        scored = [s for s in ordered if s.forecast_p_up is not None and s.outcome_up is not None][
            -50:
        ]
        if len(scored) >= self.limits.min_model_error_samples:
            brier = sum(
                (float(s.forecast_p_up or 0) - float(s.outcome_up or 0)) ** 2 for s in scored
            ) / len(scored)
            if brier > self.limits.max_model_error_rate:
                reasons.append("MODEL_ERROR_RATE")

        # Exposure caps. Stake can only be reduced.
        stake_room = self.limits.max_stake_fraction * bankroll - market_exposure
        corr_room = self.limits.max_correlated_fraction * bankroll - correlated_exposure
        total_room = self.limits.max_total_exposure_fraction * bankroll - total_exposure
        max_stake = max(Decimal(0), min(stake_room, corr_room, total_room))
        if proposed_stake > self.limits.max_stake_fraction * bankroll:
            reasons.append("RISK_STAKE_CAP")
        if market_exposure > 0:
            reasons.append("RISK_MARKET_ALREADY_OPEN")
        if (
            correlated_exposure + proposed_stake > (self.limits.max_correlated_fraction * bankroll)
            and proposed_stake > 0
        ):
            reasons.append("RISK_CORRELATED_CAP")
        if (
            total_exposure + proposed_stake > (self.limits.max_total_exposure_fraction * bankroll)
            and proposed_stake > 0
        ):
            reasons.append("RISK_TOTAL_EXPOSURE_CAP")

        return RiskVerdict(not reasons, tuple(reasons), max_stake, trip)


def stake_after_losses(base_stake: Decimal, losses_in_a_row: int) -> Decimal:
    """Sizing is independent of the losing streak: always the base stake.

    Exists so the no-martingale rule is explicit and testable.
    """
    if base_stake < 0 or losses_in_a_row < 0:
        raise ValueError("inputs must be non-negative")
    return base_stake
