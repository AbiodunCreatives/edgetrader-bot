"""Read-only Bayse Market adapter over the public REST API.

Verified 2026-12-18 against Bayse's official docs and live public responses
(see docs/BAYSE_RULES.md):

* Base URL: https://relay.bayse.markets
  https://docs.bayse.markets/api-reference/introduction
* Series "crypto-btc-15min" (Bitcoin 15-Minute Markets):
  GET /v1/pm/events/series  and  GET /v1/pm/events/series/{slug}/lean-events
  https://docs.bayse.markets/api-reference/pm/list-series
  https://docs.bayse.markets/api-reference/pm/get-series-events
* Event by slug (public): GET /v1/pm/events/slug/{slug}
  https://docs.bayse.markets/api-reference/pm/get-event-by-slug
  Observed slug pattern: btc-up-or-down-15m-<window start epoch ms>.
* Order book (public, CLOB only): GET /v1/pm/books?outcomeId[]=...&depth=...
  https://docs.bayse.markets/api-reference/pm/order-book
* Health: GET /health -> {"status": "ok"}
  https://docs.bayse.markets/api-reference/system/health

The public MCP endpoint (https://relay.bayse.markets/mcp/public) exposes the
same market data; REST is used here because it returns richer fields
(eventThreshold, feePercentage, resolvedOutcome, resolvedAt).

Bayse's MCP docs say trading bots should use the REST API with API keys:
https://docs.bayse.markets/mcp-developers

This adapter never trades. Trading methods raise NotImplementedError; live
trading is milestone M8 behind hard gates.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from edgetrader.timeutil import from_epoch_ms, parse_iso, utc_now
from edgetrader.venue.base import (
    Availability,
    BookLevel,
    MarketInfo,
    OrderBook,
    OrderRequest,
    VenueAdapter,
    VenueError,
    VenueNotFoundError,
)

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://relay.bayse.markets"
BTC_15M_SERIES = "crypto-btc-15min"
BTC_15M_SLUG_PREFIX = "btc-up-or-down-15m-"
WINDOW = timedelta(minutes=15)
WINDOW_MS = 15 * 60 * 1000

_READ_ONLY = "Bayse adapter is read-only in M2; live trading is M8 behind hard gates"


def window_start_for(moment: datetime) -> datetime:
    """Start of the 15-minute window containing moment (UTC, aligned to :00/:15/:30/:45)."""
    epoch_ms = int(moment.timestamp() * 1000)
    return from_epoch_ms(epoch_ms - (epoch_ms % WINDOW_MS))


def slug_for_window(start: datetime) -> str:
    return f"{BTC_15M_SLUG_PREFIX}{int(start.timestamp() * 1000)}"


def window_start_from_slug(slug: str) -> datetime | None:
    if not slug.startswith(BTC_15M_SLUG_PREFIX):
        return None
    suffix = slug[len(BTC_15M_SLUG_PREFIX) :]
    if not suffix.isdigit():
        return None
    return from_epoch_ms(int(suffix))


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _datetime_or_none(value: Any) -> datetime | None:
    if not value:
        return None
    return parse_iso(str(value))


def parse_event(event: dict[str, Any], currency: str = "USD") -> MarketInfo:
    """Normalize a Bayse event payload (GET /v1/pm/events/slug/{slug}) for a BTC 15m market."""
    slug = str(event.get("slug", ""))
    window_start = window_start_from_slug(slug)
    if window_start is None:
        raise VenueError(f"not a BTC 15m slug: {slug!r}")
    markets = event.get("markets") or []
    if len(markets) != 1:
        raise VenueError(f"expected exactly 1 market in event {slug}, got {len(markets)}")
    market = markets[0]

    up_id: str | None = None
    down_id: str | None = None
    for index in ("1", "2"):
        label = str(market.get(f"outcome{index}Label", "")).strip().lower()
        outcome_id = market.get(f"outcome{index}Id")
        if label == "up":
            up_id = outcome_id
        elif label == "down":
            down_id = outcome_id
    if up_id is None or down_id is None:
        raise VenueError(f"could not find Up/Down outcomes in event {slug}")

    closing = _datetime_or_none(event.get("closingDate"))
    window_end = closing if closing is not None else window_start + WINDOW

    fee_pct = _decimal_or_none(market.get("feePercentage"))
    fee_rate = fee_pct / Decimal(100) if fee_pct is not None else None

    threshold = market.get("marketThreshold")
    if threshold is None:
        threshold = event.get("eventThreshold")

    return MarketInfo(
        venue="bayse",
        event_id=str(event["id"]),
        market_id=str(market["id"]),
        slug=slug,
        series_slug=event.get("seriesSlug"),
        engine=event.get("engine"),
        title=event.get("title"),
        window_start=window_start,
        window_end=window_end,
        resolution_due=_datetime_or_none(event.get("resolutionDate")),
        price_to_beat=_decimal_or_none(threshold),
        up_outcome_id=str(up_id),
        down_outcome_id=str(down_id),
        fee_rate=fee_rate,
        min_order=_decimal_or_none(market.get("minimumOrderAmount")),
        currency=currency,
        # Tick size is not published in the event payload or the docs we checked;
        # left unknown rather than guessed (see docs/BAYSE_RULES.md).
        tick_size=None,
        status=event.get("status"),
        market_status=market.get("status"),
        resolved_outcome=(market.get("resolvedOutcome") or None),
        resolved_at=_datetime_or_none(event.get("resolvedAt")),
        resolution_source=event.get("resolutionSource"),
        rules_text=market.get("rules"),
        raw=event,
    )


def parse_books(payload: Any, received_ts: datetime) -> list[OrderBook]:
    """Normalize GET /v1/pm/books response (a JSON array of books)."""
    if not isinstance(payload, list):
        raise VenueError("unexpected order book response: not a list")
    books: list[OrderBook] = []
    for item in payload:
        if not isinstance(item, dict) or "outcomeId" not in item:
            raise VenueError("unexpected order book entry")
        bids = tuple(
            BookLevel(Decimal(str(level["price"])), Decimal(str(level["quantity"])))
            for level in item.get("bids") or []
        )
        asks = tuple(
            BookLevel(Decimal(str(level["price"])), Decimal(str(level["quantity"])))
            for level in item.get("asks") or []
        )
        books.append(
            OrderBook(
                market_id=str(item.get("marketId", "")),
                outcome_id=str(item["outcomeId"]),
                bids=bids,
                asks=asks,
                venue_ts=_datetime_or_none(item.get("timestamp")),
                received_ts=received_ts,
                last_traded_price=_decimal_or_none(item.get("lastTradedPrice")),
                raw=item,
            )
        )
    return books


class BaysePublicClient(VenueAdapter):
    """Read-only client for Bayse's public market-data endpoints."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        currency: str = "USD",
        timeout_s: float = 10.0,
        transport: httpx.BaseTransport | None = None,
        retries: int = 3,
    ) -> None:
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.currency = currency
        self.retries = retries
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout_s,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "edgetrader/0.1"},
        )
        self._market_cache: dict[str, MarketInfo] = {}

    def close(self) -> None:
        self._client.close()

    # HTTP -----------------------------------------------------------------

    def _get(self, path: str, params: Any = None) -> Any:
        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                response = self._client.get(path, params=params)
            except httpx.HTTPError as exc:
                last_error = exc
            else:
                if response.status_code == 404:
                    raise VenueNotFoundError(f"404 for {path}")
                if response.status_code == 429 or response.status_code >= 500:
                    last_error = VenueError(f"HTTP {response.status_code} for {path}")
                elif response.status_code >= 400:
                    raise VenueError(f"HTTP {response.status_code} for {path}")
                else:
                    try:
                        return response.json()
                    except ValueError as exc:
                        raise VenueError(f"non-JSON response for {path}") from exc
            if attempt < self.retries:
                time.sleep(min(0.5 * 2 ** (attempt - 1), 4.0))
        raise VenueError(f"GET {path} failed after {self.retries} attempts: {last_error}")

    # Read API -------------------------------------------------------------

    def get_event_by_slug(self, slug: str) -> MarketInfo:
        payload = self._get(f"/v1/pm/events/slug/{slug}", params={"currency": self.currency})
        if not isinstance(payload, dict):
            raise VenueError("unexpected event response")
        info = parse_event(payload, self.currency)
        self._market_cache[info.market_id] = info
        return info

    def get_market_for_window(self, start: datetime) -> MarketInfo | None:
        try:
            return self.get_event_by_slug(slug_for_window(start))
        except VenueNotFoundError:
            return None

    def get_markets(self) -> list[MarketInfo]:
        """Active window's market and the next window's market (if already created)."""
        current_start = window_start_for(utc_now())
        found: list[MarketInfo] = []
        for start in (current_start, current_start + WINDOW):
            info = self.get_market_for_window(start)
            if info is not None:
                found.append(info)
        return found

    def get_recent_series_events(self) -> list[dict[str, Any]]:
        """Up to 20 recent events of the BTC 15m series (includes resolved ones)."""
        payload = self._get(f"/v1/pm/events/series/{BTC_15M_SERIES}/lean-events")
        if not isinstance(payload, list):
            raise VenueError("unexpected lean-events response")
        return [item for item in payload if isinstance(item, dict)]

    def get_book(self, outcome_ids: list[str], depth: int = 10) -> list[OrderBook]:
        if not outcome_ids:
            return []
        params: list[tuple[str, str]] = [("outcomeId[]", oid) for oid in outcome_ids[:10]]
        params.append(("depth", str(depth)))
        params.append(("currency", self.currency))
        payload = self._get("/v1/pm/books", params=params)
        return parse_books(payload, utc_now())

    def get_fee_rate(self, market_id: str) -> Decimal | None:
        cached = self._market_cache.get(market_id)
        return cached.fee_rate if cached is not None else None

    def check_availability(self) -> Availability:
        """Startup availability check.

        Bayse publishes GET /health (liveness only) and no geoblock/region
        endpoint was found in the docs. This confirms the API is reachable and
        serving BTC 15m data from this machine; it cannot prove regional
        eligibility. countryCodes/regions on events were null when checked.
        """
        checked = utc_now()
        try:
            health = self._get("/health")
            if not isinstance(health, dict) or health.get("status") != "ok":
                return Availability(False, f"health not ok: {health!r}", checked)
            events = self.get_recent_series_events()
        except (VenueError, httpx.HTTPError) as exc:
            return Availability(False, f"unreachable: {exc}", checked)
        return Availability(
            True,
            f"health ok; series {BTC_15M_SERIES} returned {len(events)} events; "
            "no geoblock endpoint published by Bayse",
            checked,
            geoblock_known=False,
        )

    # Trading (disabled) ---------------------------------------------------

    def place_order(self, order: OrderRequest) -> str:
        raise NotImplementedError(_READ_ONLY)

    def cancel(self, order_id: str) -> None:
        raise NotImplementedError(_READ_ONLY)

    def get_open_orders(self) -> list[dict[str, Any]]:
        raise NotImplementedError(_READ_ONLY)

    def get_positions(self) -> list[dict[str, Any]]:
        raise NotImplementedError(_READ_ONLY)
