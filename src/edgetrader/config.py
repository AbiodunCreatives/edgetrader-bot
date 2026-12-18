"""Application settings loaded from environment variables / ``.env``.

Paper mode is the default. Live trading additionally requires the
``--i-understand-real-money`` CLI flag (AGENTS.md section 2.1); that gate is
implemented with the live broker in M8 and is not available yet.

Secrets (API keys, private keys) are read from the environment only and are
never written to logs or committed.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TradingMode(StrEnum):
    PAPER = "paper"
    LIVE = "live"


class Venue(StrEnum):
    BAYSE = "bayse"


class Settings(BaseSettings):
    """Runtime settings. Defaults are safe: paper mode, Bayse Market, BTC only."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    trading_mode: TradingMode = TradingMode.PAPER
    venue: Venue = Venue.BAYSE
    asset: str = "BTC"
    market_window_minutes: int = 15

    # Bayse public REST API base URL, verified in M2 from official docs:
    # https://docs.bayse.markets/api-reference/introduction
    bayse_api_url: str = "https://relay.bayse.markets"
    bayse_api_key: SecretStr | None = None

    journal_db_path: Path = Path("data/edgetrader.db")
    kill_switch_path: Path = Path("edgetrader.kill")

    # Decision / sizing parameters (BUILD_SPEC.md sections 6 and 8).
    kelly_fraction: Decimal = Field(default=Decimal("0.25"), gt=0, le=Decimal("0.5"))
    edge_gate_k: Decimal = Field(default=Decimal("1"), ge=1)

    log_level: str = "INFO"

    @field_validator("asset")
    @classmethod
    def _btc_only(cls, value: str) -> str:
        asset = value.strip().upper()
        if asset != "BTC":
            raise ValueError("only BTC is in scope (BUILD_SPEC.md section 2)")
        return asset

    @field_validator("market_window_minutes")
    @classmethod
    def _fifteen_minutes(cls, value: int) -> int:
        if value != 15:
            raise ValueError("only 15-minute windows are in scope (BUILD_SPEC.md section 2)")
        return value

    @property
    def is_paper(self) -> bool:
        return self.trading_mode is TradingMode.PAPER


def load_settings() -> Settings:
    """Load settings from the environment."""
    return Settings()
