"""Polling data recorder (BUILD_SPEC.md section 4.5).

Each cycle:
1. Refresh market discovery (active + next window) every discovery_interval_s.
2. Snapshot order books for the Up and Down outcomes of those markets.
3. Fetch BTC spot ticks from each feed and record a disagreement check.
4. Every outcomes_interval_s, look up recently closed BTC 15m events and store
   final outcomes once resolved.

Failures in one source are logged and counted; they never write invented data.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from edgetrader.data.btc_feeds import BtcFeed, FeedError, PriceTick, check_disagreement
from edgetrader.data.discovery import Discovery, discover
from edgetrader.store import db
from edgetrader.timeutil import to_iso, utc_now
from edgetrader.venue.base import MarketInfo, VenueError, VenueNotFoundError
from edgetrader.venue.bayse import BaysePublicClient

log = logging.getLogger(__name__)


@dataclass
class RecorderStats:
    cycles: int = 0
    markets_seen: set[str] = field(default_factory=set)
    book_snapshots: int = 0
    btc_ticks: int = 0
    feed_checks: int = 0
    disagreements: int = 0
    outcomes: int = 0
    errors: int = 0


def market_row(info: MarketInfo) -> dict[str, object]:
    return {
        "market_id": info.market_id,
        "event_id": info.event_id,
        "slug": info.slug,
        "series_slug": info.series_slug,
        "venue": info.venue,
        "engine": info.engine,
        "title": info.title,
        "window_start_utc": to_iso(info.window_start),
        "window_end_utc": to_iso(info.window_end),
        "resolution_due_utc": to_iso(info.resolution_due) if info.resolution_due else None,
        "price_to_beat": str(info.price_to_beat) if info.price_to_beat is not None else None,
        "up_outcome_id": info.up_outcome_id,
        "down_outcome_id": info.down_outcome_id,
        "fee_rate": str(info.fee_rate) if info.fee_rate is not None else None,
        "min_order": str(info.min_order) if info.min_order is not None else None,
        "currency": info.currency,
        "tick_size": str(info.tick_size) if info.tick_size is not None else None,
        "status": info.market_status or info.status,
        "resolution_source": info.resolution_source,
        "rules_text": info.rules_text,
        "raw_json": json.dumps(info.raw, sort_keys=True),
    }


def winner_label_from_resolved(resolved: str | None) -> str | None:
    """Map Bayse resolvedOutcome to Up/Down.

    Observed on resolved BTC 15m events: resolvedOutcome is "YES" or "NO", and
    outcome1 is labelled "Up", outcome2 "Down". The mapping YES -> Up, NO -> Down
    follows the usual convention that YES is the first outcome, but Bayse's docs
    do not state it explicitly, so the raw value is always stored alongside.
    """
    if resolved is None:
        return None
    value = resolved.strip().upper()
    if value == "YES":
        return "Up"
    if value == "NO":
        return "Down"
    return None


class Recorder:
    def __init__(
        self,
        client: BaysePublicClient,
        feeds: list[BtcFeed],
        conn: sqlite3.Connection,
        interval_s: float = 5.0,
        discovery_interval_s: float = 60.0,
        outcomes_interval_s: float = 60.0,
        disagreement_bps: Decimal = Decimal("20"),
        book_depth: int = 10,
    ) -> None:
        self.client = client
        self.feeds = feeds
        self.conn = conn
        self.interval_s = interval_s
        self.discovery_interval_s = discovery_interval_s
        self.outcomes_interval_s = outcomes_interval_s
        self.disagreement_bps = disagreement_bps
        self.book_depth = book_depth
        self.stats = RecorderStats()
        self._discovery: Discovery | None = None
        self._last_discovery: float | None = None
        self._last_outcomes: float | None = None
        self._known: dict[str, MarketInfo] = {}
        self._resolved: set[str] = set()

    # Steps ----------------------------------------------------------------

    def _refresh_discovery(self, now_mono: float) -> None:
        due = (
            self._last_discovery is None
            or now_mono - self._last_discovery >= self.discovery_interval_s
        )
        if not due:
            return
        self._last_discovery = now_mono
        try:
            self._discovery = discover(self.client)
        except VenueError as exc:
            self.stats.errors += 1
            log.error("discovery failed", extra={"error": str(exc)})
            return
        for info in self._discovery.markets:
            self._known[info.market_id] = info
            self.stats.markets_seen.add(info.market_id)
            db.upsert_market(self.conn, market_row(info))
            log.info(
                "market",
                extra={
                    "slug": info.slug,
                    "market_id": info.market_id,
                    "price_to_beat": str(info.price_to_beat),
                    "status": info.market_status,
                },
            )
        self.conn.commit()

    def _snapshot_books(self) -> None:
        if self._discovery is None:
            return
        now = utc_now()
        targets = [
            m
            for m in self._discovery.markets
            if m.window_end + timedelta(seconds=30) >= now and m.status == "open"
        ]
        outcome_ids: list[str] = []
        labels: dict[str, str] = {}
        market_of: dict[str, str] = {}
        for market in targets:
            for oid in market.outcome_ids:
                outcome_ids.append(oid)
                labels[oid] = market.label_for(oid) or ""
                market_of[oid] = market.market_id
        if not outcome_ids:
            return
        try:
            books = self.client.get_book(outcome_ids, depth=self.book_depth)
        except VenueError as exc:
            self.stats.errors += 1
            log.error("order book fetch failed", extra={"error": str(exc)})
            return
        for book in books:
            inserted = db.insert_book_snapshot(
                self.conn,
                {
                    # Use the discovered market id if the book omits/changes it.
                    "market_id": book.market_id or market_of.get(book.outcome_id, ""),
                    "outcome_id": book.outcome_id,
                    "outcome_label": labels.get(book.outcome_id) or None,
                    "venue_ts_utc": to_iso(book.venue_ts) if book.venue_ts else None,
                    "received_ts_utc": to_iso(book.received_ts),
                    "best_bid": str(book.best_bid) if book.best_bid is not None else None,
                    "best_ask": str(book.best_ask) if book.best_ask is not None else None,
                    "bid_depth_json": json.dumps(book.raw.get("bids") or []),
                    "ask_depth_json": json.dumps(book.raw.get("asks") or []),
                    "last_traded_price": (
                        str(book.last_traded_price) if book.last_traded_price is not None else None
                    ),
                    "raw_json": json.dumps(book.raw, sort_keys=True),
                },
            )
            if inserted:
                self.stats.book_snapshots += 1
        self.conn.commit()

    def _record_btc(self) -> None:
        ticks: list[PriceTick] = []
        for feed in self.feeds:
            try:
                tick = feed.fetch()
            except FeedError as exc:
                self.stats.errors += 1
                log.warning("btc feed failed", extra={"source": feed.name, "error": str(exc)})
                continue
            ticks.append(tick)
            if db.insert_btc_tick(
                self.conn,
                {
                    "source": tick.source,
                    "price": str(tick.price),
                    "venue_ts_utc": to_iso(tick.venue_ts) if tick.venue_ts else None,
                    "received_ts_utc": to_iso(tick.received_ts),
                    "raw_json": json.dumps(tick.raw, sort_keys=True),
                },
            ):
                self.stats.btc_ticks += 1
        check = check_disagreement(ticks, self.disagreement_bps)
        if check.disagreement:
            self.stats.disagreements += 1
            log.warning(
                "btc feed disagreement or missing source",
                extra={
                    "prices": {k: str(v) for k, v in check.prices.items()},
                    "max_diff_bps": str(check.max_diff_bps),
                    "threshold_bps": str(check.threshold_bps),
                },
            )
        if db.insert_feed_check(
            self.conn,
            {
                "received_ts_utc": to_iso(utc_now()),
                "sources_json": json.dumps({k: str(v) for k, v in check.prices.items()}),
                "max_diff_bps": (
                    str(check.max_diff_bps) if check.max_diff_bps is not None else None
                ),
                "threshold_bps": str(check.threshold_bps),
                "disagreement": int(check.disagreement),
                "sources_ok": check.sources_ok,
            },
        ):
            self.stats.feed_checks += 1
        self.conn.commit()

    def _record_outcomes(self, now_mono: float) -> None:
        due = (
            self._last_outcomes is None
            or now_mono - self._last_outcomes >= self.outcomes_interval_s
        )
        if not due:
            return
        self._last_outcomes = now_mono
        try:
            recent = self.client.get_recent_series_events()
        except VenueError as exc:
            self.stats.errors += 1
            log.error("series events fetch failed", extra={"error": str(exc)})
            return
        now = utc_now()
        for item in recent:
            slug = str(item.get("slug", ""))
            if not item.get("resolvedOutcome") or slug in self._resolved:
                continue
            closing = item.get("closingDate")
            if not closing:
                continue
            try:
                info = self.client.get_event_by_slug(slug)
            except VenueNotFoundError:
                log.info("outcome event not found", extra={"slug": slug})
                continue
            except VenueError as exc:
                self.stats.errors += 1
                log.warning("outcome lookup failed", extra={"slug": slug, "error": str(exc)})
                continue
            if (info.market_status or info.status) != "resolved" and not info.resolved_outcome:
                continue
            db.upsert_market(self.conn, market_row(info))
            db.upsert_outcome(
                self.conn,
                {
                    "market_id": info.market_id,
                    "resolved_outcome": info.resolved_outcome,
                    "winner_label": winner_label_from_resolved(info.resolved_outcome),
                    "resolved_at_utc": to_iso(info.resolved_at) if info.resolved_at else None,
                    "price_to_beat": (
                        str(info.price_to_beat) if info.price_to_beat is not None else None
                    ),
                    "received_ts_utc": to_iso(now),
                    "raw_json": json.dumps(info.raw, sort_keys=True),
                },
            )
            self._resolved.add(slug)
            self.stats.outcomes += 1
            self.stats.markets_seen.add(info.market_id)
        self.conn.commit()

    # Loop -----------------------------------------------------------------

    def cycle(self) -> None:
        now_mono = time.monotonic()
        self._refresh_discovery(now_mono)
        self._snapshot_books()
        self._record_btc()
        self._record_outcomes(now_mono)
        self.stats.cycles += 1

    def run(self, duration_s: float | None = None) -> RecorderStats:
        started = time.monotonic()
        log.info(
            "recorder started",
            extra={"interval_s": self.interval_s, "duration_s": duration_s},
        )
        try:
            while True:
                cycle_start = time.monotonic()
                self.cycle()
                if duration_s is not None and time.monotonic() - started >= duration_s:
                    break
                elapsed = time.monotonic() - cycle_start
                sleep_for = max(0.0, self.interval_s - elapsed)
                if duration_s is not None:
                    remaining = duration_s - (time.monotonic() - started)
                    if remaining <= 0:
                        break
                    sleep_for = min(sleep_for, remaining)
                    if remaining <= self.interval_s and sleep_for >= remaining:
                        time.sleep(remaining)
                        break
                time.sleep(sleep_for)
        except KeyboardInterrupt:
            log.info("recorder interrupted")
        log.info("recorder stopped", extra=self.summary())
        return self.stats

    def summary(self) -> dict[str, int]:
        return {
            "cycles": self.stats.cycles,
            "markets_seen": len(self.stats.markets_seen),
            "book_snapshots": self.stats.book_snapshots,
            "btc_ticks": self.stats.btc_ticks,
            "feed_checks": self.stats.feed_checks,
            "disagreements": self.stats.disagreements,
            "outcomes": self.stats.outcomes,
            "errors": self.stats.errors,
        }
