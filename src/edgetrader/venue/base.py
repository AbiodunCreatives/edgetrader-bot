"""Venue adapter interface and shared data types (BUILD_SPEC.md section 7)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any


class VenueError(RuntimeError):
    """Unexpected or failed venue response."""


class VenueNotFoundError(VenueError):
    """The requested event/market does not exist (HTTP 404)."""


@dataclass(frozen=True)
class BookLevel:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True)
class OrderBook:
    market_id: str
    outcome_id: str
    bids: tuple[BookLevel, ...]  # highest price first
    asks: tuple[BookLevel, ...]  # lowest price first
    venue_ts: datetime | None
    received_ts: datetime
    last_traded_price: Decimal | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0].price if self.asks else None


@dataclass(frozen=True)
class MarketInfo:
    """Normalized metadata for one BTC Up/Down 15-minute market."""

    venue: str
    event_id: str
    market_id: str
    slug: str
    series_slug: str | None
    engine: str | None
    title: str | None
    window_start: datetime
    window_end: datetime
    resolution_due: datetime | None
    price_to_beat: Decimal | None
    up_outcome_id: str | None
    down_outcome_id: str | None
    fee_rate: Decimal | None
    min_order: Decimal | None
    currency: str
    tick_size: Decimal | None
    status: str | None
    market_status: str | None
    resolved_outcome: str | None
    resolved_at: datetime | None
    resolution_source: str | None
    rules_text: str | None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def outcome_ids(self) -> list[str]:
        return [o for o in (self.up_outcome_id, self.down_outcome_id) if o]

    def label_for(self, outcome_id: str) -> str | None:
        if outcome_id == self.up_outcome_id:
            return "Up"
        if outcome_id == self.down_outcome_id:
            return "Down"
        return None


@dataclass(frozen=True)
class Availability:
    """Result of the startup availability check."""

    reachable: bool
    detail: str
    checked_ts: datetime
    geoblock_known: bool = False
    """False when the venue publishes no geoblock/region endpoint to check."""


@dataclass(frozen=True)
class OrderRequest:
    market_id: str
    outcome_id: str
    side: str
    price: Decimal
    size: Decimal


class VenueAdapter(ABC):
    """Interface every venue (and the paper broker) implements."""

    @abstractmethod
    def get_markets(self) -> list[MarketInfo]:
        """Return the currently active and next BTC 15-minute markets."""

    @abstractmethod
    def get_book(self, outcome_ids: list[str]) -> list[OrderBook]:
        """Return order books for the given outcome IDs."""

    @abstractmethod
    def get_fee_rate(self, market_id: str) -> Decimal | None:
        """Return the market's taker fee rate as a fraction (e.g. 0.10)."""

    @abstractmethod
    def check_availability(self) -> Availability:
        """Check that the venue is reachable from here."""

    @abstractmethod
    def place_order(self, order: OrderRequest) -> str:
        """Place a limit order. Not available on read-only adapters."""

    @abstractmethod
    def cancel(self, order_id: str) -> None:
        """Cancel an open order. Not available on read-only adapters."""

    @abstractmethod
    def get_open_orders(self) -> list[dict[str, Any]]:
        """List open orders. Not available on read-only adapters."""

    @abstractmethod
    def get_positions(self) -> list[dict[str, Any]]:
        """List positions. Not available on read-only adapters."""
