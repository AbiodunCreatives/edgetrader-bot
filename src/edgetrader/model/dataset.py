"""Build baseline-model forecasts from the recorder's SQLite journal.

No lookahead: for a decision made at time t, only BTC ticks and order book
snapshots received at or before t are used. The outcome is used only as the
label being scored.

One forecast per resolved market, made a fixed number of seconds before the
window ends (``decision_offset_seconds``), so forecasts are roughly independent
(one per 15-minute window).
"""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from edgetrader.model.baseline import (
    PricePoint,
    baseline_probability,
    ewma_sigma_per_sqrt_second,
    market_probability,
)
from edgetrader.timeutil import parse_iso


@dataclass(frozen=True)
class DatasetConfig:
    decision_offset_seconds: float = 300.0
    vol_lookback_seconds: float = 1800.0
    vol_half_life_seconds: float = 300.0
    min_vol_returns: int = 5
    max_tick_age_seconds: float = 30.0
    max_book_age_seconds: float = 60.0


@dataclass
class ForecastRow:
    market_id: str
    slug: str
    decision_ts: datetime
    outcome_up: int
    p_hat: float
    p_market: float | None
    features: dict[str, object]


@dataclass
class DatasetResult:
    rows: list[ForecastRow] = field(default_factory=list)
    resolved_markets: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    tick_range: tuple[str | None, str | None] = (None, None)

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


@dataclass(frozen=True)
class _Tick:
    ts: datetime
    source: str
    price: float


def _load_ticks(conn: sqlite3.Connection) -> list[_Tick]:
    rows = conn.execute(
        "SELECT source, price, received_ts_utc FROM btc_ticks ORDER BY received_ts_utc"
    ).fetchall()
    return [
        _Tick(parse_iso(r["received_ts_utc"]), str(r["source"]), float(r["price"])) for r in rows
    ]


def consensus_series(ticks: list[_Tick]) -> list[PricePoint]:
    """One price per tick time: mean of the latest price of each source seen so far."""
    latest: dict[str, float] = {}
    points: list[PricePoint] = []
    i = 0
    ordered = sorted(ticks, key=lambda t: t.ts)
    while i < len(ordered):
        j = i
        while j < len(ordered) and ordered[j].ts == ordered[i].ts:
            latest[ordered[j].source] = ordered[j].price
            j += 1
        points.append(PricePoint(ordered[i].ts, sum(latest.values()) / len(latest)))
        i = j
    return points


def _latest_book(
    conn: sqlite3.Connection, market_id: str, label: str, at: datetime, max_age: float
) -> tuple[float | None, float | None]:
    row = conn.execute(
        "SELECT best_bid, best_ask, received_ts_utc FROM book_snapshots "
        "WHERE market_id = ? AND outcome_label = ? AND received_ts_utc <= ? "
        "ORDER BY received_ts_utc DESC LIMIT 1",
        (market_id, label, at.isoformat(timespec="milliseconds")),
    ).fetchone()
    if row is None:
        return None, None
    if (at - parse_iso(row["received_ts_utc"])).total_seconds() > max_age:
        return None, None
    bid = float(row["best_bid"]) if row["best_bid"] is not None else None
    ask = float(row["best_ask"]) if row["best_ask"] is not None else None
    return bid, ask


def _mid_or_side(bid: float | None, ask: float | None) -> float | None:
    if bid is not None and ask is not None:
        return (bid + ask) / 2.0
    return None


def _window_close(window_end: datetime) -> datetime:
    """closingDate is stored as window end minus 1 ms; round back up to the boundary."""
    if window_end.microsecond >= 999_000:
        return window_end + timedelta(milliseconds=1)
    return window_end


def build_dataset(conn: sqlite3.Connection, config: DatasetConfig | None = None) -> DatasetResult:
    cfg = config or DatasetConfig()
    result = DatasetResult()
    ticks = _load_ticks(conn)
    if ticks:
        result.tick_range = (ticks[0].ts.isoformat(), ticks[-1].ts.isoformat())
    series = consensus_series(ticks)
    series_ts = [p.ts for p in series]

    markets = conn.execute(
        "SELECT m.market_id, m.slug, m.window_start_utc, m.window_end_utc, m.price_to_beat, "
        "o.winner_label, o.price_to_beat AS outcome_price_to_beat "
        "FROM markets m JOIN outcomes o ON o.market_id = m.market_id "
        "ORDER BY m.window_start_utc"
    ).fetchall()

    for m in markets:
        label = m["winner_label"]
        if label not in ("Up", "Down"):
            continue
        result.resolved_markets += 1
        close = _window_close(parse_iso(m["window_end_utc"]))
        start = parse_iso(m["window_start_utc"])
        decision = close - timedelta(seconds=cfg.decision_offset_seconds)
        if decision < start:
            result.skip("decision time before window start")
            continue
        s0_raw = m["price_to_beat"] or m["outcome_price_to_beat"]
        if s0_raw is None:
            result.skip("no price to beat")
            continue
        s0 = float(Decimal(str(s0_raw)))

        # Ticks received at or before the decision time only.
        end_idx = bisect_right(series_ts, decision)
        if end_idx == 0:
            result.skip("no BTC ticks before decision time")
            continue
        last = series[end_idx - 1]
        if (decision - last.ts).total_seconds() > cfg.max_tick_age_seconds:
            result.skip("no BTC ticks before decision time")
            continue
        lookback_start = decision - timedelta(seconds=cfg.vol_lookback_seconds)
        history = [p for p in series[:end_idx] if p.ts >= lookback_start]
        sigma = ewma_sigma_per_sqrt_second(history, cfg.vol_half_life_seconds, cfg.min_vol_returns)
        if sigma is None:
            result.skip("not enough tick history for volatility")
            continue

        tau = (close - decision).total_seconds()
        observed_avg: float | None = None
        if tau <= 60.0:
            avg_start = close - timedelta(seconds=60)
            in_window = [p.price for p in series[:end_idx] if avg_start <= p.ts <= decision]
            if in_window:
                observed_avg = sum(in_window) / len(in_window)

        est = baseline_probability(s0, last.price, tau, sigma, observed_twap_avg=observed_avg)
        if est.p_hat is None:
            result.skip(est.reason or "model returned no estimate")
            continue

        p_market: float | None = None
        up_mid = _mid_or_side(
            *_latest_book(conn, m["market_id"], "Up", decision, cfg.max_book_age_seconds)
        )
        down_mid = _mid_or_side(
            *_latest_book(conn, m["market_id"], "Down", decision, cfg.max_book_age_seconds)
        )
        if up_mid is not None and down_mid is not None and 0 < up_mid < 1 and 0 < down_mid < 1:
            p_market = market_probability(up_mid, down_mid)

        features = dict(est.features)
        features["up_mid"] = up_mid
        features["down_mid"] = down_mid
        result.rows.append(
            ForecastRow(
                market_id=str(m["market_id"]),
                slug=str(m["slug"]),
                decision_ts=decision,
                outcome_up=1 if label == "Up" else 0,
                p_hat=est.p_hat,
                p_market=p_market,
                features=features,
            )
        )
    return result
