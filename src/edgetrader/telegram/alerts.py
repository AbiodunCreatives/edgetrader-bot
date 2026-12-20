"""Read-only alert watcher: new paper ENTER decisions and newly settled positions.

On the first successful read the watcher records high-water marks (the current
max decision id and the ids of already-settled positions), so a restart never
replays old alerts. It opens SQLite read-only and never writes.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from edgetrader.telegram.cards import settlement_card
from edgetrader.telegram.views import (
    _bankroll,
    _day_pnl,
    _dec,
    _has_settled,
    _tables,
    latest_card,
    open_ro,
)

log = logging.getLogger("edgetrader.telegram")


class AlertWatcher:
    def __init__(self, db_path: Path, kill_flag_path: Path) -> None:
        self.db_path = db_path
        self.kill_flag_path = kill_flag_path
        self.initialized = False
        self.last_decision_id = 0
        self.alerted_settled: set[int] = set()

    def _settled_rows(self, conn: sqlite3.Connection) -> list[sqlite3.Row]:
        if not _has_settled(conn):
            return []
        return list(conn.execute("SELECT * FROM positions WHERE settled = 1 ORDER BY id"))

    def poll(self) -> list[str]:
        """Return plain-text alert messages for new events (empty if none)."""
        if not self.db_path.exists():
            return []
        try:
            conn = open_ro(self.db_path)
        except sqlite3.DatabaseError:
            return []
        try:
            tables = _tables(conn)
            if not self.initialized:
                if "decisions" in tables:
                    row = conn.execute("SELECT MAX(id) FROM decisions").fetchone()
                    self.last_decision_id = int(row[0] or 0)
                self.alerted_settled = {int(r["id"]) for r in self._settled_rows(conn)}
                self.initialized = True
                return []
            alerts: list[str] = []
            if "decisions" in tables:
                rows = conn.execute(
                    "SELECT id, action FROM decisions WHERE id > ? ORDER BY id",
                    (self.last_decision_id,),
                ).fetchall()
                for r in rows:
                    self.last_decision_id = max(self.last_decision_id, int(r["id"]))
                    if str(r["action"]).upper() != "ENTER":
                        continue
                    card = self._enter_card(conn, int(r["id"]))
                    if card:
                        alerts.append(card)
            for r in self._settled_rows(conn):
                pid = int(r["id"])
                if pid in self.alerted_settled:
                    continue
                self.alerted_settled.add(pid)
                alerts.append(self._settlement(conn, r))
            return alerts
        except sqlite3.DatabaseError as exc:
            log.warning("alert check skipped: %s", exc)
            return []
        finally:
            conn.close()

    def _enter_card(self, conn: sqlite3.Connection, decision_id: int) -> str | None:
        return latest_card(conn, self.kill_flag_path, decision_id)

    def _settlement(self, conn: sqlite3.Connection, r: sqlite3.Row) -> str:
        cost = _dec(r["cost"])
        payout = _dec(r["payout"])
        pnl = payout - cost if cost is not None and payout is not None else None
        side = None
        if "markets" in _tables(conn):
            m = conn.execute(
                "SELECT up_outcome_id FROM markets WHERE market_id = ?", (r["market_id"],)
            ).fetchone()
            if m is not None:
                side = "Up" if m[0] == r["outcome_id"] else "Down"
        start = _bankroll(conn)
        realized = Decimal(0)
        for s in conn.execute("SELECT cost, payout FROM positions WHERE settled = 1"):
            c, p = _dec(s[0]), _dec(s[1])
            if c is not None and p is not None:
                realized += p - c
        now = datetime.now(UTC)
        return settlement_card(
            side=side,
            pnl=pnl,
            payout=payout,
            cost=cost,
            shares=r["size"],
            bankroll=start + realized,
            day_pnl=_day_pnl(conn, now),
            settled_at=r["updated_ts_utc"],
        )
