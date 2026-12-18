"""Integration tests: risk manager, kill switch and tick preload in the paper runner."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from edgetrader.data.btc_feeds import PriceTick
from edgetrader.exec.runner import PaperConfig, PaperRunner
from edgetrader.store import db
from edgetrader.strategy.engine import EngineConfig
from edgetrader.timeutil import to_iso
from edgetrader.venue.base import BookLevel, MarketInfo, OrderBook, OrderRequest
from tests.test_paper_broker import FakeProvider


class Client(FakeProvider):
    def __init__(self, up_ask: str = "0.50") -> None:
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
            ask = self.up_ask if oid == "up" else Decimal("1") - self.up_ask + Decimal("0.02")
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


class Feed:
    def __init__(self, name: str, fail: bool = False) -> None:
        self.name = name
        self.n = 0
        self.fail = fail

    def fetch(self) -> PriceTick:
        from edgetrader.data.btc_feeds import FeedError

        if self.fail:
            raise FeedError("down")
        self.n += 1
        price = Decimal(45000 + 40 * self.n + (self.n % 3))
        return PriceTick(self.name, price, None, datetime.now(UTC), {})

    def close(self) -> None:
        return None


def make_runner(
    tmp_path: Path, db_name: str = "r.db", kill_name: str = "k.flag", **cfg: Any
) -> tuple[PaperRunner, Any, Client]:
    conn = db.connect(tmp_path / db_name)
    client = Client()
    config = PaperConfig(
        latency_ms=0,
        kill_switch_path=tmp_path / kill_name,
        engine=EngineConfig(min_seconds_to_expiry=0.0, max_seconds_to_expiry=1e9),
        **cfg,
    )
    runner = PaperRunner(client, [Feed("coinbase"), Feed("kraken")], conn, config)
    return runner, conn, client


def seed_ticks(conn: Any, newest_age_s: float, count: int = 12) -> None:
    now = datetime.now(UTC)
    for i in range(count):
        ts = now - timedelta(seconds=newest_age_s + 5 * (count - 1 - i))
        for source, bump in (("coinbase", 0), ("kraken", 1)):
            db.insert_btc_tick(
                conn,
                {
                    "source": source,
                    "price": str(45000 + 3 * i + bump + (i % 2)),
                    "venue_ts_utc": None,
                    "received_ts_utc": to_iso(ts),
                    "raw_json": None,
                },
            )
    conn.commit()


def reasons(conn: Any) -> list[list[str]]:
    return [
        json.loads(r[0]) for r in conn.execute("SELECT reason_codes FROM decisions ORDER BY id")
    ]


# --- preload ------------------------------------------------------------------------


def test_preload_recent_ticks_avoids_warmup(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "r.db")
    seed_ticks(conn, newest_age_s=2)
    conn.close()
    runner, conn, _ = make_runner(tmp_path)
    assert runner.preloaded_ticks >= 6
    d = runner.cycle()
    assert d is not None
    assert "MODEL_UNAVAILABLE" not in d.reason_codes
    assert d.p_hat is not None
    conn.close()


def test_without_preload_first_cycle_is_model_unavailable(tmp_path: Path) -> None:
    runner, conn, _ = make_runner(tmp_path)
    d = runner.cycle()
    assert d is not None and "MODEL_UNAVAILABLE" in d.reason_codes
    conn.close()


def test_preload_ignores_empty_and_stale_ticks(tmp_path: Path) -> None:
    runner, conn, _ = make_runner(tmp_path, db_name="empty.db")
    assert runner.preloaded_ticks == 0 and runner.history == []
    conn.close()

    conn = db.connect(tmp_path / "stale.db")
    seed_ticks(conn, newest_age_s=600)
    conn.close()
    runner, conn, _ = make_runner(tmp_path, db_name="stale.db")
    assert runner.preloaded_ticks == 0 and runner.history == []
    conn.close()


def test_preload_can_be_disabled(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "r.db")
    seed_ticks(conn, newest_age_s=2)
    conn.close()
    runner, conn, _ = make_runner(tmp_path, preload_ticks=False)
    assert runner.preloaded_ticks == 0
    conn.close()


# --- kill switch in runner -----------------------------------------------------------


def test_kill_switch_blocks_entries_cancels_orders_and_journals(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "r.db")
    seed_ticks(conn, newest_age_s=2)
    conn.close()
    runner, conn, client = make_runner(tmp_path)
    # A resting paper order that the kill switch must cancel.
    runner.broker.submit(
        OrderRequest("m1", "down", "BUY", Decimal("0.05"), Decimal("5")),
        window_end=datetime.now(UTC) + timedelta(minutes=10),
        fee_rate=Decimal("0.10"),
    )
    assert len(runner.broker.get_open_orders()) == 1

    runner.kill_switch.trip("test")
    client.up_ask = Decimal("0.30")  # would otherwise be a strong edge
    for _ in range(3):
        d = runner.cycle()
    assert d is not None and d.action == "PASS"
    assert "KILL_SWITCH_TRIPPED" in d.reason_codes
    assert runner.broker.get_open_orders() == []
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'open'").fetchone()[0] == 0
    assert any("KILL_SWITCH_TRIPPED" in r for r in reasons(conn))

    # Persists across restart.
    conn.close()
    runner2, conn, _ = make_runner(tmp_path)
    assert runner2.kill_switch.is_tripped()

    # Explicit clear re-enables.
    runner2.kill_switch.clear()
    assert not runner2.kill_switch.is_tripped()
    conn.close()


def test_kill_switch_file_flag_blocks_runner(tmp_path: Path) -> None:
    runner, conn, _ = make_runner(tmp_path)
    (tmp_path / "k.flag").write_text("stop")
    d = runner.cycle()
    assert d is not None and d.action == "PASS"
    assert "KILL_SWITCH_TRIPPED" in d.reason_codes
    conn.close()


def test_feed_failure_halts_entries(tmp_path: Path) -> None:
    runner, conn, _ = make_runner(tmp_path)
    runner.feeds = [Feed("coinbase", fail=True), Feed("kraken", fail=True)]
    d = runner.cycle()
    assert d is not None and d.action == "PASS"
    assert "RISK_FEED_HALT" in d.reason_codes or "STALE_DATA" in d.reason_codes
    conn.close()


def test_daily_loss_trips_kill_switch_in_runner(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "r.db")
    seed_ticks(conn, newest_age_s=2)
    # A settled paper loss of 60 on a 1000 bankroll (limit 5% = 50).
    db.upsert_position(
        conn,
        {
            "market_id": "old",
            "outcome_id": "up",
            "size": "0",
            "avg_price": None,
            "mode": "paper",
            "updated_ts_utc": to_iso(datetime.now(UTC)),
            "cost": "60",
            "settled": 1,
            "payout": "0",
            "window_start_utc": None,
        },
    )
    conn.close()
    runner, conn, _ = make_runner(tmp_path)
    d = runner.cycle()
    assert d is not None and d.action == "PASS"
    assert "DAILY_LOSS_LIMIT" in d.reason_codes
    assert runner.kill_switch.is_tripped()
    conn.close()
