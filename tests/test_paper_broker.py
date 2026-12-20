"""Tests for the paper broker and paper runner (M4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from edgetrader.math.fees import bayse_taker_fee
from edgetrader.store import db
from edgetrader.venue.base import (
    Availability,
    BookLevel,
    MarketInfo,
    OrderBook,
    OrderRequest,
    VenueAdapter,
)
from edgetrader.venue.paper import PaperBroker, PaperOrderError

T0 = datetime(2026, 12, 18, 18, 5, tzinfo=UTC)
END = datetime(2026, 12, 18, 18, 15, tzinfo=UTC)


class FakeProvider(VenueAdapter):
    def get_markets(self) -> list[MarketInfo]:
        return []

    def get_book(self, outcome_ids: list[str]) -> list[OrderBook]:
        return []

    def get_fee_rate(self, market_id: str) -> Decimal | None:
        return Decimal("0.10")

    def check_availability(self) -> Availability:
        return Availability(True, "fake", T0)

    def place_order(self, order: OrderRequest) -> str:
        raise NotImplementedError

    def cancel(self, order_id: str) -> None:
        raise NotImplementedError

    def get_open_orders(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def get_positions(self) -> list[dict[str, Any]]:
        raise NotImplementedError


def book(asks: list[tuple[str, str]], bids: list[tuple[str, str]] | None = None) -> OrderBook:
    return OrderBook(
        market_id="m1",
        outcome_id="up",
        bids=tuple(BookLevel(Decimal(p), Decimal(qty)) for p, qty in (bids or [("0.45", "100")])),
        asks=tuple(BookLevel(Decimal(p), Decimal(qty)) for p, qty in asks),
        venue_ts=None,
        received_ts=T0,
    )


def broker(latency_ms: int = 0) -> PaperBroker:
    return PaperBroker(provider=FakeProvider(), latency_ms=latency_ms, cash=Decimal("1000"))


def buy(price: str, size: str) -> OrderRequest:
    return OrderRequest("m1", "up", "BUY", Decimal(price), Decimal(size))


def later(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def test_taker_walks_book_vwap_and_fee_deducted_from_shares() -> None:
    b = broker()
    o = b.submit(buy("0.52", "15"), window_end=END, now=T0)
    fills = b.process({"up": book([("0.50", "10"), ("0.52", "10"), ("0.55", "10")])}, later(1))
    assert len(fills) == 1
    f = fills[0]
    # 10 @ 0.50 + 5 @ 0.52 = 7.60 for 15 shares -> VWAP 0.50666...
    assert f.gross_shares == Decimal("15")
    assert f.cost == Decimal("7.60")
    assert f.price == Decimal("7.60") / Decimal("15")
    assert f.liquidity == "taker"
    expected_fee = bayse_taker_fee(Decimal("15"), f.price, Decimal("0.10"))
    assert f.fee == expected_fee
    assert f.shares == Decimal("15") - expected_fee / f.price
    assert f.shares < f.gross_shares
    assert o.status == "filled"
    assert b.positions[("m1", "up")].size == f.shares


def test_taker_partial_fill_when_depth_short_and_limit_respected() -> None:
    b = broker()
    o = b.submit(buy("0.51", "50"), window_end=END, now=T0)
    fills = b.process({"up": book([("0.50", "10"), ("0.52", "100")])}, later(1))
    assert fills[0].gross_shares == Decimal("10")  # 0.52 level is above the 0.51 limit
    assert o.status == "cancelled"  # unfilled remainder cancelled


def test_latency_delays_evaluation() -> None:
    b = broker(latency_ms=2000)
    o = b.submit(buy("0.52", "5"), window_end=END, now=T0)
    assert b.process({"up": book([("0.50", "10")])}, later(1)) == []
    assert o.status == "open"
    assert len(b.process({"up": book([("0.50", "10")])}, later(3))) == 1


def test_maker_fills_only_when_market_trades_through() -> None:
    b = broker()
    o = b.submit(buy("0.45", "10"), window_end=END, now=T0)
    b.process({"up": book([("0.50", "10")])}, later(1))  # rests
    assert o.status == "open" and o.is_maker is True
    # Ask touches the limit: NOT a fill (conservative).
    assert b.process({"up": book([("0.45", "10")])}, later(2)) == []
    assert o.status == "open"
    fills = b.process({"up": book([("0.44", "10")])}, later(3))
    assert len(fills) == 1
    assert fills[0].liquidity == "maker"
    assert fills[0].fee == 0
    assert fills[0].price == Decimal("0.45")
    assert fills[0].shares == Decimal("10")


def test_auto_cancel_before_window_close() -> None:
    b = broker()
    o = b.submit(buy("0.45", "10"), window_end=END, now=T0)
    b.process({"up": book([("0.50", "10")])}, later(1))
    assert o.status == "open"
    b.process({"up": book([("0.50", "10")])}, END - timedelta(seconds=5))
    assert o.status == "cancelled"


def test_ioc_and_gtd_time_in_force() -> None:
    b = broker()
    ioc = b.submit(buy("0.45", "10"), tif="IOC", window_end=END, now=T0)
    b.process({"up": book([("0.50", "10")])}, later(1))
    assert ioc.status == "cancelled"
    gtd = b.submit(buy("0.45", "10"), tif="GTD", expires_at=later(10), window_end=END, now=T0)
    b.process({"up": book([("0.50", "10")])}, later(1))
    assert gtd.status == "open"
    b.process({"up": book([("0.50", "10")])}, later(11))
    assert gtd.status == "expired"


def test_rejects_non_limit_or_bad_orders() -> None:
    b = broker()
    with pytest.raises(PaperOrderError):
        b.submit(OrderRequest("m1", "up", "SELL", Decimal("0.5"), Decimal("1")), now=T0)
    with pytest.raises(PaperOrderError):
        b.submit(buy("1.5", "1"), now=T0)
    with pytest.raises(PaperOrderError):
        b.submit(buy("0.5", "0"), now=T0)


def test_settlement_winner_pays_one_loser_zero_and_cancels_orders() -> None:
    b = broker()
    b.submit(buy("0.52", "10"), window_end=END, now=T0)
    b.process({"up": book([("0.50", "100")])}, later(1))
    resting = b.submit(
        OrderRequest("m1", "down", "BUY", Decimal("0.10"), Decimal("5")), window_end=END, now=T0
    )
    start_cash = b.cash
    settled = b.settle("m1", "up")
    assert len(settled) == 1
    pos = settled[0]
    assert pos.payout == pos.size  # $1 per winning share
    assert b.cash == start_cash + pos.size
    assert resting.status == "cancelled"
    # Settling again does nothing.
    assert b.settle("m1", "up") == []


def test_settlement_losing_position_pays_zero() -> None:
    b = broker()
    b.submit(buy("0.52", "10"), window_end=END, now=T0)
    b.process({"up": book([("0.50", "100")])}, later(1))
    settled = b.settle("m1", "down")
    assert settled[0].payout == 0


def test_reads_delegate_to_provider() -> None:
    b = broker()
    assert b.get_fee_rate("m1") == Decimal("0.10")
    assert b.check_availability().reachable
    assert b.get_markets() == []


def test_restart_reconciliation_loads_orders_and_positions(tmp_path: Path) -> None:
    from edgetrader.exec.runner import PaperRunner

    path = tmp_path / "paper.db"
    conn = db.connect(path)
    db.upsert_order(
        conn,
        {
            "order_id": "paper-3",
            "market_id": "m1",
            "outcome_id": "up",
            "side": "BUY",
            "price": "0.45",
            "size": "10",
            "status": "open",
            "mode": "paper",
            "created_ts_utc": "2026-12-18T18:05:00.000+00:00",
            "updated_ts_utc": "2026-12-18T18:05:00.000+00:00",
            "raw_json": (
                '{"remaining": "10", "tif": "GTC", "fee_rate": "0.10",'
                ' "evaluated": true, "is_maker": true}'
            ),
        },
    )
    db.upsert_position(
        conn,
        {
            "market_id": "m2",
            "outcome_id": "down",
            "size": "7",
            "avg_price": "0.5",
            "mode": "paper",
            "updated_ts_utc": "2026-12-18T18:05:00.000+00:00",
            "cost": "3.5",
            "settled": 0,
            "payout": "0",
            "window_start_utc": "2026-12-18T18:00:00.000+00:00",
        },
    )
    runner = PaperRunner(FakeProvider(), [], conn)
    assert [o["order_id"] for o in runner.broker.get_open_orders()] == ["paper-3"]
    pos = runner.broker.positions[("m2", "down")]
    assert pos.size == Decimal("7") and pos.cost == Decimal("3.5")
    assert runner.window_of["m2"] == datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
    # New order ids continue after the restored ones.
    new = runner.broker.submit(buy("0.40", "1"), now=T0)
    assert new.order_id == "paper-4"
    conn.close()


def test_schema_migration_adds_position_columns(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "x.db")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)")}
    assert {"cost", "settled", "payout", "window_start_utc"} <= cols
    assert db.migrate(conn) == 2
    conn.close()


def test_cli_paper_is_implemented() -> None:
    from edgetrader.cli import build_parser

    args = build_parser().parse_args(["paper", "--bankroll", "1000"])
    assert args.command == "paper"
    assert args.bankroll == Decimal("1000")


# --- end-to-end runner ---------------------------------------------------------


class FakeClient(FakeProvider):
    """Read-only Bayse stand-in serving one active market."""

    def __init__(self, up_ask: str) -> None:
        from edgetrader.venue.bayse import window_start_for

        start = window_start_for(datetime.now(UTC))
        self.market = MarketInfo(
            venue="bayse",
            event_id="e1",
            market_id="m1",
            slug="s",
            series_slug="crypto-btc-15min",
            engine="CLOB",
            title="t",
            window_start=start,
            window_end=start + timedelta(minutes=15),
            resolution_due=None,
            price_to_beat=Decimal("45000"),
            up_outcome_id="up",
            down_outcome_id="down",
            fee_rate=Decimal("0.10"),
            min_order=Decimal("1"),
            currency="USD",
            tick_size=None,
            status="open",
            market_status="open",
            resolved_outcome=None,
            resolved_at=None,
            resolution_source=None,
            rules_text=None,
        )
        self.up_ask = Decimal(up_ask)

    def get_market_for_window(self, start: datetime) -> MarketInfo | None:
        return self.market if start == self.market.window_start else None

    def get_book(self, outcome_ids: list[str], depth: int = 10) -> list[OrderBook]:
        out = []
        for oid in outcome_ids:
            ask = self.up_ask if oid == "up" else Decimal("0.50")
            out.append(
                OrderBook(
                    "m1",
                    oid,
                    (BookLevel(ask - Decimal("0.02"), Decimal("500")),),
                    (BookLevel(ask, Decimal("500")),),
                    None,
                    datetime.now(UTC),
                )
            )
        return out

    def get_recent_series_events(self) -> list[dict[str, Any]]:
        return []


class FakeFeed:
    def __init__(self, name: str) -> None:
        self.name = name
        self.n = 0

    def fetch(self) -> Any:
        from edgetrader.data.btc_feeds import PriceTick

        self.n += 1
        # Rising price so the model sees BTC above the price to beat.
        price = Decimal(45000 + 40 * self.n + (self.n % 3))
        return PriceTick(self.name, price, None, datetime.now(UTC), {})

    def close(self) -> None:
        return None


def _runner(tmp_path: Path, up_ask: str) -> tuple[Any, Any]:
    from edgetrader.exec.runner import PaperConfig, PaperRunner
    from edgetrader.strategy.engine import EngineConfig

    conn = db.connect(tmp_path / "e2e.db")
    cfg = PaperConfig(
        latency_ms=0, engine=EngineConfig(min_seconds_to_expiry=0.0, max_seconds_to_expiry=1e9)
    )
    runner = PaperRunner(FakeClient(up_ask), [FakeFeed("coinbase"), FakeFeed("kraken")], conn, cfg)
    return runner, conn


def test_runner_journals_pass_decisions(tmp_path: Path) -> None:
    runner, conn = _runner(tmp_path, "0.50")
    for _ in range(3):
        runner.cycle()
    rows = conn.execute("SELECT action, reason_codes FROM decisions").fetchall()
    assert len(rows) == 3
    assert all(r["action"] == "PASS" for r in rows)
    conn.close()


def test_runner_journals_enter_and_places_paper_order(tmp_path: Path) -> None:
    runner, conn = _runner(tmp_path, "0.50")
    # Build volatility history, then force a large model edge by making the ask cheap.
    for _ in range(8):
        runner.cycle()
    runner.client.up_ask = Decimal("0.30")
    d = runner.cycle()
    assert d is not None
    actions = [r[0] for r in conn.execute("SELECT action FROM decisions ORDER BY id")]
    assert "PASS" in actions
    if d.action == "ENTER":
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] >= 1
        runner.cycle()  # latency passed: simulated fill
        assert conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] >= 1
    else:
        raise AssertionError(f"expected ENTER, got {d.reason_codes} {d.features}")
    conn.close()
