"""Tests for the Bayse read-only adapter, using real payloads captured 2026-12-18."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from edgetrader.data.discovery import discover
from edgetrader.venue.base import OrderRequest, VenueError, VenueNotFoundError
from edgetrader.venue.bayse import (
    BaysePublicClient,
    parse_books,
    parse_event,
    slug_for_window,
    window_start_for,
    window_start_from_slug,
)

FIX = Path(__file__).parent / "fixtures"


def load(name: str) -> object:
    return json.loads((FIX / name).read_text())


CURRENT = "btc-up-or-down-15m-1797615000000"  # 17:30-17:45 UTC window
NEXT = "btc-up-or-down-15m-1797615900000"
RESOLVED_YES = "btc-up-or-down-15m-1797614100000"


def test_slug_window_roundtrip() -> None:
    start = window_start_from_slug(CURRENT)
    assert start == datetime(2026, 12, 18, 17, 30, tzinfo=UTC)
    assert start is not None
    assert slug_for_window(start) == CURRENT
    assert window_start_from_slug("other-slug") is None


def test_window_start_alignment() -> None:
    moment = datetime(2026, 12, 18, 17, 37, 7, tzinfo=UTC)
    assert window_start_for(moment) == datetime(2026, 12, 18, 17, 30, tzinfo=UTC)


def test_parse_current_event() -> None:
    info = parse_event(load(f"bayse_event_{CURRENT}.json"))  # type: ignore[arg-type]
    assert info.slug == CURRENT
    assert info.series_slug == "crypto-btc-15min"
    assert info.engine == "CLOB"
    assert info.window_start == datetime(2026, 12, 18, 17, 30, tzinfo=UTC)
    assert info.window_end == datetime(2026, 12, 18, 17, 44, 59, 999000, tzinfo=UTC)
    assert info.price_to_beat == Decimal("45293.03")
    assert info.fee_rate == Decimal("0.10")
    assert info.min_order == Decimal("1")
    assert info.up_outcome_id and info.down_outcome_id
    assert info.label_for(info.up_outcome_id) == "Up"
    assert info.label_for(info.down_outcome_id) == "Down"
    assert info.resolution_source == "https://data.chain.link/streams/btc-usd-twap-60s-streams"
    assert info.rules_text is not None and "higher than or equal" in info.rules_text
    assert info.tick_size is None  # not published; not guessed


def test_parse_next_event_has_no_price_to_beat_yet() -> None:
    info = parse_event(load(f"bayse_event_{NEXT}.json"))  # type: ignore[arg-type]
    assert info.window_start == datetime(2026, 12, 18, 17, 45, tzinfo=UTC)
    assert info.price_to_beat is None


def test_parse_resolved_event() -> None:
    info = parse_event(load(f"bayse_event_{RESOLVED_YES}.json"))  # type: ignore[arg-type]
    assert info.market_status == "resolved"
    assert info.resolved_outcome == "YES"
    assert info.resolved_at is not None


def test_parse_event_rejects_non_btc_slug() -> None:
    payload = dict(load(f"bayse_event_{CURRENT}.json"))  # type: ignore[call-overload]
    payload["slug"] = "eth-up-or-down-15m-1797615000000"
    with pytest.raises(VenueError):
        parse_event(payload)


def test_parse_books_real_payload() -> None:
    received = datetime(2026, 12, 18, 17, 37, 8, tzinfo=UTC)
    books = parse_books(load("bayse_books_btc15m.json"), received)
    assert len(books) == 2
    up = books[0]
    assert up.best_ask == Decimal("0.99")
    assert up.best_bid == Decimal("0.96")
    assert up.venue_ts == datetime(2026, 12, 18, 17, 37, 7, tzinfo=UTC)
    assert up.received_ts == received
    assert len(up.bids) == 5


def test_parse_books_rejects_non_list() -> None:
    with pytest.raises(VenueError):
        parse_books({"books": []}, datetime.now(UTC))


def make_client(handler: httpx.MockTransport) -> BaysePublicClient:
    return BaysePublicClient(transport=handler, retries=1)


def test_client_get_event_and_fee_rate() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/pm/events/slug/{CURRENT}"
        return httpx.Response(200, json=load(f"bayse_event_{CURRENT}.json"))

    client = make_client(httpx.MockTransport(handler))
    info = client.get_event_by_slug(CURRENT)
    assert client.get_fee_rate(info.market_id) == Decimal("0.10")
    assert client.get_fee_rate("unknown") is None


def test_client_404_becomes_none() -> None:
    client = make_client(httpx.MockTransport(lambda r: httpx.Response(404, json={})))
    assert client.get_market_for_window(datetime(2026, 12, 18, 17, 30, tzinfo=UTC)) is None
    with pytest.raises(VenueNotFoundError):
        client.get_event_by_slug("missing")


def test_client_server_error_raises() -> None:
    client = make_client(httpx.MockTransport(lambda r: httpx.Response(503)))
    with pytest.raises(VenueError):
        client.get_event_by_slug(CURRENT)


def test_client_books_query_uses_outcome_array_params() -> None:
    seen: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["ids"] = request.url.params.get_list("outcomeId[]")
        return httpx.Response(200, json=load("bayse_books_btc15m.json"))

    client = make_client(httpx.MockTransport(handler))
    books = client.get_book(["a", "b"])
    assert seen["ids"] == ["a", "b"]
    assert len(books) == 2
    assert client.get_book([]) == []


def test_availability_ok_and_unreachable() -> None:
    def ok(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json=load("bayse_health.json"))
        return httpx.Response(200, json=load("bayse_lean_events_btc15m.json"))

    result = make_client(httpx.MockTransport(ok)).check_availability()
    assert result.reachable
    assert result.geoblock_known is False

    down = make_client(httpx.MockTransport(lambda r: httpx.Response(500)))
    assert not down.check_availability().reachable


def test_trading_methods_disabled() -> None:
    client = make_client(httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    order = OrderRequest("m", "o", "BUY", Decimal("0.5"), Decimal("1"))
    with pytest.raises(NotImplementedError):
        client.place_order(order)
    with pytest.raises(NotImplementedError):
        client.cancel("x")
    with pytest.raises(NotImplementedError):
        client.get_open_orders()
    with pytest.raises(NotImplementedError):
        client.get_positions()


def test_discovery_active_and_next(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 18, 17, 37, tzinfo=UTC)
    monkeypatch.setattr("edgetrader.data.discovery.utc_now", lambda: fixed)

    def handler(request: httpx.Request) -> httpx.Response:
        slug = request.url.path.rsplit("/", 1)[-1]
        path = FIX / f"bayse_event_{slug}.json"
        if not path.exists():
            return httpx.Response(404, json={})
        return httpx.Response(200, json=json.loads(path.read_text()))

    result = discover(make_client(httpx.MockTransport(handler)), now=fixed)
    assert result.active is not None and result.active.slug == CURRENT
    assert result.upcoming is not None and result.upcoming.slug == NEXT
    assert len(result.markets) == 2
