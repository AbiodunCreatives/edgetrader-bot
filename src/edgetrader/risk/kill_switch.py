"""Kill switch (BUILD_SPEC.md section 8).

Two independent triggers, either one halts new orders:
* a flag FILE on disk (default ``edgetrader.kill``; creating it trips the switch);
* a persisted row in SQLite (``kill_switch`` table) with reason and timestamp.

A tripped switch stays tripped across restarts until it is explicitly cleared
with ``edgetrader kill off``. Clearing removes the file and the stored state.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from edgetrader.timeutil import to_iso, utc_now


@dataclass(frozen=True)
class KillSwitchState:
    tripped: bool
    source: str | None  # "file", "db" or "file+db"
    reason: str | None
    tripped_at_utc: str | None


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kill_switch ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), "
        "tripped INTEGER NOT NULL, reason TEXT, tripped_at_utc TEXT, cleared_at_utc TEXT)"
    )
    conn.commit()


class KillSwitch:
    def __init__(self, conn: sqlite3.Connection, flag_path: Path | str) -> None:
        self.conn = conn
        self.flag_path = Path(flag_path)
        ensure_table(conn)

    def state(self) -> KillSwitchState:
        file_on = self.flag_path.exists()
        row = self.conn.execute(
            "SELECT tripped, reason, tripped_at_utc FROM kill_switch WHERE id = 1"
        ).fetchone()
        db_on = bool(row is not None and row[0])
        if not file_on and not db_on:
            return KillSwitchState(False, None, None, None)
        source = "file+db" if file_on and db_on else ("file" if file_on else "db")
        reason = str(row[1]) if db_on and row is not None and row[1] is not None else None
        if file_on and reason is None:
            reason = f"kill switch file present: {self.flag_path}"
        tripped_at = str(row[2]) if db_on and row is not None and row[2] is not None else None
        return KillSwitchState(True, source, reason, tripped_at)

    def is_tripped(self) -> bool:
        return self.state().tripped

    def trip(self, reason: str) -> KillSwitchState:
        """Persist the tripped state. Idempotent: keeps the first reason/time."""
        if not self.state().tripped or not self._db_tripped():
            self.conn.execute(
                "INSERT INTO kill_switch (id, tripped, reason, tripped_at_utc, cleared_at_utc) "
                "VALUES (1, 1, ?, ?, NULL) ON CONFLICT(id) DO UPDATE SET tripped = 1, "
                "reason = excluded.reason, tripped_at_utc = excluded.tripped_at_utc, "
                "cleared_at_utc = NULL",
                (reason, to_iso(utc_now())),
            )
            self.conn.commit()
        return self.state()

    def _db_tripped(self) -> bool:
        row = self.conn.execute("SELECT tripped FROM kill_switch WHERE id = 1").fetchone()
        return bool(row is not None and row[0])

    def clear(self) -> KillSwitchState:
        """Explicitly clear the switch: removes the flag file and stored state."""
        if self.flag_path.exists():
            self.flag_path.unlink()
        self.conn.execute(
            "INSERT INTO kill_switch (id, tripped, reason, tripped_at_utc, cleared_at_utc) "
            "VALUES (1, 0, NULL, NULL, ?) ON CONFLICT(id) DO UPDATE SET tripped = 0, "
            "cleared_at_utc = excluded.cleared_at_utc",
            (to_iso(utc_now()),),
        )
        self.conn.commit()
        return self.state()
