"""Reconciling live trades whose order id was never saved (Trade #1 deadlock)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from edgetrader.exec.live_auto import LiveStore, risk_block_reasons
from edgetrader.exec.live_runner import LiveAutoTrader
from edgetrader.timeutil import to_iso
from edgetrader.venue.bayse_trading import extract_order_id, filled_shares_of, unwrap_order

MARKET = "b8ec98e3-4e57-4917-b653-2031bbe4f507"
OUTCOME = "62c82f69-e08c-4b10-b615-5c8889d91a59"
START = datetime(2026, 12, 18, 22, 30, tzinfo=UTC)
CREATED = datetime(2026, 12, 18, 22, 36, 50, tzinfo=UTC)
NOW = datetime(2026, 12, 18, 23, 30, tzinfo=UTC)

# Real Bayse NGN order for Trade #1 (GET /v1/pm/orders?currency=NGN), trimmed.
REAL_ORDER: dict[str, Any] = {
    "id": "ea0a2ed6-5800-4530-bc1b-d2ee982171fc",
    "marketId": MARKET,
    "outcomeLabel": "Up",
    "outcomeId": OUTCOME,
    "side": "BUY",
    "type": "LIMIT",
    "amount": 200,
    "price": 0.24,
    "size": 7.7,
    "filledSize": 7.7,
    "remainingSize": 0,
    "avgFillPrice": 0.25974026,
    "status": "filled",
    "timeInForce": "GTD",
    "fee": 15.1999,
    "currency": "NGN",
    "createdAt": "2026-12-18T22:36:51Z",
}
MANUAL_SAME_MARKET = {
    **REAL_ORDER,
    "id": "3d4a9b2e-0d0d-404a-bebd-39d40b960764",
    "type": "MARKET",
    "amount": 250,
    "createdAt": "2026-12-18T22:32:31Z",
}


def test_extract_order_id_shapes() -> None:
    assert extract_order_id({"engine": "CLOB", "order": {"id": "abc"}}) == "abc"
    assert extract_order_id({"id": "flat"}) == "flat"
    assert extract_order_id({"orderId": "oid"}) == "oid"
    assert extract_order_id({"data": {"order": {"orderId": "nested"}}}) == "nested"
    assert extract_order_id({"data": {"id": "d1"}}) == "d1"
    assert extract_order_id({"engine": "CLOB", "order": {"status": "open"}}) is None
    assert unwrap_order({"order": {"id": "x"}}) == {"id": "x"}


def test_filled_shares_prefers_filled_size() -> None:
    assert filled_shares_of(REAL_ORDER) == Decimal("7.7")
    assert filled_shares_of({"quantity": 3}) == Decimal("3")
    assert filled_shares_of({"filledSize": 0, "quantity": 0}) == Decimal(0)
    assert filled_shares_of({}) == Decimal(0)


class FakeBayse:
    def __init__(self, orders: list[dict[str, Any]]) -> None:
        self.orders = orders

    def list_ngn_orders(self, max_pages: int = 3) -> list[dict[str, Any]]:
        return list(self.orders)

    def get_order(self, order_id: str) -> dict[str, Any]:
        for o in self.orders:
            if o["id"] == order_id:
                return dict(o)
        raise AssertionError(order_id)

    def balances(self) -> dict[str, Decimal]:
        return {"NGN": Decimal("4212")}


class FakeMarket:
    def __init__(self, resolved: str | None) -> None:
        self.market_id = MARKET
        self.resolved_outcome = resolved


class FakePublic:
    def __init__(self, resolved: str | None) -> None:
        self.resolved = resolved

    def get_market_for_window(self, start: datetime) -> FakeMarket:
        return FakeMarket(self.resolved)


def _trade(store: LiveStore, **over: Any) -> int:
    row: dict[str, Any] = {
        "market_id": MARKET,
        "window_start_utc": to_iso(START),
        "day_utc": "2026-12-18",
        "outcome_id": OUTCOME,
        "side": "UP",
        "stake_ngn": "200",
        "limit_price": "0.24",
        "order_id": None,
        "status": "pending",
        "settled": 0,
        "created_utc": to_iso(CREATED),
        "updated_utc": to_iso(CREATED),
    }
    row.update(over)
    return store.record_trade(row)


def _trader(tmp_path: Path, orders: list[dict[str, Any]], resolved: str | None) -> LiveAutoTrader:
    store = LiveStore(tmp_path / "live.db")
    fake = FakeBayse(orders)
    return LiveAutoTrader(
        store=store,
        live_allowed=True,
        trading=fake,  # type: ignore[arg-type]
        public=FakePublic(resolved),
    )


def _row(t: LiveAutoTrader) -> dict[str, Any]:
    return dict(t.store.conn.execute("SELECT * FROM trades WHERE id = 1").fetchone())


def _blocked(t: LiveAutoTrader) -> list[str]:
    return risk_block_reasons(
        t.store,
        armed=True,
        live_allowed=True,
        market_id="other",
        stake=Decimal("200"),
        day_utc="2026-12-18",
    )


def test_backfill_and_settle_trade_without_order_id(tmp_path: Path) -> None:
    t = _trader(tmp_path, [MANUAL_SAME_MARKET, REAL_ORDER], "YES")
    _trade(t.store)
    assert "OPEN_POSITION_EXISTS" in _blocked(t)
    t._refresh_orders(NOW)
    row = _row(t)
    assert row["order_id"] == REAL_ORDER["id"]  # not the earlier manual order
    assert row["settled"] == 1 and row["status"] == "filled"
    assert Decimal(row["payout_ngn"]) == Decimal("770.0")
    assert Decimal(row["pnl_ngn"]) == Decimal("570.0")
    assert t.store.block_state().block_trades_settled == 1
    assert any("Won" in n.caption for n in t.outbox)
    assert "OPEN_POSITION_EXISTS" not in _blocked(t)


def test_lost_backfilled_trade(tmp_path: Path) -> None:
    t = _trader(tmp_path, [REAL_ORDER], "NO")
    _trade(t.store)
    t._refresh_orders(NOW)
    row = _row(t)
    assert row["settled"] == 1 and Decimal(row["pnl_ngn"]) == Decimal("-200")


def test_backfilled_trade_waits_for_resolution(tmp_path: Path) -> None:
    t = _trader(tmp_path, [REAL_ORDER], None)
    _trade(t.store)
    t._refresh_orders(CREATED + timedelta(minutes=2))
    row = _row(t)
    assert row["order_id"] == REAL_ORDER["id"] and row["settled"] == 0


def test_unmatched_trade_closes_after_grace(tmp_path: Path) -> None:
    t = _trader(tmp_path, [MANUAL_SAME_MARKET], "YES")
    _trade(t.store)
    t._refresh_orders(START + timedelta(minutes=17))
    assert _row(t)["settled"] == 0  # inside 5 min grace
    t._refresh_orders(START + timedelta(minutes=21))
    row = _row(t)
    assert row["settled"] == 1 and row["status"] == "unmatched"
    assert Decimal(row["pnl_ngn"]) == 0
    assert "OPEN_POSITION_EXISTS" not in _blocked(t)
    assert t.store.block_state().block_trades_settled == 0


SUBMITTED_ORDER = {**REAL_ORDER, "id": "sub-1", "createdAt": "2026-12-18T22:36:51Z"}


@pytest.mark.parametrize("status", ["cancelled", "expired", "rejected"])
def test_zero_fill_closed_order_unblocks_before_resolution(tmp_path: Path, status: str) -> None:
    order = {**SUBMITTED_ORDER, "status": status, "filledSize": 0}
    t = _trader(tmp_path, [order], None)
    _trade(t.store, order_id="sub-1", status="open")
    assert "OPEN_POSITION_EXISTS" in _blocked(t)
    t._refresh_orders(CREATED + timedelta(minutes=1))
    row = _row(t)
    assert row["settled"] == 1 and row["status"] == status
    assert "OPEN_POSITION_EXISTS" not in _blocked(t)


def test_known_order_settles_with_filled_size(tmp_path: Path) -> None:
    t = _trader(tmp_path, [SUBMITTED_ORDER], "YES")
    _trade(t.store, order_id="sub-1", status="open")
    t._refresh_orders(NOW)
    row = _row(t)
    assert row["settled"] == 1 and Decimal(row["payout_ngn"]) == Decimal("770.0")
