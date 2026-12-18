"""Tests for BTC feeds, disagreement detection, and the SQLite journal."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from edgetrader.data.btc_feeds import (
    BtcFeed,
    FeedError,
    PriceTick,
    check_disagreement,
    parse_binance,
    parse_coinbase,
    parse_kraken,
)
from edgetrader.store import db

# Real responses captured from the public endpoints on 2026-12-18.
COINBASE = {
    "ask": "45589.52",
    "bid": "45589.51",
    "price": "45589.51",
    "time": "2026-12-18T17:36:19.968620569Z",
}
KRAKEN = {"result": {"XXBTZUSD": {"c": ["45591.00000", "0.00013802"]}}, "error": []}
BINANCE = {"symbol": "BTCUSDT", "price": "45643.19000000"}


def tick(source: str, price: str) -> PriceTick:
    now = datetime.now(UTC)
    return PriceTick(source, Decimal(price), None, now, {})


def test_parse_coinbase_has_venue_time() -> None:
    price, ts = parse_coinbase(COINBASE)
    assert price == Decimal("45589.51")
    assert ts is not None and ts.tzinfo is not None


def test_parse_kraken_and_binance() -> None:
    assert parse_kraken(KRAKEN) == (Decimal("45591.00000"), None)
    assert parse_binance(BINANCE) == (Decimal("45643.19000000"), None)


def test_parse_rejects_bad_payloads() -> None:
    with pytest.raises(FeedError):
        parse_coinbase({"nope": 1})
    with pytest.raises(FeedError):
        parse_kraken({"error": ["EQuery:Unknown asset pair"], "result": {}})
    with pytest.raises(FeedError):
        parse_binance({"price": "0"})


def test_feed_fetch_with_mock_transport() -> None:
    feed = BtcFeed(
        "coinbase",
        "https://example.test/ticker",
        parse_coinbase,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=COINBASE)),
    )
    result = feed.fetch()
    assert result.source == "coinbase"
    assert result.price == Decimal("45589.51")
    assert result.received_ts.tzinfo is not None

    bad = BtcFeed(
        "coinbase",
        "https://example.test/ticker",
        parse_coinbase,
        transport=httpx.MockTransport(lambda r: httpx.Response(429)),
    )
    with pytest.raises(FeedError):
        bad.fetch()


def test_disagreement_within_threshold() -> None:
    check = check_disagreement([tick("a", "45589.51"), tick("b", "45591.00")], Decimal("20"))
    assert not check.disagreement
    assert check.max_diff_bps is not None and check.max_diff_bps < 1


def test_disagreement_above_threshold() -> None:
    check = check_disagreement([tick("a", "45000"), tick("b", "45500")], Decimal("20"))
    assert check.disagreement
    assert check.max_diff_bps is not None and check.max_diff_bps > 100


def test_disagreement_missing_source_is_flagged() -> None:
    check = check_disagreement([tick("a", "45000")], Decimal("20"))
    assert check.disagreement
    assert check.sources_ok == 1
    assert check.max_diff_bps is None


def test_schema_created_and_migration_idempotent(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "j.db")
    names = set(db.table_names(conn))
    for table in (
        "markets",
        "book_snapshots",
        "btc_ticks",
        "decisions",
        "orders",
        "fills",
        "positions",
        "outcomes",
        "model_runs",
    ):
        assert table in names
    assert db.migrate(conn) == db.SCHEMA_VERSION
    assert db.migrate(conn) == db.SCHEMA_VERSION


def test_market_upsert_keeps_first_seen(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "j.db")
    base = {
        "market_id": "m1",
        "event_id": "e1",
        "slug": "s1",
        "venue": "bayse",
        "window_start_utc": "2026-12-18T17:30:00.000+00:00",
        "window_end_utc": "2026-12-18T17:44:59.999+00:00",
        "status": "open",
    }
    db.upsert_market(conn, base)
    first = conn.execute("SELECT first_seen_utc FROM markets").fetchone()[0]
    db.upsert_market(conn, {**base, "status": "resolved", "price_to_beat": "45293.03"})
    row = conn.execute("SELECT first_seen_utc, status, price_to_beat FROM markets").fetchone()
    assert db.count_rows(conn, "markets") == 1
    assert row["first_seen_utc"] == first
    assert row["status"] == "resolved"
    assert row["price_to_beat"] == "45293.03"


def test_snapshot_and_tick_inserts_are_idempotent(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "j.db")
    snap = {
        "market_id": "m1",
        "outcome_id": "o1",
        "received_ts_utc": "2026-12-18T17:37:08.000+00:00",
    }
    assert db.insert_book_snapshot(conn, snap) is True
    assert db.insert_book_snapshot(conn, snap) is False
    tick_row = {
        "source": "coinbase",
        "price": "45589.51",
        "received_ts_utc": "2026-12-18T17:37:08.000+00:00",
    }
    assert db.insert_btc_tick(conn, tick_row) is True
    assert db.insert_btc_tick(conn, tick_row) is False
    assert db.count_rows(conn, "book_snapshots") == 1
    assert db.count_rows(conn, "btc_ticks") == 1


def test_outcome_upsert(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "j.db")
    db.upsert_outcome(conn, {"market_id": "m1", "resolved_outcome": "YES", "winner_label": "Up"})
    db.upsert_outcome(conn, {"market_id": "m1", "resolved_outcome": "YES", "winner_label": "Up"})
    assert db.count_rows(conn, "outcomes") == 1


def test_unknown_table_rejected(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "j.db")
    with pytest.raises(ValueError):
        db.count_rows(conn, "sqlite_master; DROP TABLE markets")
