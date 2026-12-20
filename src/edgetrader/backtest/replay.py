"""Replay recorded data chronologically through the real model, engine, broker and risk.

No lookahead: at a replay time t, only book snapshots and BTC ticks with
``received_ts_utc <= t`` are visible. Outcomes are used only after the window
has closed, to settle simulated positions.

The replay uses the M3 baseline model, the M4 decision engine (Bayse fee-aware
edge gate and execution gates), the M4 paper broker (limit orders, depth walk,
latency, fees, settlement) and the M5 risk manager (caps, loss limits,
cooldown, model-error breaker).

It never writes to the input database: callers open it read-only.
"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from edgetrader.model.baseline import (
    PricePoint,
    baseline_probability,
    ewma_sigma_per_sqrt_second,
)
from edgetrader.risk.manager import RiskManager, SettledResult
from edgetrader.strategy.engine import Decision, EngineConfig, Exposure, FeedStatus, Quote, decide
from edgetrader.timeutil import parse_iso
from edgetrader.venue.base import (
    Availability,
    BookLevel,
    MarketInfo,
    OrderBook,
    OrderRequest,
    VenueAdapter,
)
from edgetrader.venue.paper import PaperBroker, PaperOrderError

WINDOW_SECONDS = 900


class _NullProvider(VenueAdapter):
    """Provider stub: the replay feeds books directly, so there is no network access."""

    def get_markets(self) -> list[MarketInfo]:
        return []

    def get_book(self, outcome_ids: list[str]) -> list[OrderBook]:
        return []

    def get_fee_rate(self, market_id: str) -> Decimal | None:
        return None

    def check_availability(self) -> Availability:
        raise NotImplementedError

    def place_order(self, order: OrderRequest) -> str:
        raise NotImplementedError

    def cancel(self, order_id: str) -> None:
        raise NotImplementedError

    def get_open_orders(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def get_positions(self) -> list[dict[str, Any]]:
        raise NotImplementedError


@dataclass(frozen=True)
class BacktestConfig:
    bankroll: Decimal = Decimal("1000")
    engine: EngineConfig = field(default_factory=EngineConfig)
    latency_ms: int = 250
    vol_lookback_s: float = 1800.0
    max_tick_age_s: float = 30.0
    max_book_age_s: float = 60.0
    disagreement_bps: float = 20.0
    close_line_seconds: float = 60.0  # closing line = last book within this long before close
    sigma_p: float = 0.10


@dataclass
class MarketReplay:
    market_id: str
    slug: str
    window_start: datetime
    window_end: datetime  # close boundary
    price_to_beat: Decimal | None
    up_id: str | None
    down_id: str | None
    fee_rate: Decimal | None
    min_order: Decimal | None
    winner: str | None  # "Up" / "Down" / None if unresolved

    def side_of(self, outcome_id: str) -> str | None:
        if outcome_id == self.up_id:
            return "Up"
        if outcome_id == self.down_id:
            return "Down"
        return None


@dataclass
class TradeRecord:
    market_id: str
    order_id: str
    side: str
    outcome_id: str
    decision_ts: datetime
    limit_price: Decimal
    p_side: float | None
    edge: float | None
    filled: bool = False
    entry_ts: datetime | None = None
    entry_price: Decimal = Decimal(0)  # VWAP paid
    shares: Decimal = Decimal(0)  # shares received after fee
    cost: Decimal = Decimal(0)
    fee: Decimal = Decimal(0)
    close_mid: float | None = None
    clv: float | None = None  # closing mid of the bought side - entry VWAP
    won: bool | None = None
    payout: Decimal = Decimal(0)
    pnl: Decimal = Decimal(0)
    settled_at: datetime | None = None


@dataclass
class DecisionRecord:
    market_id: str
    ts: datetime
    action: str
    side: str | None
    reasons: tuple[str, ...]
    p_up: float | None
    market_p_up: float | None
    outcome_up: int | None


@dataclass
class BacktestResult:
    markets_total: int = 0
    markets_resolved: int = 0
    markets_replayed: int = 0
    decisions: list[DecisionRecord] = field(default_factory=list)
    orders: list[TradeRecord] = field(default_factory=list)
    bankroll_start: Decimal = Decimal(0)
    bankroll_end: Decimal = Decimal(0)
    equity_curve: list[tuple[datetime, Decimal]] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)
    lookahead_violations: int = 0

    @property
    def trades(self) -> list[TradeRecord]:
        return [t for t in self.orders if t.filled]

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


def _close_boundary(window_end: datetime) -> datetime:
    if window_end.microsecond >= 999_000:
        return window_end + timedelta(milliseconds=1)
    return window_end


def load_markets(conn: sqlite3.Connection) -> list[MarketReplay]:
    rows = conn.execute(
        "SELECT m.market_id, m.slug, m.window_start_utc, m.window_end_utc, m.price_to_beat, "
        "m.up_outcome_id, m.down_outcome_id, m.fee_rate, m.min_order, o.winner_label "
        "FROM markets m LEFT JOIN outcomes o ON o.market_id = m.market_id "
        "ORDER BY m.window_start_utc"
    ).fetchall()
    out: list[MarketReplay] = []
    for r in rows:
        winner = r[9] if r[9] in ("Up", "Down") else None
        out.append(
            MarketReplay(
                market_id=str(r[0]),
                slug=str(r[1]),
                window_start=parse_iso(r[2]),
                window_end=_close_boundary(parse_iso(r[3])),
                price_to_beat=Decimal(r[4]) if r[4] is not None else None,
                up_id=r[5],
                down_id=r[6],
                fee_rate=Decimal(r[7]) if r[7] is not None else None,
                min_order=Decimal(r[8]) if r[8] is not None else None,
                winner=winner,
            )
        )
    return out


@dataclass
class _Snap:
    ts: datetime
    outcome_id: str
    book: OrderBook


def _levels(text: str | None) -> tuple[BookLevel, ...]:
    if not text:
        return ()
    try:
        items = json.loads(text)
    except ValueError:
        return ()
    return tuple(
        BookLevel(Decimal(str(i["price"])), Decimal(str(i["quantity"])))
        for i in items
        if isinstance(i, dict) and "price" in i and "quantity" in i
    )


def load_snapshots(conn: sqlite3.Connection, market_id: str) -> list[_Snap]:
    rows = conn.execute(
        "SELECT outcome_id, received_ts_utc, venue_ts_utc, bid_depth_json, "
        "ask_depth_json, best_bid, best_ask FROM book_snapshots WHERE market_id = ? "
        "ORDER BY received_ts_utc, id",
        (market_id,),
    ).fetchall()
    snaps: list[_Snap] = []
    for r in rows:
        ts = parse_iso(r[1])
        bids = tuple(sorted(_levels(r[3]), key=lambda lv: lv.price, reverse=True))
        asks = tuple(sorted(_levels(r[4]), key=lambda lv: lv.price))
        book = OrderBook(
            market_id=market_id,
            outcome_id=str(r[0]),
            bids=bids,
            asks=asks,
            venue_ts=parse_iso(r[2]) if r[2] else None,
            received_ts=ts,
        )
        snaps.append(_Snap(ts, str(r[0]), book))
    return snaps


@dataclass
class _TickRow:
    ts: datetime
    source: str
    price: float


def load_ticks(conn: sqlite3.Connection) -> list[_TickRow]:
    rows = conn.execute(
        "SELECT source, price, received_ts_utc FROM btc_ticks ORDER BY received_ts_utc, id"
    ).fetchall()
    return [_TickRow(parse_iso(r[2]), str(r[0]), float(r[1])) for r in rows]


def _consensus(ticks: list[_TickRow]) -> list[tuple[datetime, float, dict[str, float]]]:
    latest: dict[str, float] = {}
    out: list[tuple[datetime, float, dict[str, float]]] = []
    i = 0
    while i < len(ticks):
        j = i
        while j < len(ticks) and ticks[j].ts == ticks[i].ts:
            latest[ticks[j].source] = ticks[j].price
            j += 1
        out.append((ticks[i].ts, sum(latest.values()) / len(latest), dict(latest)))
        i = j
    return out


def _mid(book: OrderBook | None) -> float | None:
    if book is None or book.best_bid is None or book.best_ask is None:
        return None
    return float((book.best_bid + book.best_ask) / 2)


def _quote(book: OrderBook | None) -> Quote:
    if book is None:
        return Quote(None, None, Decimal(0))
    depth = book.asks[0].quantity if book.asks else Decimal(0)
    return Quote(book.best_bid, book.best_ask, depth, book.received_ts)


def _market_p_up(up: OrderBook | None, down: OrderBook | None) -> float | None:
    a, b = _mid(up), _mid(down)
    if a is None or b is None or a + b <= 0:
        return None
    return a / (a + b)


def _exposures(broker: PaperBroker, window_of: dict[str, datetime]) -> list[Exposure]:
    out: list[Exposure] = []
    for pos in broker.positions.values():
        if pos.settled or pos.size <= 0:
            continue
        start = window_of.get(pos.market_id)
        if start is not None:
            out.append(Exposure(pos.market_id, start, pos.cost))
    for order in broker.orders.values():
        if order.status == "open":
            start = window_of.get(order.market_id)
            if start is not None:
                out.append(Exposure(order.market_id, start, order.remaining * order.limit_price))
    return out


def closing_mid(
    snaps: list[_Snap], outcome_id: str, close: datetime, within_s: float
) -> float | None:
    """Mid of the last snapshot for this outcome at or before close, if near the close."""
    best: _Snap | None = None
    for s in snaps:
        if s.outcome_id != outcome_id or s.ts > close:
            continue
        best = s
    if best is None or (close - best.ts).total_seconds() > within_s:
        return None
    return _mid(best.book)


def run_backtest(conn: sqlite3.Connection, config: BacktestConfig | None = None) -> BacktestResult:
    cfg = config or BacktestConfig()
    result = BacktestResult(bankroll_start=cfg.bankroll, bankroll_end=cfg.bankroll)
    markets = load_markets(conn)
    result.markets_total = len(markets)
    series = _consensus(load_ticks(conn))
    series_ts = [s[0] for s in series]

    broker = PaperBroker(provider=_NullProvider(), latency_ms=cfg.latency_ms, cash=cfg.bankroll)
    risk = RiskManager()
    settled_results: list[SettledResult] = []
    equity = cfg.bankroll
    window_of = {m.market_id: m.window_start for m in markets}
    by_order: dict[str, TradeRecord] = {}
    snaps_of: dict[str, list[_Snap]] = {}
    market_of = {m.market_id: m for m in markets}
    unsettled: set[str] = set()
    seen_fills: set[str] = set()

    def sync_fills() -> None:
        for fill in broker.fills:
            if fill.fill_id in seen_fills:
                continue
            seen_fills.add(fill.fill_id)
            trade = by_order.get(fill.order_id)
            if trade is None:
                continue
            trade.filled = True
            trade.entry_ts = fill.filled_at
            trade.entry_price = fill.price
            trade.shares = fill.shares
            trade.cost = fill.cost
            trade.fee = fill.fee
            m = market_of[trade.market_id]
            cm = closing_mid(
                snaps_of.get(m.market_id, []),
                trade.outcome_id,
                m.window_end,
                cfg.close_line_seconds,
            )
            trade.close_mid = cm
            if cm is not None:
                trade.clv = cm - float(fill.price)
            unsettled.add(trade.market_id)

    def settle_due(now: datetime) -> None:
        nonlocal equity
        for mid in sorted(unsettled, key=lambda x: market_of[x].window_end):
            m = market_of[mid]
            # Outcomes are known only after the close; settlement lands ~1-2 min later.
            if m.winner is None or now < m.window_end + timedelta(minutes=2):
                continue
            winner_id = m.up_id if m.winner == "Up" else m.down_id
            for pos in broker.settle(mid, winner_id, now):
                side = m.side_of(pos.outcome_id)
                pnl = pos.payout - pos.cost
                equity += pnl
                for t in result.orders:
                    if t.market_id == mid and t.side == side and t.filled and t.settled_at is None:
                        t.payout = pos.payout
                        t.pnl = pnl
                        t.won = pos.payout > 0
                        t.settled_at = now
                        p_up = None
                        if t.p_side is not None:
                            p_up = t.p_side if t.side == "Up" else 1 - t.p_side
                        settled_results.append(
                            SettledResult(now, pnl, p_up, 1 if m.winner == "Up" else 0)
                        )
                result.equity_curve.append((now, equity))
            unsettled.discard(mid)

    for market in markets:
        if market.winner is None:
            result.skip("market not resolved")
            continue
        result.markets_resolved += 1
        snaps = load_snapshots(conn, market.market_id)
        snaps_of[market.market_id] = snaps
        times = sorted({s.ts for s in snaps if market.window_start <= s.ts < market.window_end})
        if not times:
            result.skip("no book snapshots inside the window")
            continue
        result.markets_replayed += 1

        for t in times:
            settle_due(t)
            latest: dict[str, _Snap] = {}
            for s in snaps:
                if s.ts > t:
                    break
                latest[s.outcome_id] = s
            books = {
                oid: s.book
                for oid, s in latest.items()
                if (t - s.ts).total_seconds() <= cfg.max_book_age_s
            }
            broker.process(books, t)
            sync_fills()

            end_idx = bisect_right(series_ts, t)
            s_t: float | None = None
            sigma: float | None = None
            disagreement = True
            fresh = False
            if end_idx > 0:
                ts_last, price_last, per_source = series[end_idx - 1]
                fresh = (t - ts_last).total_seconds() <= cfg.max_tick_age_s
                if len(per_source) >= 2:
                    hi, lo = max(per_source.values()), min(per_source.values())
                    disagreement = (hi - lo) / ((hi + lo) / 2) * 10_000 > cfg.disagreement_bps
                if fresh:
                    s_t = price_last
                lookback = t - timedelta(seconds=cfg.vol_lookback_s)
                hist = [PricePoint(ts, p) for ts, p, _ in series[:end_idx] if ts >= lookback]
                sigma = ewma_sigma_per_sqrt_second(hist)

            seconds_left = (market.window_end - t).total_seconds()
            observed_avg: float | None = None
            if seconds_left <= 60:
                avg_start = market.window_end - timedelta(seconds=60)
                vals = [p for ts, p, _ in series[:end_idx] if avg_start <= ts <= t]
                if vals:
                    observed_avg = sum(vals) / len(vals)
            estimate = baseline_probability(
                float(market.price_to_beat) if market.price_to_beat is not None else None,
                s_t,
                seconds_left,
                sigma,
                observed_twap_avg=observed_avg,
                sigma_p=cfg.sigma_p,
            )

            up_book = books.get(market.up_id or "")
            down_book = books.get(market.down_id or "")
            exposures = _exposures(broker, window_of)
            verdict = risk.evaluate(
                now=t,
                bankroll=cfg.bankroll,
                proposed_stake=Decimal(0),
                market_exposure=sum(
                    (e.cost for e in exposures if e.market_id == market.market_id), Decimal(0)
                ),
                correlated_exposure=sum(
                    (
                        e.cost
                        for e in exposures
                        if abs((e.window_start - market.window_start).total_seconds())
                        <= WINDOW_SECONDS
                    ),
                    Decimal(0),
                ),
                total_exposure=sum((e.cost for e in exposures), Decimal(0)),
                settled=settled_results,
                feed_ok=fresh and not disagreement,
            )
            block = tuple(c for c in verdict.reason_codes if c != "RISK_MARKET_ALREADY_OPEN")
            decision: Decision = decide(
                market_id=market.market_id,
                window_start=market.window_start,
                now=t,
                seconds_to_expiry=seconds_left,
                up=_quote(up_book),
                down=_quote(down_book),
                estimate=estimate,
                fee_rate=market.fee_rate,
                feed=FeedStatus(fresh, disagreement),
                bankroll=cfg.bankroll,
                exposures=exposures,
                min_order=market.min_order,
                config=cfg.engine,
                risk_block_reasons=block,
                risk_max_stake=verdict.max_stake,
            )
            result.decisions.append(
                DecisionRecord(
                    market.market_id,
                    t,
                    decision.action,
                    decision.side,
                    decision.reason_codes,
                    decision.p_hat,
                    _market_p_up(up_book, down_book),
                    1 if market.winner == "Up" else 0,
                )
            )
            if (
                decision.action == "ENTER"
                and decision.side
                and decision.price is not None
                and decision.shares > 0
            ):
                outcome = market.up_id if decision.side == "Up" else market.down_id
                try:
                    order = broker.submit(
                        OrderRequest(
                            market.market_id,
                            outcome or "",
                            "BUY",
                            decision.price,
                            decision.shares,
                        ),
                        tif="IOC",
                        window_end=market.window_end,
                        fee_rate=market.fee_rate,
                        now=t,
                    )
                except PaperOrderError:
                    continue
                edge = decision.features.get(f"{decision.side.lower()}_edge")
                p_side = None
                if decision.p_hat is not None:
                    p_side = decision.p_hat if decision.side == "Up" else 1 - decision.p_hat
                rec = TradeRecord(
                    market_id=market.market_id,
                    order_id=order.order_id,
                    side=decision.side,
                    outcome_id=outcome or "",
                    decision_ts=t,
                    limit_price=decision.price,
                    p_side=p_side,
                    edge=float(edge) if edge is not None else None,
                )
                by_order[order.order_id] = rec
                result.orders.append(rec)

        # Let latency-delayed orders see the last books just before close.
        last_books: dict[str, OrderBook] = {}
        for s in snaps:
            if s.ts < market.window_end:
                last_books[s.outcome_id] = s.book
        broker.process(last_books, market.window_end - timedelta(seconds=11))
        sync_fills()

    if markets:
        settle_due(markets[-1].window_end + timedelta(days=1))
    result.bankroll_end = equity
    return result
