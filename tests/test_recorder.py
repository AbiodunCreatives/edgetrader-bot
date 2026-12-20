"""Recorder and CLI record smoke tests with mocked HTTP (real captured payloads)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from edgetrader.cli import main
from edgetrader.data.btc_feeds import BtcFeed, parse_coinbase, parse_kraken
from edgetrader.data.recorder import Recorder, winner_label_from_resolved
from edgetrader.store import db
from edgetrader.venue.bayse import BaysePublicClient

FIX = Path(__file__).parent / "fixtures"
FIXED_NOW = datetime(2026, 12, 18, 17, 37, tzinfo=UTC)

COINBASE = {"price": "45589.51", "time": "2026-12-18T17:36:19.968620569Z"}
KRAKEN = {"result": {"XXBTZUSD": {"c": ["45591.00000", "0.00013802"]}}, "error": []}


def load(name: str) -> object:
    return json.loads((FIX / name).read_text())


def bayse_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/health":
        return httpx.Response(200, json=load("bayse_health.json"))
    if path == "/v1/pm/events/series/crypto-btc-15min/lean-events":
        return httpx.Response(200, json=load("bayse_lean_events_btc15m.json"))
    if path == "/v1/pm/books":
        return httpx.Response(200, json=load("bayse_books_btc15m.json"))
    if path.startswith("/v1/pm/events/slug/"):
        fixture = FIX / f"bayse_event_{path.rsplit('/', 1)[-1]}.json"
        if fixture.exists():
            return httpx.Response(200, json=json.loads(fixture.read_text()))
        return httpx.Response(404, json={})
    return httpx.Response(404, json={})


def make_feeds(kraken_price: str = "45591.00000") -> list[BtcFeed]:
    kraken = {"result": {"XXBTZUSD": {"c": [kraken_price, "0.1"]}}, "error": []}
    return [
        BtcFeed(
            "coinbase",
            "https://cb.test/ticker",
            parse_coinbase,
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=COINBASE)),
        ),
        BtcFeed(
            "kraken",
            "https://kr.test/ticker",
            parse_kraken,
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=kraken)),
        ),
    ]


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("edgetrader.data.discovery.utc_now", lambda: FIXED_NOW)
    monkeypatch.setattr("edgetrader.venue.bayse.utc_now", lambda: FIXED_NOW)
    monkeypatch.setattr("edgetrader.data.recorder.utc_now", lambda: FIXED_NOW)


def build(tmp_path: Path, feeds: list[BtcFeed] | None = None) -> tuple[Recorder, object]:
    client = BaysePublicClient(transport=httpx.MockTransport(bayse_handler), retries=1)
    conn = db.connect(tmp_path / "rec.db")
    recorder = Recorder(client, feeds or make_feeds(), conn, interval_s=0.01)
    return recorder, conn


def test_recorder_cycle_writes_markets_books_ticks_outcomes(tmp_path: Path) -> None:
    recorder, conn = build(tmp_path)
    recorder.cycle()
    # active + next discovered, plus resolved events from the series listing
    assert db.count_rows(conn, "markets") >= 2  # type: ignore[arg-type]
    assert db.count_rows(conn, "book_snapshots") == 2  # type: ignore[arg-type]
    assert db.count_rows(conn, "btc_ticks") == 2  # type: ignore[arg-type]
    assert db.count_rows(conn, "feed_checks") == 1  # type: ignore[arg-type]
    # lean-events fixture has 19 resolved events, all with fixtures? only some captured
    labels = {
        r[0]
        for r in conn.execute("SELECT outcome_label FROM book_snapshots").fetchall()  # type: ignore[attr-defined]
    }
    assert labels == {"Up", "Down"}


def test_recorder_records_resolved_outcomes(tmp_path: Path) -> None:
    recorder, conn = build(tmp_path)
    recorder.cycle()
    rows = conn.execute(  # type: ignore[attr-defined]
        "SELECT resolved_outcome, winner_label, price_to_beat FROM outcomes"
    ).fetchall()
    assert len(rows) >= 2
    mapping = {r["resolved_outcome"]: r["winner_label"] for r in rows}
    assert mapping.get("YES") == "Up"
    assert mapping.get("NO") == "Down"


def test_recorder_flags_feed_disagreement(tmp_path: Path) -> None:
    recorder, conn = build(tmp_path, make_feeds(kraken_price="46000"))
    recorder.cycle()
    row = conn.execute("SELECT disagreement, max_diff_bps FROM feed_checks").fetchone()  # type: ignore[attr-defined]
    assert row["disagreement"] == 1
    assert recorder.stats.disagreements == 1


def test_recorder_survives_bayse_book_failure(tmp_path: Path) -> None:
    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/pm/books":
            return httpx.Response(503)
        return bayse_handler(request)

    client = BaysePublicClient(transport=httpx.MockTransport(flaky), retries=1)
    conn = db.connect(tmp_path / "rec.db")
    recorder = Recorder(client, make_feeds(), conn, interval_s=0.01)
    recorder.cycle()
    assert db.count_rows(conn, "book_snapshots") == 0
    assert db.count_rows(conn, "btc_ticks") == 2
    assert recorder.stats.errors >= 1


def test_recorder_run_duration_stops(tmp_path: Path) -> None:
    recorder, _conn = build(tmp_path)
    stats = recorder.run(duration_s=0.05)
    assert stats.cycles >= 1


def test_winner_label_mapping() -> None:
    assert winner_label_from_resolved("YES") == "Up"
    assert winner_label_from_resolved("no") == "Down"
    assert winner_label_from_resolved(None) is None
    assert winner_label_from_resolved("VOID") is None


def test_cli_record_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_client(**kwargs: object) -> BaysePublicClient:
        return BaysePublicClient(transport=httpx.MockTransport(bayse_handler), retries=1)

    monkeypatch.setattr("edgetrader.venue.bayse.BaysePublicClient", fake_client)

    import edgetrader.data.btc_feeds as feeds_mod

    monkeypatch.setattr(feeds_mod, "default_feeds", make_feeds)
    db_path = tmp_path / "cli.db"
    code = main(["record", "--db", str(db_path), "--interval", "0.01", "--duration", "0.05"])
    assert code == 0
    conn = db.connect(db_path)
    assert db.count_rows(conn, "btc_ticks") >= 2
    assert db.count_rows(conn, "book_snapshots") >= 2


def test_bayse_fee_formula() -> None:
    from edgetrader.math import bayse_taker_fee

    # Docs table (feeRate 0.10): fee as % of trade value is 7.0% at P=0.30, 5.0% at 0.50/0.70/0.90
    for price, expected_pct in (("0.30", "7.0"), ("0.50", "5.0"), ("0.70", "5.0"), ("0.90", "5.0")):
        p = Decimal(price)
        fee = bayse_taker_fee(1, p, "0.10")
        pct = (fee / p * 100).quantize(Decimal("0.1"))
        assert pct == Decimal(expected_pct), price


def test_bayse_fee_cap_and_validation() -> None:
    from edgetrader.math import bayse_taker_fee

    assert bayse_taker_fee(1_000_000, "0.5", "0.10") == Decimal("1000")
    with pytest.raises(ValueError):
        bayse_taker_fee(-1, "0.5", "0.10")
