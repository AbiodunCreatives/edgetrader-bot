"""Paper-trading runner (BUILD_SPEC.md sections 6 and 7).

PAPER ONLY. The runner reads public Bayse market data and public BTC prices,
simulates orders in ``PaperBroker``, and journals every decision, including
every PASS. It never places a real order.

Each cycle:
1. Fetch BTC prices from the feeds; record ticks; check freshness/agreement.
2. Find the active BTC 15-minute market and fetch Up/Down order books.
3. Advance simulated resting orders; auto-cancel before close.
4. Settle paper positions whose markets have resolved.
5. Run the baseline model and the decision engine.
6. Journal the decision; if ENTER, submit a paper limit order.
7. Persist orders, fills and positions.

Restart-safe: on startup, open paper orders and positions are loaded from
SQLite before any new decision is made.
"""

from __future__ import annotations

import itertools
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from edgetrader.data.btc_feeds import FeedError, PriceTick, check_disagreement
from edgetrader.data.discovery import discover
from edgetrader.data.recorder import market_row, winner_label_from_resolved
from edgetrader.model.baseline import (
    PricePoint,
    baseline_probability,
    ewma_sigma_per_sqrt_second,
)
from edgetrader.risk.kill_switch import KillSwitch
from edgetrader.risk.limits import RiskLimits
from edgetrader.risk.manager import RiskManager, SettledResult
from edgetrader.store import db
from edgetrader.strategy.engine import (
    Decision,
    EngineConfig,
    Exposure,
    FeedStatus,
    Quote,
    decide,
)
from edgetrader.timeutil import parse_iso, to_iso, utc_now
from edgetrader.venue.base import MarketInfo, OrderBook, OrderRequest, VenueError
from edgetrader.venue.paper import PaperBroker, PaperOrder, PaperPosition

log = logging.getLogger(__name__)


@dataclass
class PaperConfig:
    interval_s: float = 5.0
    bankroll: Decimal = Decimal("1000")
    engine: EngineConfig = field(default_factory=EngineConfig)
    disagreement_bps: Decimal = Decimal("20")
    max_feed_age_s: float = 30.0
    vol_lookback_s: float = 1800.0
    sigma_p: float = 0.10
    outcomes_interval_s: float = 30.0
    latency_ms: int = 250
    kill_switch_path: Path = Path("edgetrader.kill")
    risk_limits: RiskLimits = field(default_factory=RiskLimits)
    preload_ticks: bool = True


@dataclass
class PaperStats:
    cycles: int = 0
    decisions: int = 0
    enters: int = 0
    passes: int = 0
    orders: int = 0
    fills: int = 0
    settled: int = 0
    errors: int = 0
    reason_counts: dict[str, int] = field(default_factory=dict)


def _s(value: object) -> str | None:
    return None if value is None else str(value)


class PaperRunner:
    def __init__(
        self,
        client: Any,
        feeds: list[Any],
        conn: sqlite3.Connection,
        config: PaperConfig | None = None,
    ) -> None:
        self.client = client
        self.feeds = feeds
        self.conn = conn
        self.cfg = config or PaperConfig()
        self.broker = PaperBroker(
            provider=client, latency_ms=self.cfg.latency_ms, cash=self.cfg.bankroll
        )
        self.stats = PaperStats()
        self.history: list[PricePoint] = []
        self.markets: dict[str, MarketInfo] = {}
        self.outcome_of: dict[str, tuple[str | None, str | None]] = {}
        self.window_of: dict[str, datetime] = {}
        self._last_outcomes: float | None = None
        self._last_feed_ok: datetime | None = None
        self.kill_switch = KillSwitch(conn, self.cfg.kill_switch_path)
        self.risk = RiskManager(self.cfg.risk_limits, self.kill_switch)
        self.broker.kill_check = self.kill_switch.is_tripped
        self.preloaded_ticks = 0
        self.reconcile()
        if self.cfg.preload_ticks:
            self.preload_history()

    # Restart reconciliation --------------------------------------------------

    def reconcile(self) -> None:
        """Load open paper orders and unsettled positions from SQLite."""
        for row in db.load_positions(self.conn, "paper"):
            pos = PaperPosition(
                market_id=row["market_id"],
                outcome_id=row["outcome_id"],
                size=Decimal(row["size"]),
                cost=Decimal(row["cost"]) if row["cost"] is not None else Decimal(0),
                settled=bool(row["settled"]),
                payout=Decimal(row["payout"]) if row["payout"] is not None else Decimal(0),
            )
            if row["window_start_utc"]:
                self.window_of[row["market_id"]] = parse_iso(row["window_start_utc"])
            self.broker.restore_position(pos)
        for row in db.load_open_orders(self.conn, "paper"):
            raw = json.loads(row["raw_json"]) if row["raw_json"] else {}
            submitted = parse_iso(row["created_ts_utc"])
            order = PaperOrder(
                order_id=row["order_id"],
                market_id=row["market_id"],
                outcome_id=row["outcome_id"],
                side=row["side"],
                limit_price=Decimal(row["price"]),
                size=Decimal(row["size"]),
                remaining=Decimal(raw.get("remaining", row["size"])),
                tif=raw.get("tif", "GTC"),
                submitted_at=submitted,
                active_at=submitted,
                window_end=parse_iso(raw["window_end"]) if raw.get("window_end") else None,
                expires_at=None,
                fee_rate=Decimal(raw.get("fee_rate", "0")),
                evaluated=bool(raw.get("evaluated", False)),
                is_maker=raw.get("is_maker"),
            )
            self.broker.restore_order(order)
        restored = db.max_paper_order_number(self.conn)
        if restored:
            self.broker._ids = itertools.count(restored + 1)
        log.info(
            "paper reconciliation",
            extra={
                "open_orders": len(self.broker.get_open_orders()),
                "positions": len(self.broker.positions),
            },
        )

    # Persistence helpers -------------------------------------------------------

    def _save_order(self, order: PaperOrder) -> None:
        db.upsert_order(
            self.conn,
            {
                "order_id": order.order_id,
                "market_id": order.market_id,
                "outcome_id": order.outcome_id,
                "side": order.side,
                "price": str(order.limit_price),
                "size": str(order.size),
                "status": order.status,
                "mode": "paper",
                "created_ts_utc": to_iso(order.submitted_at),
                "updated_ts_utc": to_iso(utc_now()),
                "raw_json": json.dumps(
                    {
                        "remaining": str(order.remaining),
                        "tif": order.tif,
                        "window_end": to_iso(order.window_end) if order.window_end else None,
                        "fee_rate": str(order.fee_rate),
                        "evaluated": order.evaluated,
                        "is_maker": order.is_maker,
                    }
                ),
            },
        )

    def _save_positions(self) -> None:
        for pos in self.broker.positions.values():
            start = self.window_of.get(pos.market_id)
            db.upsert_position(
                self.conn,
                {
                    "market_id": pos.market_id,
                    "outcome_id": pos.outcome_id,
                    "size": str(pos.size),
                    "avg_price": _s(pos.avg_price),
                    "mode": "paper",
                    "updated_ts_utc": to_iso(utc_now()),
                    "cost": str(pos.cost),
                    "settled": 1 if pos.settled else 0,
                    "payout": str(pos.payout),
                    "window_start_utc": to_iso(start) if start else None,
                },
            )

    def journal(self, d: Decision) -> None:
        db.insert_decision(
            self.conn,
            {
                "market_id": d.market_id,
                "decided_ts_utc": to_iso(d.decided_ts),
                "action": d.action,
                "side": d.side,
                "size": str(d.size),
                "p_hat": _s(d.p_hat),
                "sigma_p": _s(d.sigma_p),
                "ask": _s(d.ask),
                "fee": _s(d.fee),
                "ev": _s(d.ev),
                "kelly": _s(d.kelly),
                "reason_codes": json.dumps(list(d.reason_codes)),
                "inputs_json": json.dumps(
                    {**d.features, "price": _s(d.price), "shares": str(d.shares)},
                    default=str,
                ),
            },
        )
        self.stats.decisions += 1
        if d.action == "ENTER":
            self.stats.enters += 1
        else:
            self.stats.passes += 1
        for code in d.reason_codes:
            self.stats.reason_counts[code] = self.stats.reason_counts.get(code, 0) + 1
        log.info(
            "decision",
            extra={
                "market_id": d.market_id,
                "action": d.action,
                "side": d.side,
                "reasons": list(d.reason_codes),
                "p_hat": d.p_hat,
            },
        )

    # Startup BTC tick preload ----------------------------------------------

    def preload_history(self, now: datetime | None = None) -> int:
        """Load recent BTC ticks from this database so volatility is ready at startup.

        Only ticks inside the volatility lookback window are used, and only if the
        newest tick is fresh (within max_feed_age_s). An empty database or stale
        ticks leave the history unchanged. Returns the number of points loaded.
        """
        moment = now or utc_now()
        cutoff = moment - timedelta(seconds=self.cfg.vol_lookback_s)
        rows = self.conn.execute(
            "SELECT source, price, received_ts_utc FROM btc_ticks "
            "WHERE received_ts_utc >= ? AND received_ts_utc <= ? ORDER BY received_ts_utc",
            (to_iso(cutoff), to_iso(moment)),
        ).fetchall()
        if not rows:
            return 0
        newest = parse_iso(rows[-1][2])
        if (moment - newest).total_seconds() > self.cfg.max_feed_age_s:
            log.info("tick preload skipped: stored ticks are stale")
            return 0
        latest: dict[str, float] = {}
        points: list[PricePoint] = []
        i = 0
        while i < len(rows):
            j = i
            while j < len(rows) and rows[j][2] == rows[i][2]:
                latest[str(rows[j][0])] = float(rows[j][1])
                j += 1
            points.append(PricePoint(parse_iso(rows[i][2]), sum(latest.values()) / len(latest)))
            i = j
        self.history = points + [p for p in self.history if p.ts > points[-1].ts]
        self.preloaded_ticks = len(points)
        log.info("preloaded BTC ticks", extra={"points": len(points)})
        return len(points)

    # Risk state --------------------------------------------------------------

    def settled_results(self) -> list[SettledResult]:
        """Settled paper positions with realized P&L and the entry forecast."""
        rows = self.conn.execute(
            "SELECT p.market_id, p.outcome_id, p.cost, p.payout, p.updated_ts_utc, "
            "m.up_outcome_id FROM positions p LEFT JOIN markets m ON m.market_id = p.market_id "
            "WHERE p.mode = 'paper' AND p.settled = 1"
        ).fetchall()
        results: list[SettledResult] = []
        for r in rows:
            cost = Decimal(r[2]) if r[2] is not None else Decimal(0)
            payout = Decimal(r[3]) if r[3] is not None else Decimal(0)
            outcome_up: int | None = None
            won = payout > 0
            if r[5] is not None:
                is_up_token = r[1] == r[5]
                outcome_up = int(won if is_up_token else not won)
            d = self.conn.execute(
                "SELECT p_hat FROM decisions WHERE market_id = ? AND action = 'ENTER' "
                "ORDER BY id DESC LIMIT 1",
                (r[0],),
            ).fetchone()
            p_up = float(d[0]) if d is not None and d[0] is not None else None
            results.append(SettledResult(parse_iso(r[4]), payout - cost, p_up, outcome_up))
        return results

    def enforce_kill_switch(self) -> list[str]:
        """If the kill switch is tripped, cancel all open paper orders."""
        if not self.kill_switch.is_tripped():
            return []
        cancelled = self.broker.cancel_all()
        for order in self.broker.orders.values():
            self._save_order(order)
        if cancelled:
            log.warning("kill switch: cancelled open paper orders", extra={"orders": cancelled})
        return cancelled

    # Cycle steps ---------------------------------------------------------------

    def _fetch_btc(self, now: datetime) -> FeedStatus:
        ticks: list[PriceTick] = []
        for feed in self.feeds:
            try:
                tick = feed.fetch()
            except FeedError as exc:
                self.stats.errors += 1
                self.risk.record_api_error(now)
                log.warning("btc feed failed", extra={"feed": feed.name, "error": str(exc)})
                continue
            ticks.append(tick)
            db.insert_btc_tick(
                self.conn,
                {
                    "source": tick.source,
                    "price": str(tick.price),
                    "venue_ts_utc": to_iso(tick.venue_ts) if tick.venue_ts else None,
                    "received_ts_utc": to_iso(tick.received_ts),
                    "raw_json": json.dumps(tick.raw, sort_keys=True),
                },
            )
        self.conn.commit()
        check = check_disagreement(ticks, self.cfg.disagreement_bps)
        if ticks:
            price = sum((t.price for t in ticks), Decimal(0)) / len(ticks)
            self.history.append(PricePoint(now, float(price)))
            self._last_feed_ok = now
        cutoff = now - timedelta(seconds=self.cfg.vol_lookback_s)
        self.history = [p for p in self.history if p.ts >= cutoff]
        fresh = (
            self._last_feed_ok is not None
            and (now - self._last_feed_ok).total_seconds() <= self.cfg.max_feed_age_s
            and len(ticks) == len(self.feeds)
        )
        return FeedStatus(fresh, check.disagreement, f"sources_ok={check.sources_ok}")

    def _books(self, market: MarketInfo) -> dict[str, OrderBook]:
        books = self.client.get_book(market.outcome_ids)
        return {b.outcome_id: b for b in books}

    def _advance_orders(self, books: dict[str, OrderBook], now: datetime) -> None:
        fills = self.broker.process(books, now)
        for fill in fills:
            db.insert_fill(
                self.conn,
                {
                    "fill_id": fill.fill_id,
                    "order_id": fill.order_id,
                    "price": str(fill.price),
                    "size": str(fill.shares),
                    "fee": str(fill.fee),
                    "filled_ts_utc": to_iso(fill.filled_at),
                    "raw_json": json.dumps(
                        {
                            "liquidity": fill.liquidity,
                            "gross_shares": str(fill.gross_shares),
                            "cost": str(fill.cost),
                        }
                    ),
                },
            )
            self.stats.fills += 1
        for order in self.broker.orders.values():
            self._save_order(order)
        self._save_positions()

    def _settle(self, now_mono: float) -> None:
        due = (
            self._last_outcomes is None
            or now_mono - self._last_outcomes >= self.cfg.outcomes_interval_s
        )
        if not due:
            return
        self._last_outcomes = now_mono
        open_markets = {p.market_id for p in self.broker.positions.values() if not p.settled}
        if not open_markets:
            return
        try:
            recent = self.client.get_recent_series_events()
        except VenueError as exc:
            self.stats.errors += 1
            log.warning("outcome check failed", extra={"error": str(exc)})
            return
        for item in recent:
            slug = str(item.get("slug", ""))
            if not item.get("resolvedOutcome"):
                continue
            try:
                info = self.client.get_event_by_slug(slug)
            except VenueError:
                continue
            if info.market_id not in open_markets:
                continue
            label = winner_label_from_resolved(info.resolved_outcome)
            winner = info.up_outcome_id if label == "Up" else info.down_outcome_id
            settled = self.broker.settle(info.market_id, winner)
            self.stats.settled += len(settled)
            db.upsert_outcome(
                self.conn,
                {
                    "market_id": info.market_id,
                    "resolved_outcome": info.resolved_outcome,
                    "winner_label": label,
                    "resolved_at_utc": to_iso(info.resolved_at) if info.resolved_at else None,
                    "price_to_beat": _s(info.price_to_beat),
                },
            )
            for order in self.broker.orders.values():
                self._save_order(order)
        self._save_positions()

    def _exposures(self) -> list[Exposure]:
        out: list[Exposure] = []
        for pos in self.broker.positions.values():
            if pos.settled or pos.size <= 0:
                continue
            start = self.window_of.get(pos.market_id)
            if start is None:
                row = self.conn.execute(
                    "SELECT window_start_utc FROM markets WHERE market_id = ?", (pos.market_id,)
                ).fetchone()
                if row is None:
                    continue
                start = parse_iso(row[0])
                self.window_of[pos.market_id] = start
            out.append(Exposure(pos.market_id, start, pos.cost))
        for order in self.broker.orders.values():
            if order.status == "open":
                start = self.window_of.get(order.market_id)
                if start is not None:
                    out.append(
                        Exposure(order.market_id, start, order.remaining * order.limit_price)
                    )
        return out

    @staticmethod
    def _quote(book: OrderBook | None) -> Quote:
        if book is None:
            return Quote(None, None, Decimal(0))
        depth = book.asks[0].quantity if book.asks else Decimal(0)
        return Quote(book.best_bid, book.best_ask, depth, book.received_ts)

    def cycle(self) -> Decision | None:
        now = utc_now()
        self.stats.cycles += 1
        feed = self._fetch_btc(now)
        try:
            found = discover(self.client, now)
        except VenueError as exc:
            self.stats.errors += 1
            self.risk.record_api_error(now)
            log.error("discovery failed", extra={"error": str(exc)})
            return None
        market = found.active
        if market is None:
            return None
        self.markets[market.market_id] = market
        self.window_of[market.market_id] = market.window_start
        db.upsert_market(self.conn, market_row(market))
        self.conn.commit()
        try:
            books = self._books(market)
        except VenueError as exc:
            self.stats.errors += 1
            self.risk.record_api_error(now)
            log.error("book fetch failed", extra={"error": str(exc)})
            return None

        self._advance_orders(books, now)
        self._settle(time.monotonic())

        close = market.window_end
        if close.microsecond >= 999_000:
            close = close + timedelta(milliseconds=1)
        seconds_left = (close - now).total_seconds()

        s_t = self.history[-1].price if self.history else None
        sigma = ewma_sigma_per_sqrt_second(self.history)
        observed_avg: float | None = None
        if seconds_left <= 60:
            avg_start = close - timedelta(seconds=60)
            vals = [p.price for p in self.history if avg_start <= p.ts <= now]
            if vals:
                observed_avg = sum(vals) / len(vals)
        estimate = baseline_probability(
            float(market.price_to_beat) if market.price_to_beat is not None else None,
            s_t,
            seconds_left,
            sigma,
            observed_twap_avg=observed_avg,
            sigma_p=self.cfg.sigma_p,
        )

        up_id = market.up_outcome_id or ""
        down_id = market.down_outcome_id or ""
        self.enforce_kill_switch()
        exposures = self._exposures()
        market_exposure = sum(
            (e.cost for e in exposures if e.market_id == market.market_id), Decimal(0)
        )
        correlated = sum(
            (
                e.cost
                for e in exposures
                if abs((e.window_start - market.window_start).total_seconds()) <= 900
            ),
            Decimal(0),
        )
        total_exposure = sum((e.cost for e in exposures), Decimal(0))
        verdict = self.risk.evaluate(
            now=now,
            bankroll=self.cfg.bankroll,
            proposed_stake=Decimal(0),
            market_exposure=market_exposure,
            correlated_exposure=correlated,
            total_exposure=total_exposure,
            settled=self.settled_results(),
            feed_ok=feed.fresh and not feed.disagreement,
        )
        if verdict.trip_kill_switch and not self.kill_switch.is_tripped():
            self.kill_switch.trip(verdict.trip_kill_switch)
            log.warning(
                "kill switch tripped by risk limit", extra={"reason": verdict.trip_kill_switch}
            )
            self.enforce_kill_switch()
            verdict = self.risk.evaluate(
                now=now,
                bankroll=self.cfg.bankroll,
                proposed_stake=Decimal(0),
                market_exposure=market_exposure,
                correlated_exposure=correlated,
                total_exposure=total_exposure,
                settled=self.settled_results(),
                feed_ok=feed.fresh and not feed.disagreement,
            )
        block_list = [c for c in verdict.reason_codes if c != "RISK_MARKET_ALREADY_OPEN"]
        if (
            verdict.max_stake <= 0
            and exposures
            and "RISK_MARKET_ALREADY_OPEN" not in (verdict.reason_codes)
        ):
            block_list.append("RISK_EXPOSURE_CAP_FULL")
        block = tuple(block_list)

        decision = decide(
            risk_block_reasons=block,
            market_id=market.market_id,
            window_start=market.window_start,
            now=now,
            seconds_to_expiry=seconds_left,
            up=self._quote(books.get(up_id)),
            down=self._quote(books.get(down_id)),
            estimate=estimate,
            fee_rate=market.fee_rate,
            feed=feed,
            bankroll=self.cfg.bankroll,
            exposures=exposures,
            risk_max_stake=verdict.max_stake,
            min_order=market.min_order,
            config=self.cfg.engine,
        )
        self.journal(decision)

        if (
            decision.action == "ENTER"
            and decision.side
            and decision.price is not None
            and not self.kill_switch.is_tripped()
        ):
            outcome = up_id if decision.side == "Up" else down_id
            try:
                order = self.broker.submit(
                    OrderRequest(market.market_id, outcome, "BUY", decision.price, decision.shares),
                    tif="IOC",
                    window_end=close,
                    fee_rate=market.fee_rate,
                    now=now,
                )
                self._save_order(order)
                self.stats.orders += 1
            except ValueError as exc:
                self.stats.errors += 1
                log.error("paper order rejected", extra={"error": str(exc)})
        return decision

    def run(self, duration_s: float | None = None) -> PaperStats:
        started = time.monotonic()
        log.info("paper runner started (simulated orders only)")
        try:
            while True:
                self.cycle()
                if duration_s is not None and time.monotonic() - started >= duration_s:
                    break
                time.sleep(self.cfg.interval_s)
        except KeyboardInterrupt:
            log.info("paper runner stopped by user")
        return self.stats

    def summary(self) -> dict[str, Any]:
        return {
            "cycles": self.stats.cycles,
            "decisions": self.stats.decisions,
            "enters": self.stats.enters,
            "passes": self.stats.passes,
            "orders": self.stats.orders,
            "fills": self.stats.fills,
            "settled": self.stats.settled,
            "errors": self.stats.errors,
            "reason_counts": dict(self.stats.reason_counts),
        }
