"""SQLite journal (BUILD_SPEC.md section 9).

Tables: markets, book_snapshots, btc_ticks, decisions, orders, fills, positions,
outcomes, model_runs, plus feed_checks (cross-feed disagreement records) and
schema_version (migrations).

All timestamps are stored as timezone-aware UTC ISO-8601 strings. Writes are
idempotent: repeating the same insert does not create duplicates.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from edgetrader.timeutil import to_iso, utc_now

SCHEMA_VERSION = 2

_TABLES = frozenset(
    {
        "markets",
        "book_snapshots",
        "btc_ticks",
        "feed_checks",
        "decisions",
        "orders",
        "fills",
        "positions",
        "outcomes",
        "model_runs",
    }
)

_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """
        CREATE TABLE IF NOT EXISTS markets (
            market_id          TEXT PRIMARY KEY,
            event_id           TEXT NOT NULL,
            slug               TEXT NOT NULL,
            series_slug        TEXT,
            venue              TEXT NOT NULL,
            engine             TEXT,
            title              TEXT,
            window_start_utc   TEXT NOT NULL,
            window_end_utc     TEXT NOT NULL,
            resolution_due_utc TEXT,
            price_to_beat      TEXT,
            up_outcome_id      TEXT,
            down_outcome_id    TEXT,
            fee_rate           TEXT,
            min_order          TEXT,
            currency           TEXT,
            tick_size          TEXT,
            status             TEXT,
            resolution_source  TEXT,
            rules_text         TEXT,
            raw_json           TEXT,
            first_seen_utc     TEXT NOT NULL,
            updated_utc        TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS book_snapshots (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id          TEXT NOT NULL,
            outcome_id         TEXT NOT NULL,
            outcome_label      TEXT,
            venue_ts_utc       TEXT,
            received_ts_utc    TEXT NOT NULL,
            best_bid           TEXT,
            best_ask           TEXT,
            bid_depth_json     TEXT,
            ask_depth_json     TEXT,
            last_traded_price  TEXT,
            raw_json           TEXT,
            UNIQUE (outcome_id, received_ts_utc)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_books_market "
        "ON book_snapshots (market_id, received_ts_utc)",
        """
        CREATE TABLE IF NOT EXISTS btc_ticks (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            source           TEXT NOT NULL,
            price            TEXT NOT NULL,
            venue_ts_utc     TEXT,
            received_ts_utc  TEXT NOT NULL,
            raw_json         TEXT,
            UNIQUE (source, received_ts_utc)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS feed_checks (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            received_ts_utc  TEXT NOT NULL UNIQUE,
            sources_json     TEXT NOT NULL,
            max_diff_bps     TEXT,
            threshold_bps    TEXT NOT NULL,
            disagreement     INTEGER NOT NULL,
            sources_ok       INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS decisions (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id        TEXT NOT NULL,
            decided_ts_utc   TEXT NOT NULL,
            action           TEXT NOT NULL,
            side             TEXT,
            size             TEXT,
            p_hat            TEXT,
            sigma_p          TEXT,
            ask              TEXT,
            fee              TEXT,
            ev               TEXT,
            kelly            TEXT,
            reason_codes     TEXT,
            inputs_json      TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id         TEXT PRIMARY KEY,
            market_id        TEXT NOT NULL,
            outcome_id       TEXT,
            side             TEXT,
            price            TEXT,
            size             TEXT,
            status           TEXT,
            mode             TEXT NOT NULL,
            created_ts_utc   TEXT NOT NULL,
            updated_ts_utc   TEXT NOT NULL,
            raw_json         TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS fills (
            fill_id          TEXT PRIMARY KEY,
            order_id         TEXT NOT NULL,
            price            TEXT NOT NULL,
            size             TEXT NOT NULL,
            fee              TEXT,
            filled_ts_utc    TEXT NOT NULL,
            raw_json         TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS positions (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id        TEXT NOT NULL,
            outcome_id       TEXT NOT NULL,
            size             TEXT NOT NULL,
            avg_price        TEXT,
            mode             TEXT NOT NULL,
            updated_ts_utc   TEXT NOT NULL,
            UNIQUE (market_id, outcome_id, mode)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS outcomes (
            market_id         TEXT PRIMARY KEY,
            resolved_outcome  TEXT,
            winner_label      TEXT,
            resolved_at_utc   TEXT,
            price_to_beat     TEXT,
            received_ts_utc   TEXT NOT NULL,
            raw_json          TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS model_runs (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            run_ts_utc       TEXT NOT NULL,
            model_name       TEXT NOT NULL,
            variant          TEXT,
            params_json      TEXT,
            metrics_json     TEXT,
            notes            TEXT
        )
        """,
    ),
    2: (
        "ALTER TABLE positions ADD COLUMN cost TEXT",
        "ALTER TABLE positions ADD COLUMN settled INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE positions ADD COLUMN payout TEXT",
        "ALTER TABLE positions ADD COLUMN window_start_utc TEXT",
    ),
}


def connect(path: str | Path) -> sqlite3.Connection:
    """Open (creating parent dirs) and migrate the SQLite database."""
    db_path = Path(path)
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version "
        "(version INTEGER PRIMARY KEY, applied_utc TEXT NOT NULL)"
    )
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    current = int(row[0]) if row and row[0] is not None else 0
    for version in sorted(_MIGRATIONS):
        if version <= current:
            continue
        for statement in _MIGRATIONS[version]:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO schema_version (version, applied_utc) VALUES (?, ?)",
            (version, to_iso(utc_now())),
        )
        current = version
    conn.commit()
    return current


def _insert_ignore(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> bool:
    if table not in _TABLES:
        raise ValueError(f"unknown table {table}")
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    cursor = conn.execute(
        f"INSERT OR IGNORE INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )
    return cursor.rowcount > 0


def upsert_market(conn: sqlite3.Connection, market: dict[str, Any]) -> None:
    """Insert or update market metadata. Keeps the original first_seen_utc."""
    now = to_iso(utc_now())
    row = dict(market)
    row.setdefault("first_seen_utc", now)
    row["updated_utc"] = now
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    updates = ", ".join(
        f"{col} = excluded.{col}" for col in row if col not in ("market_id", "first_seen_utc")
    )
    conn.execute(
        f"INSERT INTO markets ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(market_id) DO UPDATE SET {updates}",
        tuple(row.values()),
    )


def insert_book_snapshot(conn: sqlite3.Connection, snapshot: dict[str, Any]) -> bool:
    return _insert_ignore(conn, "book_snapshots", snapshot)


def insert_btc_tick(conn: sqlite3.Connection, tick: dict[str, Any]) -> bool:
    return _insert_ignore(conn, "btc_ticks", tick)


def insert_feed_check(conn: sqlite3.Connection, check: dict[str, Any]) -> bool:
    return _insert_ignore(conn, "feed_checks", check)


def upsert_outcome(conn: sqlite3.Connection, outcome: dict[str, Any]) -> None:
    row = dict(outcome)
    row.setdefault("received_ts_utc", to_iso(utc_now()))
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    updates = ", ".join(f"{col} = excluded.{col}" for col in row if col != "market_id")
    conn.execute(
        f"INSERT INTO outcomes ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(market_id) DO UPDATE SET {updates}",
        tuple(row.values()),
    )


def insert_model_run(
    conn: sqlite3.Connection,
    model_name: str,
    variant: str,
    params_json: str,
    metrics_json: str,
    notes: str | None = None,
) -> int:
    """Append a model evaluation record (multiple-testing guard: every run is kept)."""
    cur = conn.execute(
        "INSERT INTO model_runs "
        "(run_ts_utc, model_name, variant, params_json, metrics_json, notes) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (to_iso(utc_now()), model_name, variant, params_json, metrics_json, notes),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def count_model_runs(conn: sqlite3.Connection, model_name: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM model_runs WHERE model_name = ?", (model_name,)
    ).fetchone()
    return int(row[0])


def insert_decision(conn: sqlite3.Connection, row: dict[str, Any]) -> int:
    """Append one decision (ENTER or PASS) to the journal."""
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    cur = conn.execute(
        f"INSERT INTO decisions ({columns}) VALUES ({placeholders})", tuple(row.values())
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def upsert_order(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    data = dict(row)
    columns = ", ".join(data)
    placeholders = ", ".join("?" for _ in data)
    updates = ", ".join(f"{c} = excluded.{c}" for c in data if c != "order_id")
    conn.execute(
        f"INSERT INTO orders ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(order_id) DO UPDATE SET {updates}",
        tuple(data.values()),
    )
    conn.commit()


def insert_fill(conn: sqlite3.Connection, row: dict[str, Any]) -> bool:
    inserted = _insert_ignore(conn, "fills", row)
    conn.commit()
    return inserted


def upsert_position(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    data = dict(row)
    columns = ", ".join(data)
    placeholders = ", ".join("?" for _ in data)
    updates = ", ".join(
        f"{c} = excluded.{c}" for c in data if c not in ("market_id", "outcome_id", "mode")
    )
    conn.execute(
        f"INSERT INTO positions ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(market_id, outcome_id, mode) DO UPDATE SET {updates}",
        tuple(data.values()),
    )
    conn.commit()


def load_open_orders(conn: sqlite3.Connection, mode: str = "paper") -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM orders WHERE mode = ? AND status = 'open' ORDER BY created_ts_utc",
        (mode,),
    ).fetchall()


def load_positions(conn: sqlite3.Connection, mode: str = "paper") -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM positions WHERE mode = ?", (mode,)).fetchall()


def max_paper_order_number(conn: sqlite3.Connection) -> int:
    rows = conn.execute("SELECT order_id FROM orders WHERE mode = 'paper'").fetchall()
    best = 0
    for r in rows:
        tail = str(r[0]).rsplit("-", 1)[-1]
        if tail.isdigit():
            best = max(best, int(tail))
    return best


def count_rows(conn: sqlite3.Connection, table: str) -> int:
    if table not in _TABLES:
        raise ValueError(f"unknown table {table}")
    row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0])


def table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    return [str(r[0]) for r in rows]
