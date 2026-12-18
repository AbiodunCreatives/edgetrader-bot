"""Paper broker (BUILD_SPEC.md section 7). Simulated orders only; never real money.

The broker wraps a READ-ONLY market/book provider (for example the Bayse public
client) for market data, and simulates order placement, fills and settlement
itself. It cannot send an order to any venue.

Fill model (deliberately conservative):
* Limit orders only. There are no market orders.
* Simulated latency: an order is only evaluated once ``latency_ms`` has passed
  since it was submitted.
* Taker: a buy limit at or above the best ask crosses the book. It walks the ask
  levels up to its limit price, fills only the depth that exists (partial fills
  allowed), and pays the volume-weighted average price. Bayse's taker fee
  (``bayse_taker_fee`` with the market's own fee rate) is deducted from the
  shares received, as Bayse does on buys. Any unfilled remainder is cancelled
  (immediate-or-cancel behaviour for crossing orders).
* Maker: a buy limit below the best ask rests. It fills ONLY if a later book
  shows the best ask strictly BELOW the limit price (the market traded through
  it). Touching the price is not enough. Maker fee is 0.
* Time in force: GTC orders rest until cancelled; IOC orders are cancelled if
  not filled at their first evaluation; GTD orders expire at ``expires_at``.
* Resting orders are auto-cancelled ``auto_cancel_seconds`` before window end.
* Settlement: a winning share pays $1, a losing share $0. Bayse resolves a tie
  as Up, and the recorded winner label already reflects the venue's result.
"""

from __future__ import annotations

import itertools
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from edgetrader.math.fees import bayse_taker_fee
from edgetrader.timeutil import utc_now
from edgetrader.venue.base import (
    Availability,
    MarketInfo,
    OrderBook,
    OrderRequest,
    VenueAdapter,
)

log = logging.getLogger(__name__)

TimeInForce = Literal["GTC", "IOC", "GTD"]


class PaperOrderError(ValueError):
    """The paper order was rejected before simulation."""


@dataclass
class PaperOrder:
    order_id: str
    market_id: str
    outcome_id: str
    side: str
    limit_price: Decimal
    size: Decimal  # shares requested
    remaining: Decimal
    tif: TimeInForce
    submitted_at: datetime
    active_at: datetime  # submitted_at + latency
    window_end: datetime | None
    expires_at: datetime | None
    fee_rate: Decimal
    status: str = "open"  # open, filled, cancelled, expired
    evaluated: bool = False
    is_maker: bool | None = None


@dataclass
class PaperFill:
    fill_id: str
    order_id: str
    market_id: str
    outcome_id: str
    price: Decimal  # VWAP
    shares: Decimal  # shares received after fee deduction
    gross_shares: Decimal
    fee: Decimal  # fee in USD
    cost: Decimal  # USD paid
    filled_at: datetime
    liquidity: Literal["taker", "maker"]


@dataclass
class PaperPosition:
    market_id: str
    outcome_id: str
    size: Decimal = Decimal(0)
    cost: Decimal = Decimal(0)
    window_end: datetime | None = None
    settled: bool = False
    payout: Decimal = Decimal(0)

    @property
    def avg_price(self) -> Decimal | None:
        return self.cost / self.size if self.size > 0 else None


@dataclass
class PaperBroker(VenueAdapter):
    """Simulated broker over a read-only data provider."""

    provider: VenueAdapter
    latency_ms: int = 250
    auto_cancel_seconds: float = 10.0
    cash: Decimal = Decimal(0)
    orders: dict[str, PaperOrder] = field(default_factory=dict)
    fills: list[PaperFill] = field(default_factory=list)
    positions: dict[tuple[str, str], PaperPosition] = field(default_factory=dict)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    _pending_events: list[PaperFill | PaperOrder] = field(default_factory=list)
    # Optional callable returning True when the kill switch is tripped.
    kill_check: Callable[[], bool] | None = None

    # Market data is delegated to the read-only provider --------------------

    def get_markets(self) -> list[MarketInfo]:
        return self.provider.get_markets()

    def get_book(self, outcome_ids: list[str]) -> list[OrderBook]:
        return self.provider.get_book(outcome_ids)

    def get_fee_rate(self, market_id: str) -> Decimal | None:
        return self.provider.get_fee_rate(market_id)

    def check_availability(self) -> Availability:
        return self.provider.check_availability()

    # Orders ----------------------------------------------------------------

    def place_order(self, order: OrderRequest) -> str:
        return self.submit(order).order_id

    def submit(
        self,
        order: OrderRequest,
        *,
        tif: TimeInForce = "GTC",
        window_end: datetime | None = None,
        expires_at: datetime | None = None,
        fee_rate: Decimal | None = None,
        now: datetime | None = None,
    ) -> PaperOrder:
        if self.kill_check is not None and self.kill_check():
            raise PaperOrderError("kill switch is tripped; paper order refused")
        if order.side.upper() != "BUY":
            raise PaperOrderError("paper broker supports BUY limit orders only")
        if not (Decimal(0) < order.price < Decimal(1)):
            raise PaperOrderError("limit price must be between 0 and 1")
        if order.size <= 0:
            raise PaperOrderError("size must be positive")
        rate = fee_rate if fee_rate is not None else self.get_fee_rate(order.market_id)
        if rate is None:
            raise PaperOrderError("fee rate unknown; refusing to simulate")
        moment = now or utc_now()
        oid = f"paper-{next(self._ids)}"
        paper = PaperOrder(
            order_id=oid,
            market_id=order.market_id,
            outcome_id=order.outcome_id,
            side="BUY",
            limit_price=order.price,
            size=order.size,
            remaining=order.size,
            tif=tif,
            submitted_at=moment,
            active_at=moment + timedelta(milliseconds=self.latency_ms),
            window_end=window_end,
            expires_at=expires_at,
            fee_rate=rate,
        )
        self.orders[oid] = paper
        log.info("paper order submitted", extra={"order_id": oid, "price": str(order.price)})
        return paper

    def cancel(self, order_id: str) -> None:
        order = self.orders.get(order_id)
        if order is not None and order.status == "open":
            order.status = "cancelled"

    def get_open_orders(self) -> list[dict[str, Any]]:
        return [self._order_dict(o) for o in self.orders.values() if o.status == "open"]

    def get_positions(self) -> list[dict[str, Any]]:
        return [
            {
                "market_id": p.market_id,
                "outcome_id": p.outcome_id,
                "size": str(p.size),
                "avg_price": str(p.avg_price) if p.avg_price is not None else None,
                "cost": str(p.cost),
                "settled": p.settled,
                "payout": str(p.payout),
            }
            for p in self.positions.values()
        ]

    @staticmethod
    def _order_dict(o: PaperOrder) -> dict[str, Any]:
        return {
            "order_id": o.order_id,
            "market_id": o.market_id,
            "outcome_id": o.outcome_id,
            "side": o.side,
            "price": str(o.limit_price),
            "size": str(o.size),
            "remaining": str(o.remaining),
            "status": o.status,
            "tif": o.tif,
        }

    # Simulation ------------------------------------------------------------

    def _record_fill(
        self,
        order: PaperOrder,
        gross_shares: Decimal,
        vwap: Decimal,
        liquidity: Literal["taker", "maker"],
        now: datetime,
    ) -> PaperFill:
        cost = gross_shares * vwap
        if liquidity == "taker":
            fee = bayse_taker_fee(gross_shares, vwap, order.fee_rate)
            fee_shares = fee / vwap if vwap > 0 else Decimal(0)
        else:
            fee = Decimal(0)
            fee_shares = Decimal(0)
        net = gross_shares - fee_shares
        fill = PaperFill(
            fill_id=f"fill-{order.order_id}-{len(self.fills) + 1}",
            order_id=order.order_id,
            market_id=order.market_id,
            outcome_id=order.outcome_id,
            price=vwap,
            shares=net,
            gross_shares=gross_shares,
            fee=fee,
            cost=cost,
            filled_at=now,
            liquidity=liquidity,
        )
        self.fills.append(fill)
        self.cash -= cost
        pos = self.positions.setdefault(
            (order.market_id, order.outcome_id),
            PaperPosition(order.market_id, order.outcome_id, window_end=order.window_end),
        )
        pos.size += net
        pos.cost += cost
        order.remaining -= gross_shares
        self._pending_events.append(fill)
        return fill

    def process(self, books: dict[str, OrderBook], now: datetime | None = None) -> list[PaperFill]:
        """Advance simulation against the latest books. Returns new fills."""
        moment = now or utc_now()
        new_fills: list[PaperFill] = []
        for order in self.orders.values():
            if order.status != "open":
                continue
            if order.window_end is not None and moment >= order.window_end - timedelta(
                seconds=self.auto_cancel_seconds
            ):
                order.status = "cancelled"
                log.info("paper order auto-cancelled before close", extra={"id": order.order_id})
                continue
            if order.tif == "GTD" and order.expires_at is not None and moment >= order.expires_at:
                order.status = "expired"
                continue
            if moment < order.active_at:
                continue  # simulated latency
            book = books.get(order.outcome_id)
            if book is None:
                continue
            best_ask = book.best_ask

            if not order.evaluated:
                order.evaluated = True
                crosses = best_ask is not None and order.limit_price >= best_ask
                order.is_maker = not crosses
                if crosses:
                    filled = self._walk_asks(order, book, moment)
                    if filled is not None:
                        new_fills.append(filled)
                    if order.remaining > 0:
                        order.status = "cancelled"  # IOC remainder
                    else:
                        order.status = "filled"
                    continue
                if order.tif == "IOC":
                    order.status = "cancelled"
                continue

            # Resting maker order: fills only if the ask trades strictly through.
            if best_ask is not None and best_ask < order.limit_price:
                fill = self._record_fill(order, order.remaining, order.limit_price, "maker", moment)
                new_fills.append(fill)
                order.status = "filled"
        return new_fills

    def _walk_asks(self, order: PaperOrder, book: OrderBook, now: datetime) -> PaperFill | None:
        need = order.remaining
        got = Decimal(0)
        cost = Decimal(0)
        for level in sorted(book.asks, key=lambda lv: lv.price):
            if level.price > order.limit_price or need <= 0:
                break
            take = min(need, level.quantity)
            got += take
            cost += take * level.price
            need -= take
        if got <= 0:
            return None
        return self._record_fill(order, got, cost / got, "taker", now)

    def cancel_all(self) -> list[str]:
        """Cancel every open resting order. Returns the cancelled order IDs."""
        cancelled: list[str] = []
        for order in self.orders.values():
            if order.status == "open":
                order.status = "cancelled"
                cancelled.append(order.order_id)
        return cancelled

    # Settlement ------------------------------------------------------------

    def settle(
        self,
        market_id: str,
        winning_outcome_id: str | None,
        now: datetime | None = None,
    ) -> list[PaperPosition]:
        """Settle open positions of a resolved market. Winner pays $1 per share."""
        settled: list[PaperPosition] = []
        for order in self.orders.values():
            if order.market_id == market_id and order.status == "open":
                order.status = "cancelled"
        for (mid, oid), pos in self.positions.items():
            if mid != market_id or pos.settled:
                continue
            pos.payout = pos.size if oid == winning_outcome_id else Decimal(0)
            pos.settled = True
            self.cash += pos.payout
            settled.append(pos)
            log.info(
                "paper position settled",
                extra={"market_id": mid, "outcome_id": oid, "payout": str(pos.payout)},
            )
        return settled

    # Restart reconciliation ------------------------------------------------

    def restore_order(self, order: PaperOrder) -> None:
        """Re-create an open order loaded from SQLite after a restart."""
        self.orders[order.order_id] = order
        number = order.order_id.rsplit("-", 1)[-1]
        if number.isdigit():
            self._ids = itertools.count(int(number) + 1)

    def restore_position(self, position: PaperPosition) -> None:
        self.positions[(position.market_id, position.outcome_id)] = position
