"""Hard-coded risk limits (BUILD_SPEC.md section 8, AGENTS.md risk rules).

These ceilings live in code. Settings may only make them STRICTER (smaller
fractions, fewer losses), never looser: ``RiskLimits.tightened`` clamps any
requested value to the hard ceiling. Nothing here can be relaxed by a prompt,
environment variable or CLI flag.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

# Absolute ceilings.
HARD_MAX_STAKE_FRACTION = Decimal("0.05")  # one order <= 5% of bankroll
HARD_MAX_TOTAL_EXPOSURE_FRACTION = Decimal("0.20")  # all open exposure <= 20%
HARD_MAX_CORRELATED_FRACTION = Decimal("0.05")  # same + adjacent windows <= 5%
HARD_DAILY_LOSS_FRACTION = Decimal("0.05")  # stop for the day after -5%
HARD_DRAWDOWN_FRACTION = Decimal("0.10")  # stop after -10% from equity peak
HARD_MAX_CONSECUTIVE_LOSSES = 3
HARD_MAX_KELLY_FRACTION = Decimal("0.5")


@dataclass(frozen=True)
class RiskLimits:
    max_stake_fraction: Decimal = HARD_MAX_STAKE_FRACTION
    max_total_exposure_fraction: Decimal = HARD_MAX_TOTAL_EXPOSURE_FRACTION
    max_correlated_fraction: Decimal = HARD_MAX_CORRELATED_FRACTION
    daily_loss_fraction: Decimal = HARD_DAILY_LOSS_FRACTION
    drawdown_fraction: Decimal = HARD_DRAWDOWN_FRACTION
    max_consecutive_losses: int = HARD_MAX_CONSECUTIVE_LOSSES
    cooldown_minutes: int = 60
    drawdown_window_days: int = 7
    max_api_errors_in_window: int = 5
    api_error_window_minutes: int = 10
    max_model_error_rate: float = 0.35  # Brier above this on recent settled forecasts trips
    min_model_error_samples: int = 20

    def __post_init__(self) -> None:
        checks = (
            (self.max_stake_fraction, HARD_MAX_STAKE_FRACTION, "max_stake_fraction"),
            (
                self.max_total_exposure_fraction,
                HARD_MAX_TOTAL_EXPOSURE_FRACTION,
                "max_total_exposure_fraction",
            ),
            (
                self.max_correlated_fraction,
                HARD_MAX_CORRELATED_FRACTION,
                "max_correlated_fraction",
            ),
            (self.daily_loss_fraction, HARD_DAILY_LOSS_FRACTION, "daily_loss_fraction"),
            (self.drawdown_fraction, HARD_DRAWDOWN_FRACTION, "drawdown_fraction"),
        )
        for value, ceiling, name in checks:
            if value <= 0 or value > ceiling:
                raise ValueError(f"{name}={value} is outside (0, {ceiling}]")
        if not 1 <= self.max_consecutive_losses <= HARD_MAX_CONSECUTIVE_LOSSES:
            raise ValueError("max_consecutive_losses must be between 1 and 3")

    def tightened(self, **changes: object) -> RiskLimits:
        """Return limits with stricter values; anything looser is clamped to the ceiling."""
        current = {
            "max_stake_fraction": (self.max_stake_fraction, HARD_MAX_STAKE_FRACTION),
            "max_total_exposure_fraction": (
                self.max_total_exposure_fraction,
                HARD_MAX_TOTAL_EXPOSURE_FRACTION,
            ),
            "max_correlated_fraction": (
                self.max_correlated_fraction,
                HARD_MAX_CORRELATED_FRACTION,
            ),
            "daily_loss_fraction": (self.daily_loss_fraction, HARD_DAILY_LOSS_FRACTION),
            "drawdown_fraction": (self.drawdown_fraction, HARD_DRAWDOWN_FRACTION),
        }
        updates: dict[str, object] = {}
        for key, value in changes.items():
            if key in current:
                updates[key] = min(Decimal(str(value)), current[key][1])
            elif key == "max_consecutive_losses":
                updates[key] = min(int(str(value)), HARD_MAX_CONSECUTIVE_LOSSES)
            else:
                updates[key] = value
        return replace(self, **updates)  # type: ignore[arg-type]
