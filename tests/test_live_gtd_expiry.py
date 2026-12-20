"""Late-window GTD expiry guard: skip before submit when expiry is < 130s away."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from edgetrader.exec.live_auto import Candidate, LiveStore
from edgetrader.exec.live_runner import (
    MIN_GTD_EXPIRY_LEAD_S,
    ORDER_EXPIRY_BEFORE_CLOSE_S,
    LiveAutoTrader,
)

CLOSE = datetime(2026, 12, 19, 7, 30, tzinfo=UTC)


class FakeMarket:
    market_id = "m-late"
    event_id = "e-late"
    window_start = CLOSE - timedelta(minutes=15)


class FakeTrading:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def place_limit_buy(self, event_id: str, market_id: str, body: dict[str, Any]) -> Any:
        self.calls.append(body)
        return {"engine": "CLOB", "order": {"id": "o1", "status": "open"}}


def _candidate() -> Candidate:
    return Candidate(
        side="UP",
        outcome_id="o-up",
        ask=Decimal("0.24"),
        bid=Decimal("0.22"),
        spread=Decimal("0.02"),
        fee=Decimal("0.01"),
        p_side=Decimal("0.40"),
        edge=Decimal("0.15"),
        limit_price=Decimal("0.26"),
    )


def _trader(tmp_path: Path) -> tuple[LiveAutoTrader, FakeTrading]:
    fake = FakeTrading()
    t = LiveAutoTrader(
        store=LiveStore(tmp_path / "live.db"),
        live_allowed=True,
        trading=fake,  # type: ignore[arg-type]
    )
    return t, fake


def _run(t: LiveAutoTrader, seconds_left: float) -> dict[str, Any] | None:
    now = CLOSE - timedelta(seconds=seconds_left)
    return t._execute(FakeMarket(), _candidate(), CLOSE, now, "2026-12-19", dry=False)


def _rows(t: LiveAutoTrader) -> int:
    return int(t.store.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0])


def test_min_lead_is_two_minutes_plus_buffer() -> None:
    assert MIN_GTD_EXPIRY_LEAD_S == 130


# expires = close - 90s, so lead = seconds_left - 90


def test_too_close_is_skipped_before_record(tmp_path: Path) -> None:
    t, fake = _trader(tmp_path)
    left = ORDER_EXPIRY_BEFORE_CLOSE_S + MIN_GTD_EXPIRY_LEAD_S - 1  # lead 129s
    assert _run(t, left) is None
    assert fake.calls == []
    assert _rows(t) == 0
    assert t.outbox == []
    assert t.last_skip == "GTD_EXPIRY_TOO_CLOSE"


def test_observed_late_failure_window_is_skipped(tmp_path: Path) -> None:
    t, fake = _trader(tmp_path)
    assert _run(t, 150) is None  # lead 60s, the kind of order Bayse rejected
    assert fake.calls == [] and _rows(t) == 0


def test_boundary_exactly_min_lead_is_allowed(tmp_path: Path) -> None:
    t, fake = _trader(tmp_path)
    left = ORDER_EXPIRY_BEFORE_CLOSE_S + MIN_GTD_EXPIRY_LEAD_S  # lead exactly 130s
    row = _run(t, left)
    assert row is not None and row["status"] == "open"
    assert len(fake.calls) == 1
    assert fake.calls[0]["timeInForce"] == "GTD"
    assert fake.calls[0]["expiresAt"] == "2026-12-19T07:28:30Z"
    assert _rows(t) == 1


def test_early_window_still_submits(tmp_path: Path) -> None:
    t, fake = _trader(tmp_path)
    row = _run(t, 600)
    assert row is not None and len(fake.calls) == 1 and _rows(t) == 1


def test_skip_does_not_use_daily_slot_or_window(tmp_path: Path) -> None:
    t, _ = _trader(tmp_path)
    _run(t, 120)
    assert t.store.day_trades("2026-12-19") == 0
    assert not t.store.window_traded("m-late")
