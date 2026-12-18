"""Public BTC spot price feeds and cross-feed disagreement detection.

BUILD_SPEC.md section 4.4 asks for at least two independent sources, recording
receive timestamps and flagging disagreement above a configurable bps threshold.

Sources (public REST, checked reachable from the build box on 2026-12-18):
* Coinbase Exchange ticker: https://api.exchange.coinbase.com/products/BTC-USD/ticker
  returns price and a venue time.
* Kraken ticker: https://api.kraken.com/0/public/Ticker?pair=XBTUSD
  returns the last trade price; no venue timestamp in the response.
* Binance ticker (optional third): https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT
  returns price only; no venue timestamp. Quoted in USDT, not USD.

These are exchange spot prices, NOT the Chainlink 60-second TWAP that Bayse
uses to settle BTC 15m markets (see docs/BAYSE_RULES.md).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx

from edgetrader.timeutil import parse_iso, utc_now

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PriceTick:
    source: str
    price: Decimal
    venue_ts: datetime | None
    received_ts: datetime
    raw: dict[str, Any]


@dataclass(frozen=True)
class DisagreementCheck:
    prices: dict[str, Decimal]
    max_diff_bps: Decimal | None
    threshold_bps: Decimal
    disagreement: bool
    sources_ok: int


class FeedError(RuntimeError):
    pass


def _positive_decimal(value: Any, source: str) -> Decimal:
    try:
        price = Decimal(str(value))
    except Exception as exc:
        raise FeedError(f"{source}: invalid price {value!r}") from exc
    if not price.is_finite() or price <= 0:
        raise FeedError(f"{source}: non-positive price {value!r}")
    return price


class BtcFeed:
    """One public BTC price source."""

    def __init__(
        self,
        name: str,
        url: str,
        parser: Callable[[Any], tuple[Decimal, datetime | None]],
        timeout_s: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.name = name
        self.url = url
        self._parser = parser
        self._client = httpx.Client(
            timeout=timeout_s, transport=transport, headers={"Accept": "application/json"}
        )

    def fetch(self) -> PriceTick:
        try:
            response = self._client.get(self.url)
        except httpx.HTTPError as exc:
            raise FeedError(f"{self.name}: {exc}") from exc
        received = utc_now()
        if response.status_code != 200:
            raise FeedError(f"{self.name}: HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise FeedError(f"{self.name}: non-JSON response") from exc
        price, venue_ts = self._parser(payload)
        raw = payload if isinstance(payload, dict) else {"payload": payload}
        return PriceTick(self.name, price, venue_ts, received, raw)

    def close(self) -> None:
        self._client.close()


def parse_coinbase(payload: Any) -> tuple[Decimal, datetime | None]:
    if not isinstance(payload, dict) or "price" not in payload:
        raise FeedError("coinbase: unexpected payload")
    venue_ts = parse_iso(str(payload["time"])) if payload.get("time") else None
    return _positive_decimal(payload["price"], "coinbase"), venue_ts


def parse_kraken(payload: Any) -> tuple[Decimal, datetime | None]:
    if not isinstance(payload, dict):
        raise FeedError("kraken: unexpected payload")
    if payload.get("error"):
        raise FeedError(f"kraken: {payload['error']}")
    result = payload.get("result")
    if not isinstance(result, dict) or not result:
        raise FeedError("kraken: missing result")
    first = next(iter(result.values()))
    if not isinstance(first, dict) or not first.get("c"):
        raise FeedError("kraken: missing last trade price")
    return _positive_decimal(first["c"][0], "kraken"), None


def parse_binance(payload: Any) -> tuple[Decimal, datetime | None]:
    if not isinstance(payload, dict) or "price" not in payload:
        raise FeedError("binance: unexpected payload")
    return _positive_decimal(payload["price"], "binance"), None


def default_feeds(transport: httpx.BaseTransport | None = None) -> list[BtcFeed]:
    """Coinbase + Kraken (independent USD venues)."""
    return [
        BtcFeed(
            "coinbase",
            "https://api.exchange.coinbase.com/products/BTC-USD/ticker",
            parse_coinbase,
            transport=transport,
        ),
        BtcFeed(
            "kraken",
            "https://api.kraken.com/0/public/Ticker?pair=XBTUSD",
            parse_kraken,
            transport=transport,
        ),
    ]


def check_disagreement(
    ticks: Iterable[PriceTick], threshold_bps: Decimal, min_sources: int = 2
) -> DisagreementCheck:
    """Compare sources pairwise.

    max_diff_bps = (max - min) / midpoint * 10_000. disagreement is True when
    that exceeds threshold_bps. With fewer than min_sources prices the check
    cannot be made, and disagreement is reported True (treat as unhealthy).
    """
    prices = {tick.source: tick.price for tick in ticks}
    if len(prices) < min_sources:
        return DisagreementCheck(prices, None, threshold_bps, True, len(prices))
    high = max(prices.values())
    low = min(prices.values())
    midpoint = (high + low) / Decimal(2)
    diff_bps = (high - low) / midpoint * Decimal(10_000)
    return DisagreementCheck(prices, diff_bps, threshold_bps, diff_bps > threshold_bps, len(prices))
